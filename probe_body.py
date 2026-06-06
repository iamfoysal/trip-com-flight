"""
Capture the raw JSON body of FlightMiddleSearch so we can see the real schema
before writing parsing logic.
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
ENDPOINT_HINT = "FlightMiddleSearch"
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
    # Drain logs incrementally so we don't lose events to buffer rotation.
    seen_responses: dict[str, str] = {}  # requestId -> url

    def drain_log() -> None:
        for entry in driver.get_log("performance"):
            try:
                msg = json.loads(entry["message"])["message"]
            except Exception:
                continue
            if msg.get("method") == "Network.responseReceived":
                rid = msg["params"]["requestId"]
                url = msg["params"]["response"]["url"]
                seen_responses[rid] = url

    try:
        driver.get(URL)
        WebDriverWait(driver, 40).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, "[data-testid*='flight']")
        )
        # Drain in a loop for 15s to make sure all batched flight-search calls land.
        for _ in range(15):
            drain_log()
            time.sleep(1)

        # Save a sample of all XHR/Fetch URLs seen for visibility.
        (HERE / "seen_urls.txt").write_text(
            "\n".join(f"{rid}\t{url}" for rid, url in seen_responses.items()),
            encoding="utf-8",
        )
        print(f"[probe] total responses seen: {len(seen_responses)}")

        req_ids = [rid for rid, url in seen_responses.items() if ENDPOINT_HINT in url]

        print(f"[probe] found {len(req_ids)} {ENDPOINT_HINT} responses")

        saved = 0
        for i, rid in enumerate(req_ids):
            try:
                body = driver.execute_cdp_cmd(
                    "Network.getResponseBody", {"requestId": rid}
                )
            except Exception as e:
                print(f"  - {rid}: {e}")
                continue
            path = HERE / f"raw_response_{i}.json"
            path.write_text(body["body"], encoding="utf-8")
            saved += 1
            print(f"  - saved {path.name} ({len(body['body'])} bytes)")

        print(f"[probe] saved {saved} body files")
    finally:
        driver.quit()


if __name__ == "__main__":
    main()
