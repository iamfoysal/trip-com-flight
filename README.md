# Trip.com Flight Scraper

Scrapes the flight list from `https://www.trip.com/flights/showfarefirst` and outputs structured JSON suitable for downstream/professional use.

Stack: **Selenium 4 + BeautifulSoup4 + requests** (Python 3.12).

---

## How it works

The project follows a two-phase design — analyze the site first, then extract.

1. **Phase 1 — Site analysis** (`analyze.py`, `probe_all.py`, `probe_body.py`)
   - Open the search page in a real headless Chrome.
   - Capture every XHR/Fetch response with Chrome DevTools Protocol.
   - Identify the JSON endpoint and stable DOM selectors.

   Findings (already committed in `analyze_report.json`):
   - `/restapi/soa2/27015/FlightMiddleSearch` is a **per-card fare-detail** endpoint (not the list).
   - The **flight list is rendered into the DOM** as `[data-testid^="u-flight-card-N"]` nodes with stable child `data-testid`s (`flights-name`, `flight-time-<iso>`, `flightInfoDuration`, `stopInfoText`, `flight_price_X-Y`).

2. **Phase 2 — Extraction** (`flight.py`)
   - Selenium renders the page, scrolls to push lazy-loaded cards into the DOM, then clicks the **Show more** button to load every card (Trip.com renders 15 by default + 10 more on click = 25).
   - For each card it also clicks **Select / View Details** to trigger that card's per-card `FlightMiddleSearch` XHR — that gives us baggage allowance, cancellation/change fees, benefits, and cabin sub-class.
   - BeautifulSoup parses every card from the rendered HTML (primary path — gives 100% coverage of the list).
   - All captured `FlightMiddleSearch` JSON bodies are matched to cards using three fallback keys: `(first-airline, depart-time)` → `(depart-time, duration)` → `(depart-time alone)`. Multi-airline codeshares ("Srilankan Airlines, Flydubai") match on the relaxed keys.
   - Per fare we extract baggage (personal item, carry-on, checked + dimensions), flexibility (cancellation/change fees), benefits (seat selection, meals), cabin class + sub-class, tags ("Exclusive fare", "Recommended", "7 left"), and we **compute** two markers ourselves:
     - `is_cheapest_overall` — cheapest fare for that flight
     - `is_lowest_with_checked_baggage` — cheapest fare that includes checked baggage (Trip.com's "Lowest price with checked baggage" label)

---

## Setup

```bash
cd /home/foysal/my-projects/iamfoysal/flight

# 1. Activate the existing virtualenv
source venv/bin/activate

# 2. Install Python dependencies (already installed in this venv)
pip install selenium requests beautifulsoup4 lxml
```

Requirements:
- Python 3.12
- Google Chrome or Chromium installed on the system (Selenium 4 auto-downloads the matching `chromedriver`).

---

## Run the scraper

Default sample search (DAC → DXB, today + 14 days, 1 passenger):
```bash
python flight.py
```

Custom search:
```bash
python flight.py --from DAC --to DXB --date 2026-06-08 --pax 1
```

CLI flags:

| Flag        | Default          | Description                            |
|-------------|------------------|----------------------------------------|
| `--from`    | `DAC`            | Origin IATA city code                  |
| `--to`      | `DXB`            | Destination IATA city code             |
| `--date`    | today + 14 days  | Departure date in `YYYY-MM-DD` format  |
| `--pax`     | `1`              | Number of passengers                   |
| `--no-deep-fares` | off          | Skip the per-card click loop. ~10× faster but only ~5/25 cards get full fare/baggage data. |

---

## Run Phase 1 site analysis (optional)

You only need these if Trip.com changes its DOM/API and the main scraper starts returning zero cards:

```bash
python analyze.py        # writes analyze_report.json + page_snapshot.html
python probe_all.py      # dumps every restapi JSON body into probe_all_out/
python probe_body.py     # dumps only FlightMiddleSearch bodies
```

---

## Output

Everything lands in [output_prod/](output_prod/):

- `output_prod/flights.json` — final structured result
- `output_prod/page.html` — rendered HTML snapshot (debug)
- `output_prod/raw_N.json` — raw FlightMiddleSearch JSON bodies (debug, ~25–60 files)

### `flights.json` schema

```jsonc
{
  "search": {
    "origin": "DAC",
    "destination": "DXB",
    "depart_date": "2026-06-08",
    "passengers": 1,
    "trip_type": "ONE_WAY",
    "url": "https://www.trip.com/flights/showfarefirst?..."
  },
  "flights_found": 15,
  "flights": [
    {
      "card_index": 1,
      "airline_name": "US-Bangla Airlines",
      "tag": "Cheapest nonstop",
      "depart_time": "22:35",
      "depart_airport": "DAC",
      "depart_terminal": "T1",
      "depart_datetime": "2026-06-08 22:35:00",
      "arrive_time": "02:00",
      "arrive_airport": "DXB",
      "arrive_terminal": "T1",
      "arrive_datetime": "2026-06-09 02:00:00",
      "arrival_day_offset": 1,
      "duration_text": "5h 25m",
      "duration_minutes": 325,
      "stops_text": "Nonstop",
      "stops": 0,
      "price_raw": "US$337",
      "price_amount": 337.0,
      "price_currency": "US$",
      "co2_label": null,

      // Present when JSON enrichment matched this card:
      "segments": [
        {
          "flight_no": "BS341",
          "airline_code": "BS",
          "airline_name": "US-Bangla Airlines",
          "is_low_cost": false,
          "is_codeshare": false,
          "depart_airport_code": "DAC",
          "depart_airport_name": "Hazrat Shahjalal International Airport",
          "depart_terminal": "T1",
          "depart_city": "Dhaka",
          "depart_country": "BD",
          "depart_datetime": "2026-06-08 22:35:00",
          "arrive_airport_code": "DXB",
          "arrive_airport_name": "Dubai International Airport",
          "arrive_terminal": "T1",
          "arrive_city": "Dubai",
          "arrive_country": "AE",
          "arrive_datetime": "2026-06-09 02:00:00",
          "duration_minutes": 325,
          "aircraft_code": "738",
          "aircraft_name": "Boeing 737-800",
          "meal": "有餐食",
          "punctuality_rate": 0.9
        }
      ],
      "fares": [
        {
          "policy_id": "BS341-DAC-DXB-...",
          "short_policy_id": "abc123",
          "total_price": 303.4,
          "average_price": 303.4,
          "tax": 91.3,
          "adult_base_price": 212.1,
          "currency": "USD",
          "seats_remaining": 9,
          "cabin_class": "Y",
          "cabin_class_label": "Economy class",
          "sub_class": "B",

          // Trip.com tags (human-readable) + canonical flag constants.
          "tags": ["Exclusive fare", "Recommended", "7 left"],
          "flags": ["FREE_CHECKED_BAGGAGE", "FREE_CARRY_ON_BAGGAGE", "ECONOMY", "DIRECT_FLIGHT", "EXCLUSIVE"],

          // Quick booleans derived from flags/tags.
          "has_checked_baggage": true,
          "has_carry_on": true,
          "is_recommended": true,
          "is_exclusive": true,
          "limited_to_single_passenger": false,

          // Computed per-flight markers — Trip.com's "Lowest price with checked baggage" badge.
          "is_cheapest_overall": true,
          "is_lowest_with_checked_baggage": true,

          // Everything Trip.com shows in the fare-selection modal.
          "baggage": {
            "personal_item": "Included",
            "carry_on": "1 piece",
            "checked": "1 × 30 kg",
            "checked_dimensions": "40 × 60 × 100 cm"
          },
          "flexibility": {
            "cancellation_fee_text": "From US$100",
            "cancellation_fee_amount": 100.0,
            "change_fee_text": "From US$50",
            "change_fee_amount": 50.0
          },
          "benefits": ["Seat selection available", "Meals provided"],

          // Raw decoded modal items so nothing is silently dropped.
          "modal_items_raw": [
            { "type": "PERSONAL_ITEM",   "subject": "Personal item: Included",         "content": "Personal item: Included" },
            { "type": "CARRY_ON_BAGGAGE","subject": "Carry-on baggage: 1 piece",       "content": "Carry-on baggage: 1 piece" },
            { "type": "CHECKED_BAGGAGE", "subject": "Checked baggage: 1 × 30 kg",      "content": "Checked baggage: 1 × 30 kg (40 × 60 × 100 cm)" },
            { "type": "REFUND_FEE",      "subject": "Cancellation fee: from US$100",   "content": "" },
            { "type": "CHANGE_FEE",      "subject": "Change fee: from US$50",          "content": "" }
          ]
        }
      ]
    }
  ]
}
```

Fields are populated for **every** flight from the DOM. The `segments` and `fares` arrays appear only on cards that matched a captured JSON response (typically the top ~5–6 results that Trip.com pre-fetches).

---

## Troubleshooting

- **`0 flights` returned** — Trip.com may have changed its DOM. Re-run `python analyze.py` and inspect `analyze_report.json` + `page_snapshot.html` to find new selectors, then update the constants in `flight.py`.
- **Chrome / driver errors** — make sure Google Chrome or Chromium is installed and reachable on `$PATH`. Selenium 4 handles chromedriver automatically.
- **Captcha / `blocked: true` in report** — try again later; consider running non-headless (`--headless=new` removed) for debugging.
- **`Import "selenium" could not be resolved` in IDE** — IDE is not pointing at `./venv`. Run via the CLI as shown above; it works regardless.

---

## Notes

- Scraping is for **professional / personal research use**. Respect Trip.com's terms of service and apply reasonable rate limiting if you batch many searches.
- The JSON endpoint, fields, and CSS classes may change over time — Phase 1 scripts are intentionally kept around so you can re-discover them quickly.
