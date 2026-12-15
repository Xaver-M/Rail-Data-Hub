"""
WESTbahn Crawler - prices from the normal westbahn.at ticket shop (Vienna-Munich).

A real (headed) Chromium opens the public result page of the ticket shop for each
route x date, exactly like a visitor who searched on westbahn.at:
    https://westbahn.at/ticketshop/ticket-buchen/from/<from>/to/<to>/?tv=a&do=<date>
The page itself requests its timetable (since 11.12.2026: api/v2/itineraries, before:
timetable/get-timetable); the crawler only reads that response (no own API calls).
On the VM the browser runs under xvfb-run, like Italo/Eurostar/SJ.

- WESTbahn serves Vienna at Wien Westbahnhof (Wien Hbf is not offered for Munich);
  records keep the route's station names (Wien Hbf / München Hbf) so they line up
  with the other operators on the corridor, origin_id/destination_id carry the
  actual WESTbahn station slug.
- Only trains that actually stop at München Hbf: the Wien-Stuttgart trains run
  via München Ost/Pasing and come back without prices ("Kein Halt in München Hbf").
- All WESTbahn trains on the corridor are direct (no change).
- One record per train x class (standard / comfort / first) x fare
  (WESTFlexpreis = "flex", WESTSuperpreis = "super"), 1 adult, no discount card.
  Prices are delivered in euro cents.
"""

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

import random
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

from crawlers.base.base_crawler import BaseCrawler
from config.routes import Route


RESULT_URL = "https://westbahn.at/ticketshop/ticket-buchen/from/{origin}/to/{destination}/"
# the page's timetable request; the shop switched from the first to the second on 11.12.2026
TIMETABLE_PATHS = ("/api/v2/itineraries", "/timetable/get-timetable")

# WESTbahn station slug (used in the shop URL) per Station.name in config/routes.py
WESTBAHN_STATIONS = {
    "Wien Hbf":    "wien-westbahnhof",   # WESTbahn's Vienna terminus for Munich
    "München Hbf": "muenchen-hbf",
}

TARIFF_LABELS = {"standard": "flex", "superpreis": "super"}

TZ = ZoneInfo("Europe/Vienna")   # Vienna and Munich: same zone; API times are local, naive


class WestbahnCrawler(BaseCrawler):

    OPERATOR_NAME = "westbahn"
    RESPONSE_TIMEOUT_S = 45
    MIN_SLEEP = 3.0                  # seconds between searches
    MAX_SLEEP = 6.0

    def __init__(self):
        super().__init__()
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(headless=False)
        self.context = self.browser.new_context(locale="de-AT", viewport={"width": 1300, "height": 900})
        self.page = self.context.new_page()
        self.timetables: list[tuple[str, dict]] = []
        self.page.on("response", self._on_response)
        self.logger.info("WESTbahn crawler ready (Playwright)")

    def _on_response(self, resp):
        if any(p in resp.url for p in TIMETABLE_PATHS) and "type=booking" in resp.url and resp.status == 200:
            try:
                self.timetables.append((resp.url, resp.json()))
            except Exception:
                pass

    def get_url(self) -> str:
        return RESULT_URL

    def get_params(self, route: Route, date: str) -> dict:
        for st in (route.origin, route.destination):
            if st.name not in WESTBAHN_STATIONS:
                raise ValueError(f"No WESTbahn station for {st.name}")
        return {
            "origin": WESTBAHN_STATIONS[route.origin.name],
            "destination": WESTBAHN_STATIONS[route.destination.name],
            "date": date,
        }

    def fetch(self, url: str, params: dict = None, headers: dict = None) -> dict:
        """Open the shop's result page and return the page's own get-timetable response."""
        page_url = url.format(origin=params["origin"], destination=params["destination"]) \
            + f"?tv=a&do={params['date']}"
        last_error = None

        for attempt in range(1, self.MAX_RETRIES + 1):
            self.timetables.clear()
            try:
                self.page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
                body = self._wait_for_timetable(params["date"])
                # old format carries success=true, the new one just data + pagination
                if not body.get("success") and not isinstance(body.get("data"), list):
                    raise Exception(f"Timetable not successful: {str(body)[:200]}")
                return body
            except Exception as e:
                last_error = e
                self.logger.warning(f"Attempt {attempt}/{self.MAX_RETRIES} failed: {e}")
                self.page.wait_for_timeout(self.RETRY_DELAY * 1000 * attempt)
            finally:
                self.page.wait_for_timeout(random.uniform(self.MIN_SLEEP, self.MAX_SLEEP) * 1000)

        raise Exception(f"All {self.MAX_RETRIES} attempts failed: {last_error}")

    def _wait_for_timetable(self, date: str) -> dict:
        """Wait for the page's timetable for this date; prefer a non-stale one."""
        deadline = time.time() + self.RESPONSE_TIMEOUT_S
        fallback = None
        while time.time() < deadline:
            for url, body in self.timetables:
                if f"date={date}" not in url:
                    continue
                if not body.get("stale"):
                    return body
                fallback = body
            self.page.wait_for_timeout(500)
        if fallback is not None:
            self.logger.warning("Only a stale timetable was delivered, using it")
            return fallback
        raise Exception("No timetable response from the page")

    @staticmethod
    def _to_datetime(value) -> datetime:
        if isinstance(value, dict):          # new format: {"scheduled": ISO with offset, "expected": ...}
            value = value["scheduled"]
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=TZ)

    def parse(self, response: dict, route: Route = None) -> list[dict]:
        records = []
        origin_id = WESTBAHN_STATIONS.get(route.origin.name) if route else None
        dest_id = WESTBAHN_STATIONS.get(route.destination.name) if route else None

        for itin in response.get("data") or []:
            if "legs" not in itin:
                train = itin                 # old format: one flat train per entry
            else:
                legs = itin.get("legs") or []
                # direct trains only, and only if the train really stops at the requested station
                if len(legs) != 1 or itin.get("transfers") or legs[0].get("stid2") != itin.get("stid2"):
                    continue
                leg = legs[0]
                train = {
                    "departure":      itin["departure"],
                    "arrival":        itin["arrival"],
                    "prices":         leg.get("prices"),
                    "seatsAvailable": leg.get("seats_available"),
                    "trainnr":        (leg.get("train") or {}).get("number"),
                    "stid1":          itin.get("stid1"),
                    "stid2":          itin.get("stid2"),
                }
            prices = [p for p in train.get("prices") or [] if p.get("available") and p.get("price")]
            if not prices:
                continue     # no stop at the requested station (Stuttgart trains) or sold out
            try:
                dep = self._to_datetime(train["departure"])
                arr = self._to_datetime(train["arrival"])
            except Exception as e:
                self.logger.warning(f"Unparseable times skipped: {e}")
                continue

            for p in prices:
                tariff = TARIFF_LABELS.get(p.get("tariff"), p.get("tariff"))
                records.append({
                    "operator":        self.OPERATOR_NAME,
                    "origin":          route.origin.name if route else str(train.get("stid1")),
                    "destination":     route.destination.name if route else str(train.get("stid2")),
                    "origin_id":       origin_id,
                    "destination_id":  dest_id,
                    "departure_time":  dep,
                    "arrival_time":    arr,
                    "price_eur":       round(p["price"] / 100, 2),
                    "seats_available": train.get("seatsAvailable"),
                    "travel_class":    f"{p.get('class')}_{tariff}",
                    "train_number":    f"WB {train.get('trainnr')}",
                    "is_direct":       True,
                })

        self.logger.info(f"{len(records)} WESTbahn fares found")
        return records

    def close(self):
        for closer in (self.browser.close, self.playwright.stop):
            try:
                closer()
            except Exception:
                pass


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    from config.routes import ROUTES

    print("WESTbahn Crawler Test")
    print("=" * 50)

    # Routes are not yet tagged with "westbahn" in config/routes.py -> select by id
    routes = [r for r in ROUTES if r.route_id in ("vienna-munich", "munich-vienna")]
    crawler = WestbahnCrawler()
    collected = []
    try:
        for route in routes:
            for horizon in [7, 30]:
                date = (datetime.now() + timedelta(days=horizon)).strftime("%Y-%m-%d")
                t0 = time.time()
                try:
                    body = crawler.fetch(crawler.get_url(), crawler.get_params(route, date))
                    records = crawler.parse(body, route)
                    for r in records:
                        r["booking_horizon_days"] = horizon
                        r["route_id"] = route.route_id
                    valid = crawler.validate(records)
                    collected += valid
                    trains = sorted({r["train_number"] for r in valid})
                    sup = sorted(r["price_eur"] for r in valid if r["travel_class"] == "standard_super")
                    print(f"── {route.route_id:<14} {date}: {len(trains)}/{len(body.get('data') or [])} trains priced "
                          f"{trains}, {len(valid)} fares, standard_super "
                          f"{sup[0] if sup else '-'}-{sup[-1] if sup else '-'} EUR, {time.time() - t0:.0f}s")
                except Exception as e:
                    print(f"── {route.route_id:<14} {date}: ERROR {e}")
    finally:
        crawler.close()

    print(f"\n{len(collected)} records total:")
    for r in collected:
        print(f"  {r['route_id']:<14} +{r['booking_horizon_days']:<3} {r['train_number']:<7} "
              f"{r['departure_time']:%Y-%m-%d %H:%M%z} -> {r['arrival_time']:%H:%M}  "
              f"{r['travel_class']:<15} {r['price_eur']:>7.2f} EUR  {r['origin_id']} -> {r['destination_id']}")
