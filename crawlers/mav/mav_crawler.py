"""
MÁV Crawler - prices from the normal jegy.mav.hu detailed search (Budapest-Bucharest).

A real (headed) Chromium opens the public detailed search page and fills the form like
a visitor (station autocomplete, "Next day" until the travel date, "Search"). The page
itself loads the offers (OfferRequestApi/GetOfferRequest) in 8-hour windows; the crawler
clicks "Later" like a visitor to see the rest of the day and only reads those responses
(no own API calls). On the VM the browser runs under xvfb-run, like Italo and PKP.

- Fresh browser context per search: in a reused context the station suggestions
  sometimes do not open (seen in tests 12/2026)
- Only direct trains (no changes), e.g. Traianus 73, Ister 473, Dacia 347 (night trains);
  connections with a change (e.g. via Arad) are skipped
- One record per train x class with the cheapest price the page shows (mostly 2nd class,
  "START Europa" fares); prices are delivered in EUR by the page itself
"""

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

import json
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

from crawlers.base.base_crawler import BaseCrawler
from config.routes import Route


SEARCH_URL = "https://jegy.mav.hu/#/jegy/reszletes-kereso"
OFFER_PATH = "OfferRequestApi/GetOfferRequest"

TZ = ZoneInfo("Europe/Budapest")            # the page counts "Next day" from today in Budapest

# Station name in config/routes.py -> (text typed into the autocomplete, suggestion to pick)
MAV_STATIONS = {
    "Budapest-Keleti": ("Budapest-Keleti", "Budapest-Keleti"),
    "Bucureşti Nord":  ("Bucure", "Bucureşti Nord"),
}


class MAVCrawler(BaseCrawler):

    OPERATOR_NAME = "mav"
    RESPONSE_TIMEOUT_S = 30
    MAX_WINDOW_CLICKS = 5            # "Earlier"/"Later" clicks until 8-h windows cover the day
    MIN_SLEEP = 3.0                  # seconds between searches
    MAX_SLEEP = 6.0

    def __init__(self):
        super().__init__()
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(headless=False)
        self.responses: list[tuple[dict, dict]] = []
        self.logger.info("MÁV crawler ready (Playwright)")

    def _on_response(self, resp):
        if not resp.url.endswith(OFFER_PATH) or resp.request.method != "POST" or resp.status != 200:
            return
        try:
            req = json.loads(resp.request.post_data or "{}")
            if req.get("travelStartDate"):          # only real searches
                self.responses.append((req, resp.json()))
        except Exception:
            pass

    def get_url(self) -> str:
        return SEARCH_URL

    def get_params(self, route: Route, date: str) -> dict:
        for st in (route.origin, route.destination):
            if st.name not in MAV_STATIONS:
                raise ValueError(f"No MÁV station mapping for {st.name}")
        return {"origin": MAV_STATIONS[route.origin.name],
                "destination": MAV_STATIONS[route.destination.name],
                "date": date}

    # ── browser flow ───────────────────────────────────────────

    def fetch(self, url: str, params: dict = None, headers: dict = None) -> dict:
        """Search like a visitor; returns {"date", "start_code", "end_code", "routes": [...]}."""
        last_error = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            context = self.browser.new_context(locale="en-GB", viewport={"width": 1400, "height": 1000})
            page = context.new_page()
            page.on("response", self._on_response)
            try:
                return self._search(page, url, params)
            except Exception as e:
                last_error = e
                self.logger.warning(f"Attempt {attempt}/{self.MAX_RETRIES} failed: {e}")
                page.wait_for_timeout(self.RETRY_DELAY * 1000 * attempt)
            finally:
                page.wait_for_timeout(random.uniform(self.MIN_SLEEP, self.MAX_SLEEP) * 1000)
                context.close()

        raise Exception(f"All {self.MAX_RETRIES} attempts failed: {last_error}")

    def _search(self, page, url: str, params: dict) -> dict:
        self.responses = []
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        # the form only appears after the page has loaded its station list etc. (often 10-20 s)
        page.locator("#startStation-input").wait_for(timeout=90000)
        page.wait_for_timeout(2000)
        self._handle_cookies(page)

        for field, (typed, pick) in (("#startStation-input", params["origin"]),
                                     ("#endStation-input", params["destination"])):
            box = page.locator(field)
            box.click()
            page.wait_for_timeout(300)
            box.press_sequentially(typed, delay=60)
            page.locator("[role=option]").filter(has_text=pick).first.click(timeout=20000)
            page.wait_for_timeout(600)

        # Date: the form starts at today (Budapest time), "Next day" moves one day ahead
        days = (datetime.strptime(params["date"], "%Y-%m-%d").date() - datetime.now(TZ).date()).days
        if days < 0:
            raise Exception(f"date {params['date']} is in the past")
        next_day = page.get_by_role("button", name="Next day").first
        for _ in range(days):
            next_day.click()
            page.wait_for_timeout(60)
        page.wait_for_timeout(1000)                  # let the (slow) page apply the date

        page.get_by_role("button", name="Search").last.click()
        self._wait_for_responses(page, 1)
        req = self.responses[0][0]
        if not str(req.get("travelStartDate", "")).startswith(params["date"]):
            raise Exception(f"search for wrong date: {req.get('travelStartDate')}")

        # Rest of the day: the search starts at the form's time (not always 00:00) and shows
        # an 8-hour window; "Earlier" / "Later" show the neighbouring windows like a visitor
        day_start = datetime.fromisoformat(req["travelStartDate"]).replace(hour=0, minute=0, second=0)
        day_end = day_start + timedelta(days=1)
        for _ in range(self.MAX_WINDOW_CLICKS):
            starts = [datetime.fromisoformat(r["travelStartDate"]) for r, _b in self.responses]
            if min(starts) > day_start:
                name = "Earlier"
            elif max(starts) + timedelta(hours=8) < day_end:
                name = "Later"
            else:
                break
            btn = page.get_by_role("button", name=name)
            try:
                btn.first.wait_for(timeout=45000)
            except Exception:
                raise Exception(f"button '{name}' missing after windows {[str(s_) for s_ in starts]}")
            btn.first.scroll_into_view_if_needed()
            n = len(self.responses)
            btn.first.click()
            self._wait_for_responses(page, n + 1)
        else:
            raise Exception("day not covered by the 8-hour windows")

        routes = []
        for r, body in self.responses:
            routes.extend(body.get("route") or [])     # parse() keeps the travel date only
        return {"date": params["date"], "start_code": req.get("startStationCode"),
                "end_code": req.get("endStationCode"), "routes": routes}

    def _wait_for_responses(self, page, n: int):
        for _ in range(self.RESPONSE_TIMEOUT_S * 2):
            if len(self.responses) >= n:
                page.wait_for_timeout(500)
                return
            page.wait_for_timeout(500)
        raise Exception(f"no offer response for window {n}")

    @staticmethod
    def _handle_cookies(page):
        for name in ("Accept", "Acknowledge"):
            btn = page.get_by_role("button", name=name, exact=True)
            try:
                if btn.count() and btn.first.is_visible():
                    btn.first.click()
                    page.wait_for_timeout(500)
            except Exception:
                pass

    # ── parsing ────────────────────────────────────────────────

    def parse(self, response: dict, route: Route = None) -> list[dict]:
        records, seen = [], set()
        for r in response.get("routes") or []:
            if r.get("transfersCount") != 0:
                continue                     # connection with a change
            legs = (r.get("details") or {}).get("routes") or []
            try:
                dep = datetime.fromisoformat(r["departure"]["time"])
                arr = datetime.fromisoformat(r["arrival"]["time"])
            except Exception as e:
                self.logger.warning(f"Unparseable times skipped: {e}")
                continue
            if dep.astimezone(TZ).strftime("%Y-%m-%d") != response["date"]:
                continue                     # neighbouring day from an 8-hour window
            numbers = [str(n) for n in ((l.get("trainDetails") or {}).get("trainNumber") for l in legs) if n] or ["?"]
            name = r.get("name") or ""
            train = "/".join(numbers) + (f" {name}" if name else "")

            for cls in r.get("travelClasses") or []:
                try:
                    price = float(cls["price"]["amount"])
                    currency = cls["price"]["currency"]["uicCode"]
                except Exception:
                    continue
                if currency != "EUR" or price <= 0:
                    continue
                key = (dep, train, cls.get("name"))
                if key in seen:
                    continue
                seen.add(key)
                records.append({
                    "operator":        self.OPERATOR_NAME,
                    "origin":          route.origin.name if route else str(response["start_code"]),
                    "destination":     route.destination.name if route else str(response["end_code"]),
                    "origin_id":       str(response["start_code"]),
                    "destination_id":  str(response["end_code"]),
                    "departure_time":  dep,
                    "arrival_time":    arr,
                    "price_eur":       price,
                    "seats_available": None,
                    "travel_class":    str(cls.get("name")),
                    "train_number":    train,
                    "is_direct":       True,
                })

        self.logger.info(f"{len(records)} MÁV fares found")
        return records

    def close(self):
        for closer in (self.browser.close, self.playwright.stop):
            try:
                closer()
            except Exception:
                pass


# ──────────────────────────────────────────────
# DIRECT TEST – no DB writes
# ──────────────────────────────────────────────

if __name__ == "__main__":
    import time
    from config.routes import get_routes_for_operator

    sys.stdout.reconfigure(encoding="utf-8")
    print("MÁV Crawler Test")
    print("=" * 50)

    routes = get_routes_for_operator("mav")
    horizons = [int(h) for h in sys.argv[1:]] or [7, 30]

    crawler = MAVCrawler()
    try:
        for route in routes:
            for horizon in horizons:
                date = (datetime.now(TZ) + timedelta(days=horizon)).strftime("%Y-%m-%d")
                t0 = time.time()
                try:
                    body = crawler.fetch(crawler.get_url(), crawler.get_params(route, date))
                    records = crawler.parse(body, route)
                    for r in records:
                        r["booking_horizon_days"] = horizon
                        r["route_id"] = route.route_id
                    valid = crawler.validate(records)
                    n_direct = sum(1 for c in body["routes"] if c.get("transfersCount") == 0)
                    print(f"── {route.route_id:<18} {date} (+{horizon}d): {len(body['routes'])} connections, "
                          f"{n_direct} direct, {len(valid)} fares, {time.time() - t0:.0f}s")
                    for r in valid:
                        print(f"   {r['train_number']:<16} {r['departure_time']:%Y-%m-%d %H:%M} -> "
                              f"{r['arrival_time']:%d.%m %H:%M}  class {r['travel_class']}  "
                              f"{r['price_eur']:>7.2f} EUR  {r['origin_id']}->{r['destination_id']}")
                except Exception as e:
                    print(f"── {route.route_id:<18} {date}: ERROR {e}")
    finally:
        crawler.close()
