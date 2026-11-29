"""Source adapters — fetch raw payloads and delegate to pure parsers.

Active: ss.lv RSS, city24 JSON and izsoles.ta.gov.lv auctions (HTML — the site has no
API or feed). VZD NĪTIS deals are still stubbed below. Prefer structured feeds over HTML
scraping.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Optional

from config import (
    CITY24_TARGET_AREAS,
    CITY24_URL,
    ENRICH_CAP,
    IZSOLES_MAX_PAGES,
    IZSOLES_RIGA_CENTRE,
    IZSOLES_RIGA_CENTRE_KM,
    IZSOLES_SEARCHES,
    IZSOLES_URL,
    SSLV_FEEDS,
)
from enrich import geocode
from geo import haversine_km
from models import Deal, Listing
from parsers import (
    izsoles_filters_applied,
    parse_city24,
    parse_izsoles_detail,
    parse_izsoles_list,
    parse_izsoles_pages,
    parse_sslv,
)

if TYPE_CHECKING:
    import httpx

    from store import Store

log = logging.getLogger("homescout.sources")


async def fetch_sslv(client: "httpx.AsyncClient") -> list[Listing]:
    listings: list[Listing] = []
    for url, area, kind in SSLV_FEEDS:
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            items = parse_sslv(resp.text, area, kind)
            if items:
                log.info("ss.lv %s: %d sale listings", area, len(items))
            else:
                log.warning("ss.lv %s: 0 sale listings (feed layout changed?)", area)
            listings.extend(items)
        except Exception:
            log.exception("ss.lv fetch failed: %s", url)
    return listings


async def fetch_city24() -> list[Listing]:
    """Fetch city24 via curl_cffi (browser-TLS impersonation) — its API is Cloudflare-fronted."""
    try:
        from curl_cffi.requests import AsyncSession
    except ImportError:
        log.warning("curl_cffi not installed — city24 skipped (Cloudflare TLS check)")
        return []
    try:
        async with AsyncSession() as session:
            resp = await session.get(CITY24_URL, impersonate="chrome", timeout=25)
        if resp.status_code != 200:
            log.warning("city24 returned HTTP %s", resp.status_code)
            return []
        data = resp.json()
        items = parse_city24(data, CITY24_TARGET_AREAS)
        log.info("city24: %d listings in target areas (of %d)", len(items), len(data))
        return items
    except Exception:
        log.exception("city24 fetch failed")
        return []


async def _izsoles_page(client: "httpx.AsyncClient", url: str) -> str:
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.text


async def _izsoles_search(
    client: "httpx.AsyncClient", area: str, region: str, category: str, kind: str
) -> list[Listing]:
    """Run one filtered search (open real-estate sales) and parse every result page."""
    form = {
        "type": "1",  # real estate
        "ownership_type": "owner",  # ownership sales, not rental rights
        "region": region,
        "category": category,
        "auction_state": "can_register",  # registration still open
        "init-search": "on",
    }
    resp = await client.post(IZSOLES_URL, data=form)  # 302 → results live in the session
    if resp.status_code >= 400:
        resp.raise_for_status()
    page = await _izsoles_page(client, IZSOLES_URL)
    if not izsoles_filters_applied(page, region, category):
        log.warning("izsoles %s %s: search filters not applied (session lost?) — skipped", area, kind)
        return []
    items = parse_izsoles_list(page, area, kind)
    for number in range(2, min(parse_izsoles_pages(page), IZSOLES_MAX_PAGES) + 1):
        items.extend(parse_izsoles_list(await _izsoles_page(client, f"{IZSOLES_URL}{number}"), area, kind))
    return items


def in_search_area(listing: Listing) -> bool:
    """izsoles cannot filter by district, so Rīga auctions are kept only near the centre,
    matching the centre-only ss.lv feeds. Other sources and unknown locations pass."""
    if listing.source != "izsoles" or listing.district != "Rīga":
        return True
    if listing.lat is None or listing.lon is None:
        return True
    return haversine_km(listing.lat, listing.lon, *IZSOLES_RIGA_CENTRE) <= IZSOLES_RIGA_CENTRE_KM


async def fetch_izsoles(client: "httpx.AsyncClient") -> list[Listing]:
    """izsoles.ta.gov.lv court / municipal real-estate auctions (is_auction=True).

    Searches run one after another: the site keeps the search filters in a session cookie.
    """
    listings: list[Listing] = []
    parsed = 0
    for area, region, category, kind in IZSOLES_SEARCHES:
        try:
            items = await _izsoles_search(client, area, region, category, kind)
        except Exception:
            log.exception("izsoles fetch failed: %s %s", area, kind)
            continue
        parsed += len(items)
        kept = [lst for lst in items if in_search_area(lst)]
        log.info("izsoles %s %s: %d open auctions, %d in the search area", area, kind, len(items), len(kept))
        listings.extend(kept)
    if not parsed:
        log.warning("izsoles: 0 real-estate auctions in any search (site layout changed?)")
    return listings


def _street_query(listing: Listing) -> str:
    """Geocoding query: the auction address without the flat number."""
    street = re.sub(r"(\d[\w/]*)\s*-\s*\d+\w*(?=\s*(?:,|$))", r"\1", listing.title or "")
    parts = [street]
    if listing.district and listing.district.lower() not in street.lower():
        parts.append(listing.district)
    parts.append("Latvija")
    return ", ".join(part for part in parts if part)


async def enrich_auctions(
    listings: list[Listing],
    client: "httpx.AsyncClient",
    store: Optional["Store"] = None,
    cap: int = ENRICH_CAP,
) -> None:
    """Add detail-page facts (registration deadline, deposit, coordinates) to up to `cap`
    izsoles auctions in place. Without page coordinates the street address is geocoded,
    so later enrichment does not fall back to the town centre."""
    for listing in [lst for lst in listings if lst.source == "izsoles"][:cap]:
        try:
            detail = parse_izsoles_detail(await _izsoles_page(client, listing.url))
        except Exception:
            log.exception("izsoles detail fetch failed: %s", listing.url)
            detail = {}
        listing.auction_register_by = detail.get("register_by") or listing.auction_register_by
        listing.auction_deposit = detail.get("deposit") or listing.auction_deposit
        listing.auction_deadline = detail.get("deadline") or listing.auction_deadline
        if (listing.lat is None or listing.lon is None) and "lat" in detail:
            listing.lat, listing.lon = detail["lat"], detail["lon"]
        if (listing.lat is None or listing.lon is None) and store is not None:
            coords = await geocode(_street_query(listing), client, store)
            if coords:
                listing.lat, listing.lon = coords


async def fetch_all(client: "httpx.AsyncClient") -> list[Listing]:
    ss, c24, auctions = await asyncio.gather(fetch_sslv(client), fetch_city24(), fetch_izsoles(client))
    return [*ss, *c24, *auctions]


# ── Later-phase stubs (kept for the roadmap) ─────────────────────────────
class VzdNitisDeals:
    """VZD NĪTIS sold deals — data.gov.lv CKAN (Phase 3 valuation layer)."""

    name = "vzd-nitis"

    def fetch_deals(self) -> list[Deal]:
        log.info("TODO(Phase 3): download NĪTIS deals")
        return []
