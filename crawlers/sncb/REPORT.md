# SNCB / NMBS International – report (operator id `sncb`)

**Status: done** – feasible, crawler works for brussels-amsterdam and amsterdam-brussels
(horizons +7 and +30 tested, real records printed). Branch `worktree-sncb-crawler`, file
`crawlers/sncb/sncb_crawler.py` (committed, not pushed).

## Feasibility verdict
| Question | Answer |
|---|---|
| Booking site | **www.b-europe.com** (SNCB-NMBS International). Headed Chromium gets results normally; only a Didomi cookie banner, no captcha/block. |
| belgiantrain.be | Shows *"Just a moment… We need to verify that you are not a robot"* → **blocked**, not used (it is the domestic site anyway). |
| Brussels-Midi ↔ Amsterdam CS | Results list mixes **Eurocity Direct (SNCB/NS)** and resold **Eurostar** (brand `THA`, labels "Eurostar 93xx/94xx") plus European Sleeper on some days. Every train is clearly labelled → trivial to separate. |
| EC Direct priced? | Yes, market/yield-managed prices in EUR: **Saver** ("Mid Flex") and **Flex** ("High Flex", flat 66.60 € 2nd / 100.90 € 1st), 2nd and 1st class. Saver 2nd observed 20.90–50.90 €, 1st 43.20–91.20 €. Eurostar on the same page: 29–109 €. |
| Distinct from Eurostar? | **Yes** – different trains (EC 95xx vs Eurostar 93xx), different product, about half the price, ~2h20 vs 1h57. Not a duplicate of our Eurostar data. |
| IC via Antwerp/Rotterdam | Not offered as a separate product on b-europe for this OD. Occasionally a late "EuroCity 92xx" (Amsterdam→Brussels, ~3.5 h) appears; it is kept (SNCB/NS EuroCity). |
| SNCB-own Brussels–Paris | **None.** b-europe only resells Eurostar, European Sleeper and OUIGO Train Classique on Brussels→Paris-Nord (checked 17 Dec 2026). Nothing to add there. |

**Worth adding: yes.** The EC Direct is the price-competitive alternative to Eurostar on
Amsterdam–Brussels (~16 trains/day/direction, hourly) and is exactly what the regulators
asked about.

**Important observation:** in the current timetable (Dec 2026) the EC Direct runs
**Brussels-Midi ↔ Schiphol Airport only**; b-europe sells it as a through ticket with a change
at Schiphol to/from the NS R84 shuttle to Amsterdam Centraal (2 legs, `transfers = 1`). The
crawler therefore stores `is_direct = False` and `train_number = "Eurocity Direct 9523/R84 8222"`.
If the dashboard filters on `is_direct`, SNCB would disappear on this corridor – see risks.

## How it works
- Headed Chromium opens b-europe.com once (refuses optional cookies), then for each route ×
  date opens the normal result URL the search form produces
  (`/EN/Booking/Tickets?origin=BEBMI&dest=NLASC&outbound=DD/MM/YYYY&...`).
- Reads the page's own `ShowTrainSelectionOutbound` response, then clicks "Later trains" like a
  visitor (~4–5 clicks) and reads each `GetAdditionalConnections` response until the next day
  shows up. No own HTTP calls.
- Keeps connections whose main train is Eurocity/EuroCity/Intercity and skips any connection
  with Eurostar / European Sleeper / OUIGO / TGV / ICE legs. One record per connection × class
  (SECOND / FIRST), cheapest available fare (normally Saver).
- Runtime ≈ 25–30 s per search (incl. paging + 3–6 s pause) → 2 routes × 14 horizons ≈ 13 min/day.
- Records ≈ 28–32 per search → **~850 records/day**.

## Sample records (printed by the test block)
```
amsterdam-brussels +7d  2026-12-03 06:48+0100 -> 09:11 R84 8223/Eurocity Direct 9516  SECOND 34.90 EUR direct=False
amsterdam-brussels +30d 2026-12-26 16:48+0100 -> 19:03 R84 8263/Eurocity Direct 9556  SECOND 20.90 EUR direct=False
amsterdam-brussels +30d 2026-12-26 20:49+0100 -> 00:17 R84 7579/EuroCity 9274         FIRST  51.00 EUR direct=False
brussels-amsterdam +7d  2026-12-03 21:49+0100 -> 00:25 Eurocity Direct 9583/R84 8184  FIRST  43.20 EUR direct=False
brussels-amsterdam +30d 2026-12-26 06:57+0100 -> 09:10 Eurocity Direct 9523/R84 8222  SECOND 26.90 EUR direct=False

{'operator': 'sncb', 'origin': 'Brussels-Midi', 'destination': 'Amsterdam Centraal',
 'origin_id': '8814001', 'destination_id': '8400058',
 'departure_time': datetime(2026, 12, 26, 6, 57, tzinfo=Europe/Brussels),
 'arrival_time': datetime(2026, 12, 26, 9, 10, tzinfo=Europe/Brussels),
 'price_eur': 26.9, 'seats_available': None, 'travel_class': 'SECOND',
 'train_number': 'Eurocity Direct 9523/R84 8222', 'is_direct': False,
 'booking_horizon_days': 30, 'route_id': 'brussels-amsterdam'}
```
Totals: amsterdam-brussels +7d 28 records (14 trains), +30d 32 (16); brussels-amsterdam +7d 32 (16), +30d 32 (16).

## Changes needed in shared files
1. **`config/routes.py`** – no new stations/routes. Add `"sncb"` to the operators of both existing routes:
   ```python
   Route(origin=AMSTERDAM, destination=BRUSSELS, operators=["eurostar", "sncb"],
         description="Amsterdam-Brussels (Eurostar, SNCB EC Direct)", route_id="amsterdam-brussels"),
   Route(origin=BRUSSELS, destination=AMSTERDAM, operators=["eurostar", "sncb"],
         description="Brussels-Amsterdam (Eurostar, SNCB EC Direct)", route_id="brussels-amsterdam"),
   ```
   (b-europe codes BEBMI / NLASC are kept in a dict inside the crawler, keyed by station name.)
2. **`scheduler/run_crawlers.py`** registry:
   ```python
   # headed Playwright, reads the responses of the normal b-europe.com result page
   "sncb":           ("crawlers.sncb.sncb_crawler",                     "SNCBCrawler",          BOOKING_HORIZONS),
   ```
   and add `sncb` to the VM's `RDH_CRAWLERS` (headed browser → runs under xvfb-run like eurostar).
3. **`operator_meta`**:
   ```sql
   INSERT INTO operator_meta (operator, mode, display_name, is_low_cost)
   VALUES ('sncb', 'rail', 'SNCB/NMBS (Eurocity Direct)', FALSE) ON CONFLICT DO NOTHING;
   ```
4. **Dashboard** (`dashboard/config.py` colors/labels, `dashboard/views/landing.py`):
   color `"sncb": "#0069b4"` (SNCB blue), label `"sncb": "SNCB / NMBS"`,
   landing: `"sncb": {"flag": "🇧🇪", "country": {"en": "Belgium", "de": "Belgien"}, "type": {"en": "Long-distance rail", "de": "Fernbahn"}}`.

## Open issues / risks
- **is_direct = False** for all EC Direct records while the service ends at Schiphol (needs R84 change). If dashboard views filter on direct trains, include sncb explicitly or relax the filter for this corridor. If the EC Direct is extended to Amsterdam Centraal again, records automatically become `is_direct=True` with a single leg.
- Only the cheapest fare per class is stored (Saver normally); the Flex fare is a flat 66.60/100.90 € and not stored.
- Prices are labelled by the site as "from" prices in the list ("may differ at next steps"); same basis as other list-page crawlers.
- The b-europe page structure (ASP.NET MVC + knockout) may change; the "Later trains" text locator is the main fragile point (English locale `/EN`).
- No bot protection observed on b-europe.com in ~10 searches; belgiantrain.be is protected and must not be used.
- The report was meant for `.claude/briefs/reports/sncb.md`, but this session was isolated to its worktree and couldn't write there; copy this file over.
