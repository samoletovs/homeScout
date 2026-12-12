# homeScout

homeScout is a property-intelligence pipeline for Baltic home-buying. It
combines listings, registered sale data, public geodata, deterministic scoring,
and Telegram delivery into a ranked decision aid.

## Solution flow

The first scan establishes a baseline without flooding the chat. Later scans
send individual cards for ranked new or price-dropped listings that pass the filters.

```mermaid
flowchart TD
    Timer["Scheduled scan"] --> Filter["Collect, deduplicate and filter listings"]
    Filter --> Seen{"First scan?"}
    Seen -->|Yes| Seed["Remember listings without sending alerts"]
    Seen -->|No| Rank["Enrich, value and rank qualifying changes"]
    Rank -->|Alerts enabled| Cards["Send top listings as Telegram cards"]
    Cards -->|Feedback integration enabled| Taste["Save reactions for future adviser notes"]
```

Follow the [scan pipeline](functions/pipeline.py), [scoring](functions/scoring.py)
and [feedback intake](functions/feedback.py).

## Research question

homeScout tests the nauroLabs question **"What's worth selling?"** Specifically,
it asks whether combining fragmented public and commercial data into timely,
explainable property advice creates more value than another listing alert.

## Why

Buying a family home in Mārupe / Rīga / Jūrmala means watching several portals, guessing
whether a price is fair, and reacting slowly. homeScout turns that into a monitored,
valued, ranked feed — a **decision aid, not just an alert bot**.

## What it does

1. **Ingest** new listings from ss.lv RSS + city24 JSON API + developer sites (deduped).
2. **Enrich** each with commute time (ORS/OSRM), nearby schools/kindergartens, school exam
   results from Latvia's open-data catalog, and a flood flag from LVĢMC's
   [flood hazard maps](https://geodata.lvgmc.lv/server/rest/services/Latvijas_pl%C5%ABdu_riska_un_pl%C5%ABdu_draudu_kartes_database2_MIL1/MapServer):
   the point is identified against the **1-in-100-year (1%) water-depth rasters** for spring
   floods on rivers and lakes (layer 29) and sea wind-surge on the coast (layer 81); any
   water depth flags the listing, and `HOMESCOUT_EXCLUDE_FLOOD` (default on) then drops it.
   Layer 111 ("Modelētās plūdu teritorijas") only outlines the modelled study areas and is
   not used. The maps are indicative, not parcel-level: a positive flag calls for due
   diligence, and a dry result does not prove a property is flood-free. A failed lookup
   leaves the risk unknown and the listing is kept.
3. **Value** — compare €/m² against nearby registered deals (VZD NĪTIS) → over/under-priced.
4. **Score** — hard filters + deterministic weighted-sum against family criteria.
5. **Auction watch** — surface izsoles.ta.gov.lv real-estate auctions + due-diligence checklist
   (see [Auction watch](#auction-watch-izsolestagovlv)).
6. **Notify + dashboard** — ranked shortlist to Telegram; browsable local board
   (see [Local dashboard](#local-dashboard)).

See [AGENTS.md](AGENTS.md) for the full build plan, data sources, and conventions.

## Stack

- Python 3.11 and Azure Functions v2
- Cosmos DB for durable state; SQLite for local development and tests
- Azure OpenAI for optional adviser text
- Telegram Bot API
- Bicep infrastructure

## Run locally

```bash
cd functions
pip install -r requirements.txt
python -m unittest discover ../tests
python ../scripts/run_once.py
```

The parser/scorer/store core is **stdlib-only** (tests need no network); `run_once`
does a real fetch and seeds the dedup store on first run.

## Listings API

`GET /api/listings` returns `200 OK` with an `application/json` array of stored
property listings (or `[]` when the store is empty), ordered by listing key.
It uses the same store as the pipeline: Cosmos DB when `COSMOS_ENDPOINT` is set,
otherwise SQLite at `HOMESCOUT_DB`.

The endpoint requires an Azure Functions key, supplied via the `x-functions-key`
header or `?code=` query parameter. Each record includes `key`, `source`, `url`,
`district`, `price`, `area_m2`, `rooms`, `first_seen`, `last_seen`, `score`,
`valuation`, `adviser`, `bucket`, `ppm2`, and `features` (a JSON object).
Unavailable values are `null`; unsaved features are `{}`. Feedback and internal
Cosmos DB metadata are not included. This reads already-ingested data; it does
not fetch new listings.

## Local dashboard

A browsable board of the stored listings that runs **only on your machine**. Nothing
is deployed, no Azure resource is added, and the Function App needs no CORS change.
`dashboard/server.py` (Python stdlib only, no install needed) binds to `127.0.0.1`,
calls `GET /api/listings` itself with the function key in the `x-functions-key`
header, and sends the browser HTML cards it has built and escaped. The browser never
receives the key.

1. Put the two settings in the git-ignored `.env` at the repository root (names are in
   [.env.example](.env.example); never commit values):

   | Variable | Value |
   |---|---|
   | `HOMESCOUT_LISTINGS_URL` | `https://<function-app>.azurewebsites.net/api/listings`, or `http://localhost:7071/api/listings` for `func start` |
   | `HOMESCOUT_FUNCTION_KEY` | the `get_listings` function key; can be empty for `func start`, which does not check keys |

   To read the key: `az functionapp function keys list -g <resource-group> -n <function-app> --function-name get_listings --query default -o tsv`.
   Variables set in the shell override `.env`.

2. Start the dashboard from the repository root and open <http://127.0.0.1:8765/>:

   ```bash
   python dashboard/server.py              # --port 9000 to change the port; Ctrl+C stops it
   ```

Each card shows district, rooms, price, area, €/m², score, valuation and a link to the
source listing. Cards are ordered by score, highest first. The page shows "Loading
listings…" while it waits, "No listings stored yet" for an empty store, and an error
banner when the API fails (refused key, HTTP error, unreachable host or a response that
is not a JSON list). Listing text is scraped third-party data, so every value is
HTML-escaped and only `http(s)` source URLs become links (`rel="noopener noreferrer"`).
Requests whose `Host` header is not `127.0.0.1:<port>` or `localhost:<port>` are
refused, so other web pages cannot read the board through DNS rebinding.

Test it with:

```bash
python -m pytest tests/test_dashboard.py -q
```

The tests start the dashboard against a fake listings API on localhost and check the
empty-store text, the populated listing fields, the API failure states, HTML escaping,
and that the key is not sent to the browser.

## Auction watch (izsoles.ta.gov.lv)

`sources.fetch_izsoles` runs the site's own search for open ownership sales (registration
still open) of flats in Rīga, Jūrmala and Mārupe and houses in Mārupe, and parses every
result page (up to 10). The search lives in a session cookie, so the adapter checks that
the results page echoes the requested region and category before trusting it. Rental-rights
auctions, movable property and non-residential premises (`neapdzīvojamā telpa`,
`komerctelpa`, which the flats category also returns) are skipped. izsoles cannot filter by
district, so Rīga auctions are kept only within `HOMESCOUT_IZSOLES_RIGA_KM` (default 3 km)
of the centre; auctions whose location is unknown are kept, but get no commute, school or
flood features (they never fall back to the town centre).

Each auction becomes a `Listing` with `is_auction=True`, `price` = start price, and:

| Field | Source |
|---|---|
| `auction_deadline` | closing date and time (result list / detail page) |
| `auction_register_by` | "Pieteikties var līdz" (detail page) |
| `auction_deposit` | "Nodrošinājuma maksa" in € (detail page) |
| `due_diligence` | `{check: {"status", "evidence"}}` for `title_debt`, `occupancy`, `inspection`, `cash_ready`; `occupancy` also has `rented` (the text says the flat is let now) |

Detail pages are fetched only for new auctions (up to `HOMESCOUT_ENRICH_CAP`); when they
carry no coordinates the street address is geocoded.

**Due-diligence policy.** The announcement text is scanned for risk phrases (mortgages,
encumbrances, bans, part shares; tenants or declared residents; "no inspection") and for
what it states (inspection date, "neizīrēts" / "nav izīrēts", the payment window). A check is either
`flagged` (a risk phrase was found) or `unverified` — **never passed**. Auctions are still
alerted; the Telegram card shows the start price, closing / registration dates, deposit
and the checklist, headed "nothing verified".

**Scoring.** The start price is not a market price: auctions get no under/fair/over
verdict, their value and €/m² criteria score neutral, and they are left out of the area
€/m² averages the adviser sees. With `HOMESCOUT_EXCLUDE_RENTED` on (the default), an
auction is dropped only when its text says the flat is let now ("izīrēts", "dzīvo
īrnieks", a signed or valid lease). Negated, past or questioned wording does not count:
"nav/nebija/netika/neesot izīrēts", "Īres līgums nav noslēgts", the previous tenants'
belongings, "nav zināms, vai … izīrēts", or a negated list ("nav ieķīlāts, iznomāts,
izīrēts"). A negation or "vai" in an earlier clause ("Īpašumā nav ūdens, dzīvoklis ir izīrēts",
also after a spaced dash) or sentence ("… vai e-pastu līdz 17.12.2026. Dzīvoklis …") does
not cancel it. Declared residents only flag the card. The checklist has no readiness
signal, so `HOMESCOUT_REQUIRE_READY` only reads the address and area text.

Limitations: HTML scraping breaks when the site layout changes (0 parsed auctions logs a
warning); title, debts and occupancy need a land-register or bailiff check before bidding;
shares of property (category 8) are not searched; auction fields are used for the alert
only and are not stored.

## Structure

- `functions/` — Azure Functions (Python v2), timer-triggered pipeline
  - `sources.py` — portal adapters (ss.lv, city24, izsoles.ta.gov.lv auctions; NĪTIS stub)
  - `parsers.py` — pure payload → `Listing` parsers
  - `auctions.py` — auction due-diligence checklist (flagged / unverified, never passed)
  - `enrich.py` / `geo.py` — geocode, nearest school/kindergarten, commute, flood map
  - `valuation.py` — €/m² vs area sold-deal medians (VZD NĪTIS)
  - `pipeline.py` — ingest → dedupe → store → enrich → value → notify
  - `scoring.py` — hard filters + weighted-sum (used from Phase 4)
  - `store.py` — SQLite dedup + price history + geocode cache
  - `models.py` — `Listing` / `Deal` / `ScoredListing`
- `infrastructure/` — Bicep (monitoring + Functions + Cosmos)
- `dashboard/` — local-only listings board (`server.py` + static page; see [Local dashboard](#local-dashboard))
- `tests/` — 134 offline unit tests (`tests/fixtures/` holds trimmed, redacted izsoles pages)
- `scripts/` — `run_once.py`; `refresh_amenities.py` + `refresh_deals.py` (dataset refresh)

## Data and privacy

The engine and public reference datasets live here. Budgets, shortlisted
addresses, offers, mortgage figures, and other personal data stay outside the
repository. Runtime secrets go in
`functions/local.settings.json` / SWA App Settings (both git-ignored), never in the repo.

## Status

**Active scaffold; phases 1-4 built.** ss.lv + city24 ingest, dedupe, Telegram alerts, enriched with
commute / nearest school / kindergarten / school exam results / €/m², each apartment flagged **under / fair /
over-priced** vs registered sold-deals (VZD NĪTIS), and listings **ranked by a weighted ⭐
score**. izsoles.ta.gov.lv auctions are ingested with a due-diligence checklist (Phase 5).
134 passing tests. Off the default SWA-React golden path (Python Functions + Cosmos,
like agentMode/mindMe) - deviation documented in [AGENTS.md](AGENTS.md). Phase 6 has
started with a local-only listings board ([Local dashboard](#local-dashboard)); price
history is next.

## License

MIT
