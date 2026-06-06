"""
Capture every JSON XHR/fetch response body, then report which ones contain
multiple flight entries — that's the real list endpoint.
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

HERE = Path(__file__).parent
OUT = HERE / "probe_all_out"
OUT.mkdir(exist_ok=True)
DDATE = (date.today() + timedelta(days=14)).isoformat()
URL = (
    f"https://www.trip.com/flights/showfarefirst"
    f"?dcity=dac&acity=dxb&ddate={DDATE}&triptype=ow&class=y&quantity=1"
)


def build_driver() -> webdriver.Chrome:
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--window-size=1440,900")
    opts.add_argument(
        "user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
    opts.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    d = webdriver.Chrome(options=opts)
    d.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"},
    )
    return d


def main() -> None:
    driver = build_driver()
    # rid -> (url, mime, type)
    seen: dict[str, tuple[str, str, str]] = {}

    def drain():
        for entry in driver.get_log("performance"):
            try:
                msg = json.loads(entry["message"])["message"]
            except Exception:
                continue
            if msg.get("method") == "Network.responseReceived":
                r = msg["params"]["response"]
                seen[msg["params"]["requestId"]] = (
                    r["url"], r.get("mimeType", ""), msg["params"].get("type", "")
                )

    try:
        driver.get(URL)
        WebDriverWait(driver, 40).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, "[data-testid*='flight']")
        )
        for _ in range(20):
            drain()
            time.sleep(1)

        # Save bodies of XHR/Fetch JSON responses on the trip.com restapi path.
        report = []
        for rid, (url, mime, typ) in seen.items():
            if typ not in ("XHR", "Fetch"):
                continue
            if "/restapi/" not in url:
                continue
            try:
                body = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": rid})
                text = body["body"]
            except Exception:
                continue
            try:
                parsed = json.loads(text)
            except Exception:
                continue
            # Inspect for flight-list shapes
            n_journeys = 0
            list_keys = []
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(v, list) and len(v) >= 3:
                        list_keys.append((k, len(v)))
                    if k.lower().endswith("journeylist") or k == "journeyList":
                        n_journeys = len(v) if isinstance(v, list) else 0
                # also probe nested data
                data = parsed.get("data") if isinstance(parsed.get("data"), dict) else None
                if data:
                    for k, v in data.items():
                        if isinstance(v, list) and len(v) >= 3:
                            list_keys.append((f"data.{k}", len(v)))
            endpoint = url.split("?")[0].split("/restapi/")[-1]
            report.append({
                "endpoint": endpoint,
                "size": len(text),
                "n_journeys": n_journeys,
                "big_lists": list_keys[:6],
            })
            # Save body
            slug = endpoint.replace("/", "_")[-60:]
            (OUT / f"{slug}__{rid[-6:]}.json").write_text(text, encoding="utf-8")

        # Sort by "biggest list found" so the most likely list-endpoint surfaces.
        report.sort(key=lambda r: max([n for _, n in r["big_lists"]] or [0]), reverse=True)
        print(f"[probe_all] inspected {len(report)} restapi JSON responses")
        for r in report[:15]:
            biggest = max([n for _, n in r["big_lists"]] or [0])
            print(f"  biggest_list={biggest:4d}  journeys={r['n_journeys']:2d}  {r['endpoint']}  big={r['big_lists']}")
    finally:
        driver.quit()


if __name__ == "__main__":
    main()
