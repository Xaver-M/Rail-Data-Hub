"""
SNCB / NMBS International Crawler - prices from the normal b-europe.com booking page.

A real (headed) Chromium opens the public SNCB International result page for each
route x date, exactly like a visitor coming from the search form (same URL the form
produces). The page itself loads its train list (ShowTrainSelectionOutbound) and,
per click on "Later trains", further connections (GetAdditionalConnections). The
crawler only reads those responses (no own API calls). On the VM the browser runs
under xvfb-run, like Italo / Eurostar / SJ.

b-europe.com also resells Eurostar, European Sleeper and OUIGO trains. Those are
skipped (we collect them from the operators themselves); only connections whose main
train is a SNCB/NS Eurocity (Direct) / Intercity are kept. NS feeder legs (e.g. the
R84 Schiphol - Amsterdam Centraal shuttle) stay part of the connection and its price.

- Prices in EUR, adult, single, public fares (Saver = "Mid Flex", Flex = "High Flex")
- One record per connection x class (SECOND / FIRST), cheapest available fare
"""

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

import json
import random
from datetime import datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

from crawlers.base.base_crawler import BaseCrawler
from config.routes import Route


HOME_URL = "https://www.b-europe.com/EN"
RESULT_URL = "https://www.b-europe.com/EN/Booking/Tickets"
FIRST_PAGE_PATH = "/BookingTrainSelection/ShowTrainSelectionOutbound"
MORE_PAGE_PATH = "/BookingTrainSelection/GetAdditionalConnections"

TZ = ZoneInfo("Europe/Brussels")       # Brussels and Amsterdam: same zone

# station name (config/routes.py) -> (b-europe station code, UIC)
STATIONS = {
    "Brussels-Midi":      ("BEBMI", "8814001"),
    "Amsterdam Centraal": ("NLASC", "8400058"),
}

# Main trains sold by SNCB International that are NOT SNCB/NS products -> skip
FOREIGN_PREFIXES = ("eurostar", "european sleeper", "ouigo", "tgv", "ice", "thalys", "nightjet")
# SNCB/NS products we keep
OWN_PREFIXES = ("eurocity", "ec ", "intercity", "ic ")

CLASSES = {"secondClass": "SECOND", "firstClass": "FIRST"}

# 1 adult, no reduction card - same value the search form puts into the URL
TRAVEL_PARTY = quote(quote(json.dumps({"P": [{"T": "A", "BDT": ""}], "M": False}, separators=(",", ":"))))


class SNCBCrawler(BaseCrawler):

    OPERATOR_NAME = "sncb"
    RESPONSE_TIMEOUT_MS = 45000
    MAX_PAGES = 10                   # "Later trains" clicks; ~5 cover a full day
    MIN_SLEEP = 3.0                  # seconds between searches
    MAX_SLEEP = 6.0

    def __init__(self):
        super().__init__()
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(headless=False)
        self.context = self.browser.new_context(locale="en-GB", viewport={"width": 1400, "height": 1000})
        self.page = self.context.new_page()
        self.cookies_handled = False
        self.logger.info("SNCB crawler ready (Playwright)")

    def get_url(self) -> str:
        return RESULT_URL

    def get_params(self, route: Route, date: str) -> dict:
        for st in (route.origin, route.destination):
            if st.name not in STATIONS:
                raise ValueError(f"No b-europe station code for {st.name}")
        d = datetime.strptime(date, "%Y-%m-%d")
        return {
            "autoactivatestep2": "true",
            "origin": STATIONS[route.origin.name][0],
            "dest": STATIONS[route.destination.name][0],
            "traveltype": "OneWay",
            "outbound": quote(d.strftime("%d/%m/%Y"), safe=""),
            "outboundt": "0",
            "outboundtp": "DepartureTime",
            "comfortclass": "2",
            "compactQsm": "false",
            "ticketlanguage": "",
            "travelparty": TRAVEL_PARTY,
            "_date": date,          # internal, not part of the URL
        }

    # ── browser ──────────────────────────────────────────────

    def _handle_cookies(self):
        """Open the home page once per browser context and refuse optional cookies."""
        if self.cookies_handled:
            return
        self.page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
        try:
            btn = self.page.locator("#didomi-notice-disagree-button")
            btn.wait_for(timeout=10000)
            btn.click()
            self.page.wait_for_timeout(1000)
        except Exception:
            pass
        self.cookies_handled = True

    @staticmethod
    def _days(body: dict) -> list[dict]:
        zone = body.get("trainSelectionZoneData") or body
        return (zone.get("trainSelectionData") or {}).get("days") or []

    def fetch(self, url: str, params: dict = None, headers: dict = None) -> dict:
        """Load the result page, click "Later trains" until the search day is complete.
        Returns {"date": "YYYY-MM-DD", "days": [day, ...]} with all loaded days."""
        params = dict(params)
        date = params.pop("_date")
        target = url + "?" + "&".join(f"{k}={v}" for k, v in params.items())
        last_error = None

        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                self._handle_cookies()
                with self.page.expect_response(lambda r: FIRST_PAGE_PATH in r.url,
                                               timeout=self.RESPONSE_TIMEOUT_MS) as info:
                    self.page.goto(target, wait_until="domcontentloaded", timeout=60000)
                resp = info.value
                if resp.status != 200:
                    raise Exception(f"HTTP {resp.status}")
                days = self._days(resp.json())
                if not days:
                    raise Exception("No train list in response")

                for _ in range(self.MAX_PAGES):
                    if any(d.get("Day", "")[:10] > date for d in days):
                        break                       # next day reached -> search day complete
                    later = self.page.get_by_text("Later trains", exact=False).first
                    if not later.is_visible():
                        break
                    self.page.wait_for_timeout(random.uniform(800, 1600))
                    with self.page.expect_response(lambda r: MORE_PAGE_PATH in r.url,
                                                   timeout=self.RESPONSE_TIMEOUT_MS) as more:
                        later.click()
                    if more.value.status != 200:
                        break
                    new_days = self._days(more.value.json())
                    if not any(d.get("connections") for d in new_days):
                        break
                    days.extend(new_days)
                return {"date": date, "days": days}
            except Exception as e:
                last_error = e
                self.logger.warning(f"Attempt {attempt}/{self.MAX_RETRIES} failed: {e}")
                self.page.wait_for_timeout(self.RETRY_DELAY * 1000 * attempt)
            finally:
                self.page.wait_for_timeout(random.uniform(self.MIN_SLEEP, self.MAX_SLEEP) * 1000)

        raise Exception(f"All {self.MAX_RETRIES} attempts failed: {last_error}")

    # ── parsing ──────────────────────────────────────────────

    @staticmethod
    def _legs(conn: dict) -> list[dict]:
        """Train legs (without walks) from the first offer that carries details."""
        for cls in CLASSES:
            for page in ((conn.get(cls) or {}).get("seat") or {}).get("pages") or []:
                for o in page.get("connectionOffers") or []:
                    legs = (o.get("getOfferDetailsResponse") or {}).get("legs") or []
                    if legs:
                        return [l for l in legs if not l.get("isWalk")]
        return []

    @staticmethod
    def _is_own(legs: list[dict]) -> bool:
        labels = [(l.get("trainLabel") or "").lower() for l in legs]
        if any(lb.startswith(FOREIGN_PREFIXES) for lb in labels):
            return False
        return any(lb.startswith(OWN_PREFIXES) for lb in labels)

    @staticmethod
    def _cheapest(conn: dict, cls: str) -> float | None:
        prices = []
        for page in ((conn.get(cls) or {}).get("seat") or {}).get("pages") or []:
            for o in page.get("connectionOffers") or []:
                p = o.get("price")
                if isinstance(p, (int, float)) and p > 0:
                    prices.append(float(p))
        return min(prices) if prices else None

    def parse(self, response: dict, route: Route = None) -> list[dict]:
        records = []
        seen = set()
        for day in response.get("days") or []:
            day_date = (day.get("Day") or "")[:10]
            if day_date != response.get("date"):
                continue
            for conn in day.get("connections") or []:
                if conn.get("isNotBookableSoldOut") or conn.get("isNotBookableYet"):
                    continue
                legs = self._legs(conn)
                if not legs or not self._is_own(legs):
                    continue
                train = "/".join(l.get("trainLabel") or "?" for l in legs)
                key = (conn.get("departureTimeLabel"), train)
                if key in seen:
                    continue
                seen.add(key)

                try:
                    dep = datetime.strptime(f"{day_date} {conn['departureTimeLabel']}",
                                            "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
                    arr = datetime.strptime(f"{day_date} {conn['arrivalTimeLabel']}",
                                            "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
                    if conn.get("arrivalOnNextDay") or arr <= dep:
                        arr += timedelta(days=1)
                except Exception as e:
                    self.logger.warning(f"Unparseable times skipped: {e}")
                    continue

                for cls, cls_name in CLASSES.items():
                    price = self._cheapest(conn, cls)
                    if price is None:
                        continue
                    records.append({
                        "operator":        self.OPERATOR_NAME,
                        "origin":          route.origin.name if route else legs[0].get("origin"),
                        "destination":     route.destination.name if route else legs[-1].get("destination"),
                        "origin_id":       STATIONS[route.origin.name][1] if route else None,
                        "destination_id":  STATIONS[route.destination.name][1] if route else None,
                        "departure_time":  dep,
                        "arrival_time":    arr,
                        "price_eur":       price,
                        "seats_available": None,
                        "travel_class":    cls_name,
                        "train_number":    train,
                        "is_direct":       conn.get("transfers") == 0,
                    })

        self.logger.info(f"{len(records)} SNCB fares found")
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
    from config.routes import ROUTES

    sys.stdout.reconfigure(encoding="utf-8")
    print("SNCB Crawler Test")
    print("=" * 50)

    # routes exist already (Eurostar); "sncb" is not yet in their operators list
    route_ids = ["brussels-amsterdam", "amsterdam-brussels"]
    routes = [r for r in ROUTES if r.route_id in route_ids]

    crawler = SNCBCrawler()
    try:
        for route in routes:
            for horizon in [7, 30]:
                date = (datetime.now() + timedelta(days=horizon)).strftime("%Y-%m-%d")
                try:
                    body = crawler.fetch(crawler.get_url(), crawler.get_params(route, date))
                    valid = crawler.validate(crawler.parse(body, route))
                    for r in valid:
                        r["booking_horizon_days"] = horizon
                        r["route_id"] = route.route_id
                    second = [r for r in valid if r["travel_class"] == "SECOND"]
                    prices = sorted(r["price_eur"] for r in second)
                    rng = f"{prices[0]:.2f}-{prices[-1]:.2f} EUR" if prices else "-"
                    print(f"\n── {route.route_id:<20} +{horizon}d ({date}): {len(valid)} records, "
                          f"{len(second)} trains, 2nd class {rng}")
                    for r in valid:
                        print(f"   {r['departure_time']:%Y-%m-%d %H:%M%z} -> {r['arrival_time']:%H:%M} "
                              f"{r['train_number']:<32} {r['travel_class']:<6} {r['price_eur']:>7.2f} EUR "
                              f"direct={r['is_direct']}")
                except Exception as e:
                    print(f"── {route.route_id:<20} +{horizon}d: ERROR {e}")
        if routes and valid:
            print("\nSample record:", valid[0])
    finally:
        crawler.close()
