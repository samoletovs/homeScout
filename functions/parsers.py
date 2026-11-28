"""Pure parsers: raw feed payloads -> Listing objects (no I/O, unit-testable)."""
from __future__ import annotations

import html
import logging
import re
import xml.etree.ElementTree as ET
from typing import Optional

from auctions import assess_due_diligence
from models import Listing

log = logging.getLogger("homescout.parsers")


def _field(html_text: str, label: str) -> Optional[str]:
    """Extract the value after 'Label:' that sits inside one or more <b> tags."""
    match = re.search(re.escape(label) + r":\s*(?:<b>)+\s*([^<]+)", html_text)
    return match.group(1).strip() if match else None


def _num(text: Optional[str]) -> Optional[float]:
    """Parse a number, treating commas as thousands separators (e.g. '450,000')."""
    if not text:
        return None
    cleaned = text.replace("\xa0", " ").replace(",", "").replace(" ", "")
    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return float(match.group(0)) if match else None


def _sslv_id(link: str) -> str:
    """Compact, stable id from an ss.lv listing URL (its unique message slug).

    ss.lv URLs look like '.../marupe/epjdd.html' — the 'epjdd' stem is the site-wide
    unique ad id. Using it (not the full URL) keeps the store key and Telegram button
    callback_data (max 64 bytes) short.
    """
    slug = link.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    if slug.endswith(".html"):
        slug = slug[:-5]
    return slug or link


def parse_sslv(xml_text: str, area_hint: str = "", property_type: str = "apartment") -> list[Listing]:
    """Parse an ss.lv real-estate RSS feed into sale Listings (rentals skipped)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        log.exception("ss.lv RSS parse error (%s)", area_hint)
        return []

    listings: list[Listing] = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        desc = item.findtext("description") or ""
        if not link or not desc:
            continue
        if "€/mēn" in desc or "/mēn" in desc:
            continue  # rental — we only want sales
        price = _num(_field(desc, "Cena"))
        if not price or price <= 0:
            continue
        rooms = _num(_field(desc, "Ist."))
        listings.append(
            Listing(
                id=_sslv_id(link),
                source="ss.lv",
                url=link,
                title=html.unescape((item.findtext("title") or "").strip())[:120],
                price=price,
                area_m2=_num(_field(desc, "m²")),
                rooms=int(rooms) if rooms else None,
                floor=_field(desc, "Stāvs"),
                district=_field(desc, "Pagasts") or area_hint,
                description=area_hint,
                property_type=property_type,
            )
        )
    return listings


def parse_city24(objs: list[dict], target_areas: Optional[set[str]] = None) -> list[Listing]:
    """Parse city24 JSON objects into Listings, optionally filtered to target areas."""
    listings: list[Listing] = []
    for obj in objs:
        try:
            addr = obj.get("address") or {}
            names = {
                addr.get(key)
                for key in ("city_name", "district_name", "county_name", "parish_name", "village_name")
            }
            names.discard(None)
            if target_areas and not (names & target_areas):
                continue

            price = _num(str(obj.get("price"))) if obj.get("price") is not None else None
            if not price:
                continue

            attrs = obj.get("attributes") or {}
            energy = None
            cert = attrs.get("ENERGY_CERTIFICATE_TYPE")
            if isinstance(cert, list) and cert:
                energy = cert[0]
            floor = None
            if attrs.get("FLOOR") is not None:
                total = attrs.get("TOTAL_FLOORS")
                floor = f"{attrs['FLOOR']}/{total}" if total is not None else str(attrs["FLOOR"])

            size = obj.get("property_size")
            rooms = obj.get("room_count")
            district = addr.get("district_name") or addr.get("city_name") or addr.get("county_name")
            friendly = obj.get("friendly_id") or obj.get("id")
            listings.append(
                Listing(
                    id=str(obj.get("id")),
                    source="city24",
                    url=f"https://www.city24.lv/real-estate/{friendly}",
                    title=f"{district or ''}, {rooms or '?'}-r., {size or '?'} m²".strip(", "),
                    price=price,
                    area_m2=float(size) if size else None,
                    rooms=int(rooms) if rooms else None,
                    floor=floor,
                    district=district,
                    description=addr.get("city_name") or addr.get("county_name") or "",
                    lat=obj.get("latitude"),
                    lon=obj.get("longitude"),
                    energy_class=energy,
                    property_type="apartment",
                )
            )
        except Exception:
            log.exception("city24 parse error (id=%s)", obj.get("id"))
    return listings


# ── izsoles.ta.gov.lv (court / municipal e-auctions) ─────────────────────
_IZSOLES_ROW = re.compile(r'(?s)<tr[^>]*>\s*<td>\s*<div class="auction-list-summary">.*?</tr>')
_IZSOLES_NO_RESULTS = "search-no-results"
_REAL_ESTATE = "nekustamie īpašumi"
# Non-residential premises listed among flats ("..., Rīga, neapdzīvojamā telpa (kadastra ...").
_NON_RESIDENTIAL = re.compile(r"\b(?:neapdzīvojam|nedzīvojam)\w*\s+telp\w*|\bkomerctelp\w*", re.IGNORECASE)
_ROOM_WORDS = {"vien": 1, "div": 2, "trīs": 3, "četr": 4, "piec": 5, "seš": 6}


def _cell(row: str, cls: str) -> str:
    match = re.search(rf'(?s)<td class="[^"]*\b{cls}\b[^"]*">(.*?)</td>', row)
    if not match:
        return ""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", match.group(1))).split())


def _euro(text: Optional[str]) -> Optional[float]:
    """Parse izsoles money: '€ 16 900.00' (space thousands, '.' decimals)."""
    cleaned = re.sub(r"[^\d.,]", "", (text or "").replace("\xa0", ""))
    if not cleaned:
        return None
    if "," in cleaned and "." not in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned.replace(",", ""))
    except ValueError:
        return None


def _announcement_text(row: str) -> str:
    """The announcement HTML is stored HTML-escaped in a hidden div: unescape, strip tags."""
    match = re.search(r'(?s)<span class="auction-info">\s*<div class="hidden">(.*?)</div>\s*</span>', row)
    if not match:
        return ""
    markup = html.unescape(match.group(1))
    markup = re.sub(r"(?i)<sup>\s*2\s*</sup>", "²", markup)
    text = html.unescape(re.sub(r"<[^>]+>", " ", markup))
    return " ".join(text.split())


def _area(text: str) -> Optional[float]:
    unit = r"\s*(?:m²|m2|kv\.?\s?m)"
    for pattern in (
        rf"kopēj\w*\s+platīb\w*[^\d]{{0,20}}(\d+(?:[.,]\d+)?){unit}",
        rf"platīb\w*[^\d]{{0,20}}(\d+(?:[.,]\d+)?){unit}",
        rf"(\d+(?:[.,]\d+)?){unit}",
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            value = float(match.group(1).replace(",", "."))
            if value > 0:
                return value
    return None


def _rooms(text: str) -> Optional[int]:
    match = re.search(r"\b(\d{1,2})\s*-?\s*istab", text, re.IGNORECASE)
    if match:
        return int(match.group(1))
    match = re.search(r"\b(vien|div|trīs|četr|piec|seš)\w*\s*-?\s*istab", text, re.IGNORECASE)
    return _ROOM_WORDS[match.group(1).lower()] if match else None


def parse_izsoles_list(page: str, district: str = "", property_type: str = "apartment") -> list[Listing]:
    """Parse an izsoles.ta.gov.lv search-results page into auction Listings.

    Keeps residential real-estate sales only: movable property, rental-rights (nomas
    tiesību) auctions and non-residential premises are skipped. `price` is the start
    price; the due-diligence checklist is derived from the announcement text (see
    auctions.py). `district` is the searched region label and also goes into
    `description`, so valuation buckets and the scoring keyword filters never read the
    long legal announcement.
    """
    if not page or not page.strip():
        log.warning("izsoles %s: empty page", district)
        return []
    rows = _IZSOLES_ROW.findall(page)
    if not rows:
        if _IZSOLES_NO_RESULTS in page:
            log.info("izsoles %s: no open auctions", district)
        else:
            log.warning("izsoles %s: no auction table found (layout changed?)", district)
        return []

    listings: list[Listing] = []
    malformed = 0
    for row in rows:
        link = re.search(
            r'(?s)<div class="auction-list-address">\s*<a href="(https://izsoles\.ta\.gov\.lv/izsole/([0-9a-f-]{36}))">(.*?)</a>',
            row,
        )
        if not link:
            malformed += 1
            continue
        url, uid, title = link.group(1), link.group(2), " ".join(html.unescape(link.group(3)).split())
        if _cell(row, "__type").lower() != _REAL_ESTATE:
            continue
        text = _announcement_text(row)
        if "nomas tiesīb" in title.lower() or re.search(r"\biznomā\b", text[:400], re.IGNORECASE):
            continue  # renting the property out, not selling it
        if _NON_RESIDENTIAL.search(f"{title} {text[:600]}"):
            continue  # the object sold is named in the opening lines
        price = _euro(_cell(row, "__start_price"))
        if not price:
            malformed += 1
            continue
        end = re.findall(r"\d{2}\.\d{2}\.\d{4}|\d{1,2}:\d{2}", _cell(row, "__end_time"))
        coords = re.search(r'class="auction-map" data-lat="(-?[\d.]+)" data-long="(-?[\d.]+)"', row)
        listings.append(
            Listing(
                id=uid,
                source="izsoles",
                url=url,
                title=title[:120],
                price=price,
                area_m2=_area(text),
                rooms=_rooms(text),
                district=district or None,
                lat=float(coords.group(1)) if coords else None,
                lon=float(coords.group(2)) if coords else None,
                description=district,
                is_auction=True,
                property_type=property_type,
                auction_deadline=" ".join(end) or None,
                due_diligence=assess_due_diligence(text),
            )
        )
    if malformed:
        log.warning("izsoles %s: %d auction row(s) without address link or price (layout changed?)", district, malformed)
    return listings


def parse_izsoles_pages(page: str) -> int:
    """Number of result pages in an izsoles search (1 when there is no pagination)."""
    block = re.search(r'(?s)<ul class="pagination">(.*?)</ul>', page or "")
    if not block:
        return 1
    numbers = [int(n) for n in re.findall(r'href="https://izsoles\.ta\.gov\.lv/(\d+)"', block.group(1))]
    return max([1, *numbers])


def izsoles_filters_applied(page: str, region: str, category: str) -> bool:
    """True when the results page echoes the requested region and category as selected.

    A lost search session falls back to the unfiltered Latvia-wide list, which must not be
    labelled with the searched area.
    """
    region_ok = re.search(rf'<option value="{re.escape(region)}" data-iso="[^"]*"[^>]*\bselected\b', page or "")
    category_ok = re.search(
        rf'<option value="{re.escape(category)}" class="category_option[^"]*"[^>]*\bselected\b', page or ""
    )
    return bool(region_ok and category_ok)


def _info_value(page: str, label: str) -> str:
    match = re.search(
        r'(?s)<div class="info-parameter[^"]*">\s*' + re.escape(label)
        + r'\s*:?\s*</div>\s*<div class="info-value[^"]*">(.*?)</div>',
        page,
    )
    return match.group(1) if match else ""


def _date_time(raw: str) -> Optional[str]:
    match = re.search(r"\d{2}\.\d{2}\.\d{4}(?:\s+\d{1,2}:\d{2})?", raw)
    return " ".join(match.group(0).split()) if match else None


def parse_izsoles_detail(page: str) -> dict:
    """Pull the registration deadline, deposit, closing time, cadastre and coordinates
    from an auction detail page. Missing values are omitted from the dict."""
    out: dict = {}
    register_by = _date_time(_info_value(page, "Pieteikties var līdz"))
    deadline = _date_time(_info_value(page, "Izsoles noslēgums"))
    deposit = _euro(re.sub(r"<[^>]+>", "", _info_value(page, "Nodrošinājuma maksa")))
    start = _euro(re.sub(r"<[^>]+>", "", _info_value(page, "Sākumcena")))
    cadastre = re.search(r"Kadastra numurs\s*:\s*(?:<[^>]+>\s*)*([\d ]{6,})<", page)
    coords = re.search(
        r'(?s)class="announcement-coordinates">.{0,400}?data-lat="(-?[\d.]+)"\s*data-long="(-?[\d.]+)"',
        page,
    )
    if register_by:
        out["register_by"] = register_by
    if deadline:
        out["deadline"] = deadline
    if deposit:
        out["deposit"] = deposit
    if start:
        out["start_price"] = start
    if cadastre:
        out["cadastre"] = " ".join(cadastre.group(1).split())
    if coords:
        out["lat"], out["lon"] = float(coords.group(1)), float(coords.group(2))
    return out
