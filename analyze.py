"""
Phase 1 — Site behavior analysis for trip.com flight search.

Goal: figure out
  1. What URL params are required for showfarefirst to actually show results.
  2. Which XHR/fetch endpoint returns the flight list (JSON).
  3. The DOM container + per-card structure so bs4 has a stable selector.

Output: writes analyze_report.json with findings.
"""
from __future__ import annotations

import json
import time
from datetime import date, timedelta
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

HERE = Path(__file__).parent
REPORT = HERE / "analyze_report.json"

# Sample search: Dhaka -> Dubai, one-way, ~2 weeks out (Trip.com rejects past/very-near dates).
DEP = "dac"
ARR = "dxb"
DDATE = (date.today() + timedelta(days=14)).isoformat()
SEARCH_URL = (
    f"https://www.trip.com/flights/showfarefirst"
    f"?dcity={DEP}&acity={ARR}&ddate={DDATE}&triptype=ow&class=y&quantity=1"
)


def build_driver() -> webdriver.Chrome:
    opts = Options()
    # Headless=new keeps modern Chrome behavior (vs. legacy headless that triggers more bot checks).
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--window-size=1440,900")
    opts.add_argument(
        "user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
    # Enable Chrome DevTools Protocol performance logging so we can read network events.
    opts.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    driver = webdriver.Chrome(options=opts)
    # Hide the obvious navigator.webdriver flag.
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"},
    )
    return driver


def collect_network(driver: webdriver.Chrome) -> list[dict]:
    """Pull Network.responseReceived events from the performance log."""
    events = []
    for entry in driver.get_log("performance"):
        try:
            msg = json.loads(entry["message"])["message"]
        except (KeyError, json.JSONDecodeError):
            continue
        if msg.get("method") == "Network.responseReceived":
            r = msg["params"]["response"]
            events.append(
                {
                    "url": r["url"],
                    "status": r.get("status"),
                    "mime": r.get("mimeType"),
                    "type": msg["params"].get("type"),
                }
            )
    return events


def main() -> None:
    print(f"[analyze] opening: {SEARCH_URL}")
    driver = build_driver()
    findings: dict = {"search_url": SEARCH_URL, "departure_date": DDATE}

    try:
        driver.get(SEARCH_URL)
        # Wait for either a flight card or a blocker (captcha/cloudflare) — whichever appears first.
        try:
            WebDriverWait(driver, 40).until(
                lambda d: d.find_elements(By.CSS_SELECTOR, "[class*='flight-item'], [class*='flightItem'], [data-testid*='flight']")
                or "captcha" in d.page_source.lower()
            )
        except Exception as e:
            findings["wait_error"] = str(e)

        # Let lazy-loaded cards settle.
        time.sleep(5)
        findings["final_url"] = driver.current_url
        findings["title"] = driver.title

        # 1. Network — keep only XHR/fetch responses that look like flight data.
        net = collect_network(driver)
        candidates = [
            n for n in net
            if n["type"] in ("XHR", "Fetch")
            and ("json" in (n["mime"] or "").lower())
            and any(k in n["url"].lower() for k in ("flight", "fare", "search", "batchsearch", "productlist"))
        ]
        findings["xhr_candidates"] = candidates[:25]
        findings["xhr_total_json"] = sum(1 for n in net if "json" in (n["mime"] or "").lower())

        # 2. DOM probing — try several class patterns Trip.com has used historically.
        probes = [
            "div[class*='flight-item']",
            "div[class*='flightItem']",
            "div[class*='F1_']",          # generated module-scoped classes
            "div[data-testid*='flight']",
            "li[class*='flight']",
            "div[class*='product-card']",
        ]
        dom_hits = {}
        for css in probes:
            els = driver.find_elements(By.CSS_SELECTOR, css)
            if els:
                dom_hits[css] = len(els)
        findings["dom_hits"] = dom_hits

        # 3. Save a snapshot of the rendered HTML for offline inspection.
        (HERE / "page_snapshot.html").write_text(driver.page_source, encoding="utf-8")
        findings["snapshot"] = "page_snapshot.html"

        # 4. Detect anti-bot/captcha pages.
        lower = driver.page_source.lower()
        findings["blocked"] = any(
            k in lower for k in ("captcha", "are you a human", "verify you are", "access denied")
        )

    finally:
        driver.quit()

    REPORT.write_text(json.dumps(findings, indent=2, ensure_ascii=False))
    print(f"[analyze] wrote {REPORT}")
    print(json.dumps({k: v for k, v in findings.items() if k != "xhr_candidates"}, indent=2))
    print(f"[analyze] xhr candidates: {len(findings.get('xhr_candidates', []))}")
    for c in findings.get("xhr_candidates", [])[:10]:
        print(" -", c["status"], c["url"][:140])


if __name__ == "__main__":
    main()
