"""
Trip.com flight scraper — produces structured JSON of every flight card on the page.

Architecture
------------
Phase 1 (analysis, done in analyze.py / probe_all.py):
    * Endpoint /restapi/soa2/27015/FlightMiddleSearch is a per-card fare-detail call,
      not the list. The flight LIST is rendered into the DOM directly.
    * Each visible flight is a `[data-testid^="u-flight-card-"]` element with stable
      data-testid children: flights-name, flight-time-<iso>, flightInfoDuration,
      stopInfoText, flight-info-stop__wrapper, flight_price_X-Y.

Phase 2 (this file):
    * Selenium renders the page (JS-heavy, requires real browser).
    * bs4 parses every card from the rendered HTML.
    * We opportunistically capture any FlightMiddleSearch JSON bodies via CDP and
      attach them as `enrichment` to cards whose airline+depart-time matches —
      that gives us aircraft type, codeshare flag, cabin sub-class, country, etc.

Usage:
    python flight.py
    python flight.py --from DAC --to DXB --date 2026-06-08 --pax 1
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from pathlib import Path

import requests  # noqa: F401  — kept available for ad-hoc API replays with selenium cookies
from bs4 import BeautifulSoup, Tag
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

HERE = Path(__file__).parent
OUTPUT_DIR = HERE / "output_prod"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DRAIN_SECONDS = 18                       # total time spent collecting XHR events post-render
ENDPOINT_HINT = "FlightMiddleSearch"     # per-card fare-detail JSON endpoint

# Matches "US$337", "$1,234", "₹12,345", "BDT 4500" etc.
PRICE_RE = re.compile(r"([^\d\s][^\d]*?)\s*([\d,]+(?:\.\d+)?)")


# ---------------------------------------------------------------------------
# Output schema
# ---------------------------------------------------------------------------
@dataclass
class Segment:
    flight_no: str | None
    airline_code: str | None
    airline_name: str
    is_low_cost: bool | None
    is_codeshare: bool | None
    depart_airport_code: str
    depart_airport_name: str | None
    depart_terminal: str
    depart_city: str | None
    depart_country: str | None
    depart_datetime: str
    arrive_airport_code: str
    arrive_airport_name: str | None
    arrive_terminal: str
    arrive_city: str | None
    arrive_country: str | None
    arrive_datetime: str
    duration_minutes: int | None
    aircraft_code: str | None
    aircraft_name: str | None
    meal: str | None
    punctuality_rate: float | None


@dataclass
class Flight:
    card_index: int
    airline_name: str
    airline_logos: list[str]
    tag: str | None
    depart_time: str
    depart_airport: str
    depart_terminal: str
    depart_datetime: str
    arrive_time: str
    arrive_airport: str
    arrive_terminal: str
    arrive_datetime: str
    arrival_day_offset: int
    duration_text: str
    duration_minutes: int
    stops_text: str
    stops: int
    price_raw: str
    price_amount: float | None
    price_currency: str | None
    co2_label: str | None
    segments: list[Segment] = field(default_factory=list)
    fares: list[dict] = field(default_factory=list)  # raw policy info when JSON match exists


# ---------------------------------------------------------------------------
# Selenium / CDP capture
# ---------------------------------------------------------------------------
def build_driver() -> webdriver.Chrome:
    import tempfile
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--window-size=1440,2400")    # tall window -> more cards in viewport
    opts.add_argument(f"user-agent={USER_AGENT}")
    # Isolated profile dir so we don't collide with the user's running Chrome.
    opts.add_argument(f"--user-data-dir={tempfile.mkdtemp(prefix='trip_scraper_')}")
    opts.add_argument("--no-first-run")
    opts.add_argument("--no-default-browser-check")
    opts.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    driver = webdriver.Chrome(options=opts)
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"},
    )
    return driver


def _count_cards(driver: webdriver.Chrome) -> int:
    return len(driver.find_elements(By.CSS_SELECTOR, "[data-testid^='u-flight-card-']"))


def _click_show_more(driver: webdriver.Chrome) -> bool:
    """Click the 'Show more' button at the end of the flight list. Returns True on click."""
    # The button class is module-hashed (m-load-more-btn_<hash>) but the prefix is stable.
    # Avoid the filter-sidebar 'show more' (hotFilters_showmore) by excluding that path.
    btns = driver.find_elements(
        By.XPATH,
        "//div[starts-with(@class,'m-load-more-btn') or contains(@class,'load-more')]"
        " | //button[contains(translate(., 'SHOWMORE', 'showmore'), 'show more')"
        " and not(ancestor::*[@data-testid='hotFilters_showmore'])]",
    )
    for b in btns:
        try:
            if b.is_displayed():
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", b)
                time.sleep(0.4)
                driver.execute_script("arguments[0].click();", b)
                return True
        except Exception:
            continue
    return False


def _flight_search_count(seen: dict[str, str]) -> int:
    return sum(1 for url in seen.values() if ENDPOINT_HINT in url)


def _trigger_fare_detail_for_each_card(
    driver: webdriver.Chrome,
    drain_cb,
    seen: dict[str, str],
) -> None:
    """Click each card's Select button to trigger its FlightMiddleSearch XHR.

    Speed tricks:
      * Skip cards whose (airline, dep_time) journey is already in `covered_keys`
        (Trip.com auto-prefetches the top ~5 cards' details).
      * Smart wait: poll the CDP response count, return as soon as a new
        FlightMiddleSearch lands (cap at 1.5s) instead of a fixed sleep.
      * Single ESC at the end of each click instead of locating an X button.
    """
    cards = driver.find_elements(By.CSS_SELECTOR, "[data-testid^='u-flight-card-']")
    # We can't reliably read each card's depart-time/airline from the live DOM here
    # without re-parsing — instead use position-stable IDs and trust the drain to dedup.
    print(f"[detail] triggering fare-detail XHR for {len(cards)} cards (early-exit polling)")
    from selenium.webdriver.common.keys import Keys
    hits = misses = 0

    for i, card in enumerate(cards):
        try:
            btn = None
            for sel in (
                "[data-testid='u_select_btn']",
                "[class*='select-btn']",
                "[class*='item-con-button']",
            ):
                els = [e for e in card.find_elements(By.CSS_SELECTOR, sel) if e.is_displayed()]
                if els:
                    btn = els[0]
                    break
            if btn is None:
                btn = card

            before_count = _flight_search_count(seen)
            driver.execute_script(
                "arguments[0].scrollIntoView({block:'center'}); arguments[0].click();",
                btn,
            )
            # Smart wait — up to 3s, but exit as soon as a new FlightMiddleSearch lands.
            deadline = time.time() + 3.0
            landed = False
            while time.time() < deadline:
                drain_cb()
                if _flight_search_count(seen) > before_count:
                    landed = True
                    break
                time.sleep(0.1)
            if landed:
                hits += 1
            else:
                misses += 1
            # Close modal via ESC, then give the overlay a beat to actually disappear
            # so the NEXT card's button isn't intercepted by the closing modal.
            try:
                driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
            except Exception:
                pass
            time.sleep(0.35)
        except Exception as e:
            print(f"[detail] card {i} click failed: {e}")
            try:
                driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
            except Exception:
                pass
            time.sleep(0.3)
    print(f"[detail] XHR arrived for {hits}/{len(cards)} cards ({misses} timed out @ 3s)")


def fetch_page(url: str, deep_fares: bool = True) -> tuple[str, list[dict]]:
    """Open URL, scroll + click 'Show more' until all cards load, then optionally
    click each card to trigger its fare-detail XHR. Returns (html, json_bodies).
    """
    driver = build_driver()
    seen: dict[str, str] = {}

    def drain() -> None:
        for entry in driver.get_log("performance"):
            try:
                msg = json.loads(entry["message"])["message"]
            except Exception:
                continue
            if msg.get("method") == "Network.responseReceived":
                seen[msg["params"]["requestId"]] = msg["params"]["response"]["url"]

    try:
        print(f"[fetch] GET {url}")
        driver.get(url)
        WebDriverWait(driver, 40).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, "[data-testid^='u-flight-card-']")
        )
        # Scroll to bottom so the 'Show more' button is rendered.
        for _ in range(6):
            driver.execute_script("window.scrollBy(0, 1500);")
            time.sleep(0.5)
            drain()

        # Click 'Show more' up to 8 times, growing the visible card count each time.
        for attempt in range(8):
            before = _count_cards(driver)
            if not _click_show_more(driver):
                print(f"[fetch] no more 'Show more' button after {before} cards")
                break
            # Wait for the card count to grow (or the button to vanish).
            try:
                WebDriverWait(driver, 8).until(lambda d: _count_cards(d) > before)
            except Exception:
                pass
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(0.6)
            after = _count_cards(driver)
            drain()
            print(f"[fetch] expand #{attempt + 1}: {before} -> {after} cards")
            if after == before:
                break

        # Optional deep pass: click every card to trigger its FlightMiddleSearch XHR.
        # Without this, only Trip.com's auto-prefetched cards (~5) have full fare detail.
        if deep_fares:
            _trigger_fare_detail_for_each_card(driver, drain, seen)

        for _ in range(DRAIN_SECONDS):
            drain()
            time.sleep(1)

        json_bodies: list[dict] = []
        for rid, url_ in seen.items():
            if ENDPOINT_HINT not in url_:
                continue
            try:
                resp = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": rid})
                json_bodies.append(json.loads(resp["body"]))
            except Exception:
                pass
        print(f"[fetch] {len(seen)} responses total, {len(json_bodies)} {ENDPOINT_HINT} bodies")
        return driver.page_source, json_bodies
    finally:
        driver.quit()


# ---------------------------------------------------------------------------
# DOM parsing (primary path)
# ---------------------------------------------------------------------------
def _text(node: Tag | None) -> str:
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def _parse_duration(text: str) -> int:
    """'5h 25m' -> 325. '45m' -> 45. '2h' -> 120."""
    h = re.search(r"(\d+)\s*h", text)
    m = re.search(r"(\d+)\s*m", text)
    return (int(h.group(1)) if h else 0) * 60 + (int(m.group(1)) if m else 0)


def _parse_stops(text: str) -> int:
    if not text:
        return 0
    if "nonstop" in text.lower() or "direct" in text.lower():
        return 0
    n = re.search(r"(\d+)", text)
    return int(n.group(1)) if n else 0


def _parse_price(raw: str) -> tuple[float | None, str | None]:
    if not raw:
        return None, None
    m = PRICE_RE.search(raw)
    if not m:
        return None, None
    currency = m.group(1).strip()
    amount = float(m.group(2).replace(",", ""))
    return amount, currency


def _airport_terminal(text: str) -> tuple[str, str]:
    """'DAC T1' -> ('DAC', 'T1')"""
    parts = text.split()
    code = parts[0] if parts else ""
    term = " ".join(parts[1:]) if len(parts) > 1 else ""
    return code, term


def _iso_from_testid(testid: str) -> str:
    return testid.replace("flight-time-", "") if testid else ""


def parse_cards(html: str) -> list[Flight]:
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select("[data-testid^='u-flight-card-']")
    out: list[Flight] = []

    for card in cards:
        idx_match = re.search(r"u-flight-card-(\d+)", card.get("data-testid", ""))
        idx = int(idx_match.group(1)) if idx_match else -1

        airline = _text(card.select_one("[data-testid=flights-name]"))
        tag_el = card.select_one("[data-testid=list_label_bi_recommend_tag]")
        tag = _text(tag_el) or None

        # Airline logos — Trip.com places them under .flt-card-airline-logo as <img>.
        # Multi-airline (codeshare) cards may have several. URLs are protocol-relative.
        logos: list[str] = []
        for logo_box in card.select("[class*='flt-card-airline-logo']"):
            for img in logo_box.find_all("img"):
                src = img.get("src") or ""
                if not src or "airline_logo" not in src and "airline-logo" not in src:
                    continue
                if src.startswith("//"):
                    src = "https:" + src
                if src not in logos:
                    logos.append(src)

        # Depart / arrive — two flight-time-* nodes per card. We also grab the wrapper
        # text "22:35 DAC T1 ... 02:00 DXB T1 +1" so we can parse airport codes + terminals.
        time_nodes = card.select("[data-testid^='flight-time-']")
        dep_dt = _iso_from_testid(time_nodes[0].get("data-testid", "")) if time_nodes else ""
        arr_dt = _iso_from_testid(time_nodes[-1].get("data-testid", "")) if len(time_nodes) >= 2 else ""

        dep_wrap = card.select_one(".flight-info-stop__info-wrapper_c5e1.is-departure_2a2b") or \
                   card.select_one("[class*='is-departure']")
        arr_wrap = card.select_one(".flight-info-stop__info-wrapper_c5e1.is-arrival_f407") or \
                   card.select_one("[class*='is-arrival']")
        dep_text = _text(dep_wrap)
        arr_text = _text(arr_wrap)

        # dep_text looks like "22:35 DAC T1" → strip leading HH:MM
        dep_loc = re.sub(r"^\d{1,2}:\d{2}\s*", "", dep_text)
        arr_loc = re.sub(r"^\d{1,2}:\d{2}\s*", "", arr_text)
        dep_code, dep_term = _airport_terminal(dep_loc)
        arr_code, arr_term = _airport_terminal(arr_loc)

        # "+1" overnight marker lives in a sibling element, not inside is-arrival.
        day_plus = 0
        dp_el = card.select_one("[class*='dayplus']") or card.find(string=re.compile(r"\+\d+"))
        if dp_el is not None:
            dp_text = _text(dp_el) if hasattr(dp_el, "select") else str(dp_el)
            m = re.search(r"\+(\d+)", dp_text)
            if m:
                day_plus = int(m.group(1))

        dep_time = _text(dep_wrap.select_one("[class*='time_']")) if dep_wrap else ""
        arr_time = _text(arr_wrap.select_one("[class*='time_']")) if arr_wrap else ""

        dur_text = _text(card.select_one("[data-testid=flightInfoDuration]"))
        stops_text = _text(card.select_one("[data-testid=stopInfoText]"))

        price_raw = _text(card.select_one("[data-testid^='flight_price_']"))
        amount, currency = _parse_price(price_raw)

        # CO2 label, if Trip.com surfaced one.
        co2 = None
        co2_el = card.find(string=re.compile(r"CO2", re.I))
        if co2_el:
            ctx = co2_el.parent
            co2 = _text(ctx)

        out.append(
            Flight(
                card_index=idx,
                airline_name=airline,
                airline_logos=logos,
                tag=tag,
                depart_time=dep_time,
                depart_airport=dep_code,
                depart_terminal=dep_term,
                depart_datetime=dep_dt,
                arrive_time=arr_time,
                arrive_airport=arr_code,
                arrive_terminal=arr_term,
                arrive_datetime=arr_dt,
                arrival_day_offset=day_plus,
                duration_text=dur_text,
                duration_minutes=_parse_duration(dur_text),
                stops_text=stops_text,
                stops=_parse_stops(stops_text),
                price_raw=price_raw,
                price_amount=amount,
                price_currency=currency,
                co2_label=co2,
            )
        )
    return out


# ---------------------------------------------------------------------------
# JSON enrichment (opportunistic)
# ---------------------------------------------------------------------------
def _segments_from_journey(journey: dict) -> list[Segment]:
    segs = []
    for t in journey.get("transportList") or []:
        dep, arr = t.get("departPoint", {}) or {}, t.get("arrivePoint", {}) or {}
        fl = t.get("flight", {}) or {}
        air = fl.get("airlineInfo", {}) or {}
        craft = t.get("craftInfo", {}) or {}
        info = t.get("dateInfo", {}) or {}
        segs.append(
            Segment(
                flight_no=fl.get("flightNo"),
                airline_code=air.get("code"),
                airline_name=air.get("name", ""),
                is_low_cost=air.get("lcc"),
                is_codeshare=fl.get("isShared"),
                depart_airport_code=(dep.get("airPort") or {}).get("airportCode", ""),
                depart_airport_name=(dep.get("airPort") or {}).get("airportName"),
                depart_terminal=(dep.get("airPort") or {}).get("terminal", ""),
                depart_city=(dep.get("city") or {}).get("cityName"),
                depart_country=(dep.get("city") or {}).get("region"),
                depart_datetime=info.get("departDate", ""),
                arrive_airport_code=(arr.get("airPort") or {}).get("airportCode", ""),
                arrive_airport_name=(arr.get("airPort") or {}).get("airportName"),
                arrive_terminal=(arr.get("airPort") or {}).get("terminal", ""),
                arrive_city=(arr.get("city") or {}).get("cityName"),
                arrive_country=(arr.get("city") or {}).get("region"),
                arrive_datetime=info.get("arriveDate", ""),
                duration_minutes=info.get("journeyTime"),
                aircraft_code=craft.get("craftType"),
                aircraft_name=craft.get("craftName"),
                meal=fl.get("meal"),
                punctuality_rate=info.get("punctualityRate"),
            )
        )
    return segs


def _money(s: str) -> float | None:
    """Extract first numeric amount from a price string. 'From US$167.00' -> 167.0"""
    if not s:
        return None
    m = re.search(r"([\d,]+(?:\.\d+)?)", s)
    return float(m.group(1).replace(",", "")) if m else None


def _parse_display_policy_list(items: list[dict]) -> dict:
    """Decode displayInfo.displayPolicyList[] into the same shape Trip.com shows in its modal:
    baggage (personal/carry-on/checked + dimensions), flexibility (cancel/change fees),
    and benefits (seat selection, meals, etc.).
    """
    out: dict = {
        "baggage": {
            "personal_item": None,
            "carry_on": None,
            "checked": None,
            "checked_dimensions": None,
        },
        "flexibility": {
            "cancellation_fee_text": None,
            "cancellation_fee_amount": None,
            "change_fee_text": None,
            "change_fee_amount": None,
        },
        "benefits": [],
        "raw_items": [],
    }
    for item in items or []:
        ttype = (item.get("title") or {}).get("textType", "")
        subject = item.get("subject") or ""
        simple = item.get("simpleSubject") or ""
        content = item.get("content") or ""
        out["raw_items"].append({"type": ttype, "subject": subject, "content": content})

        if ttype == "PERSONAL_ITEM":
            out["baggage"]["personal_item"] = simple or subject
        elif ttype == "CARRY_ON_BAGGAGE":
            out["baggage"]["carry_on"] = simple or subject
        elif ttype == "CHECKED_BAGGAGE":
            out["baggage"]["checked"] = simple or subject
            # content sometimes has dimensions in parens: "1 × 30 kg (40 × 60 × 100 cm)"
            m = re.search(r"\(([^)]+)\)", content)
            if m:
                out["baggage"]["checked_dimensions"] = m.group(1).strip()
        elif ttype == "REFUND_FEE":
            out["flexibility"]["cancellation_fee_text"] = simple or subject
            out["flexibility"]["cancellation_fee_amount"] = _money(simple or subject)
        elif ttype == "CHANGE_FEE":
            out["flexibility"]["change_fee_text"] = simple or subject
            out["flexibility"]["change_fee_amount"] = _money(simple or subject)
        elif ttype in ("SEAT_SELECTION", "MEAL", "WIFI", "PRIORITY_BOARDING", "OTHER_BENEFIT"):
            out["benefits"].append(subject or simple)
        # Anything else stays accessible via raw_items.
    return out


# Tag content blobs we want to keep as plain strings (we skip JSON-payload tags like cabinClassLabel).
_TAG_DROP_PREFIXES = ("{", "[")


def _human_tags(tag_list: list[dict]) -> list[str]:
    out = []
    for t in tag_list or []:
        c = t.get("content") or ""
        if not c or c.startswith(_TAG_DROP_PREFIXES):
            continue
        out.append(c)
    return out


def _fares_from_body(body: dict, journey_no: int) -> list[dict]:
    """Build the full per-fare structure shown in Trip.com's fare-selection modal."""
    currency = ((body.get("basicInfo") or {}).get("currency")) or "USD"
    raw: list[dict] = []
    for p in body.get("policyList") or []:
        grades = p.get("gradeInfoList") or []
        if not any(g.get("journeyNo") == journey_no for g in grades):
            continue
        price = p.get("price") or {}
        main = next((g for g in grades if g.get("mainSegment")), grades[0] if grades else {})
        bpd = p.get("bagPolicyDetails") or {}
        display = (bpd.get("displayInfo") or {}).get("displayPolicyList") or []
        parsed = _parse_display_policy_list(display)
        flags = p.get("policyFlag") or []
        tags = _human_tags(p.get("tagList"))

        raw.append({
            "policy_id": p.get("policyId"),
            "short_policy_id": p.get("shortPolicyId"),
            "total_price": price.get("totalPrice"),
            "average_price": price.get("averagePrice"),
            "tax": price.get("totalTaxPrice"),
            "adult_base_price": ((price.get("adult") or {}).get("price")),
            "currency": currency,
            "seats_remaining": p.get("seatCount"),
            "cabin_class": main.get("gradeName"),
            "cabin_class_label": main.get("gradeMultilingual"),
            "sub_class": main.get("subClass"),
            "tags": tags,                              # human-readable: 'Exclusive fare', 'Recommended', '7 left'
            "flags": flags,                            # canonical: FREE_CHECKED_BAGGAGE, ECONOMY, etc.
            "has_checked_baggage": any("FREE_CHECKED_BAGGAGE" in f for f in flags),
            "has_carry_on": "FREE_CARRY_ON_BAGGAGE" in flags,
            "is_recommended": any(t.lower() == "recommended" for t in tags),
            "is_exclusive": "EXCLUSIVE" in flags or any("exclusive" in t.lower() for t in tags),
            "limited_to_single_passenger": "LIMIT_PASSENGER_NUM" in flags,
            "baggage": parsed["baggage"],
            "flexibility": parsed["flexibility"],
            "benefits": parsed["benefits"],
            # Keep the raw decoded modal items so nothing is silently dropped.
            "modal_items_raw": parsed["raw_items"],
        })

    # Dedup by policy_id, then sort cheapest first.
    seen: set[str] = set()
    deduped: list[dict] = []
    for f in raw:
        pid = f.get("policy_id")
        if pid in seen:
            continue
        seen.add(pid)
        deduped.append(f)
    deduped.sort(key=lambda f: f["total_price"] if f["total_price"] is not None else float("inf"))

    # Compute per-flight markers: which fare is the cheapest overall + which is the cheapest WITH checked baggage.
    # Trip.com's UI labels the latter as "Lowest price with checked baggage".
    for f in deduped:
        f["is_cheapest_overall"] = False
        f["is_lowest_with_checked_baggage"] = False
    if deduped:
        deduped[0]["is_cheapest_overall"] = True
        with_bag = [f for f in deduped if f["has_checked_baggage"]]
        if with_bag:
            with_bag[0]["is_lowest_with_checked_baggage"] = True
    return deduped


def enrich_with_json(flights: list[Flight], json_bodies: list[dict]) -> None:
    """Match each DOM card to a JSON journey using:
       1. (airline first-name, depart_datetime to-minute)  — strict
       2. (depart_datetime to-minute, total_duration_minutes) — relaxed
       3. (depart_datetime to-minute alone, only one journey at that minute) — last resort
    Multi-airline DOM cards ('Srilankan Airlines, Flydubai') don't match #1 because
    the JSON only reports the operating airline of the first segment.
    """
    if not json_bodies:
        return

    by_airline_time: dict[tuple[str, str], tuple[dict, dict]] = {}
    by_time_duration: dict[tuple[str, int], tuple[dict, dict]] = {}
    by_time_only: dict[str, list[tuple[dict, dict]]] = {}

    for body in json_bodies:
        for j in body.get("journeyList") or []:
            tlist = j.get("transportList") or []
            if not tlist:
                continue
            first = tlist[0]
            dep_dt = ((first.get("dateInfo") or {}).get("departDate") or "")[:16]
            if not dep_dt:
                continue
            airline = (((first.get("flight") or {}).get("airlineInfo") or {}).get("name") or "").lower()
            duration = j.get("duration") or 0
            if airline:
                by_airline_time[(airline, dep_dt)] = (j, body)
            by_time_duration[(dep_dt, duration)] = (j, body)
            by_time_only.setdefault(dep_dt, []).append((j, body))

    for f in flights:
        dt_key = f.depart_datetime[:16]
        first_airline = f.airline_name.split(",")[0].strip().lower()
        match = (
            by_airline_time.get((first_airline, dt_key))
            or by_time_duration.get((dt_key, f.duration_minutes))
        )
        if not match:
            candidates = by_time_only.get(dt_key) or []
            if len(candidates) == 1:
                match = candidates[0]
        if not match:
            continue
        journey, body = match
        f.segments = _segments_from_journey(journey)
        f.fares = _fares_from_body(body, journey.get("journeyNo"))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_search_url(origin: str, dest: str, ddate: str, pax: int) -> str:
    return (
        "https://www.trip.com/flights/showfarefirst"
        f"?dcity={origin.lower()}&acity={dest.lower()}&ddate={ddate}"
        f"&triptype=ow&class=y&quantity={pax}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scrape Trip.com flight list as JSON")
    ap.add_argument("--from", dest="origin", default="DAC")
    ap.add_argument("--to", dest="dest", default="DXB")
    ap.add_argument(
        "--date",
        default=(date.today() + timedelta(days=14)).isoformat(),
        help="YYYY-MM-DD (default: today + 14d)",
    )
    ap.add_argument("--pax", type=int, default=1)
    ap.add_argument(
        "--no-deep-fares",
        action="store_true",
        help="Skip clicking each card for full fare data (faster, ~6/25 cards enriched).",
    )
    args = ap.parse_args(argv)

    OUTPUT_DIR.mkdir(exist_ok=True)
    url = build_search_url(args.origin, args.dest, args.date, args.pax)

    html, json_bodies = fetch_page(url, deep_fares=not args.no_deep_fares)
    # Persist raw bodies so we can re-parse without re-launching the browser.
    for i, b in enumerate(json_bodies):
        (OUTPUT_DIR / f"raw_{i}.json").write_text(json.dumps(b, ensure_ascii=False))
    (OUTPUT_DIR / "page.html").write_text(html, encoding="utf-8")

    flights = parse_cards(html)
    print(f"[parse] DOM cards: {len(flights)}")

    enrich_with_json(flights, json_bodies)
    enriched = sum(1 for f in flights if f.segments)
    print(f"[parse] enriched with JSON detail: {enriched}/{len(flights)}")

    result = {
        "search": {
            "origin": args.origin.upper(),
            "destination": args.dest.upper(),
            "depart_date": args.date,
            "passengers": args.pax,
            "trip_type": "ONE_WAY",
            "url": url,
        },
        "flights_found": len(flights),
        "flights": [asdict(f) for f in flights],
    }
    out = OUTPUT_DIR / "flights.json"
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False))
    print(f"[done] {len(flights)} flights -> {out}")
    return 0 if flights else 1


if __name__ == "__main__":
    sys.exit(main())
