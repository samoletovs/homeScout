"""izsoles.ta.gov.lv auction ingestion tests (offline; trimmed, redacted HTML fixtures)."""
import asyncio
import os
import sys
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))

import enrich  # noqa: E402
import notify  # noqa: E402
import sources  # noqa: E402
from auctions import CHECKS, FLAGGED, UNVERIFIED, assess_due_diligence  # noqa: E402
from config import IZSOLES_URL  # noqa: E402
from models import Listing  # noqa: E402
from parsers import (  # noqa: E402
    izsoles_filters_applied,
    parse_izsoles_detail,
    parse_izsoles_list,
    parse_izsoles_pages,
)
from scoring import WEIGHTS, HardFilters, passes_hard_filters, score_listing  # noqa: E402
from store import Store  # noqa: E402
from valuation import value_listing  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
UID = "00000000-0000-4000-8000-00000000000{}"


def fixture(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


def by_id(listings):
    return {lst.id: lst for lst in listings}


class ListParsingTests(unittest.TestCase):
    def setUp(self):
        self.listings = parse_izsoles_list(fixture("izsoles_list.html"), "Rīga", "apartment")

    def test_real_estate_rows_become_auction_listings(self):
        found = by_id(self.listings)
        self.assertEqual(set(found), {UID.format(1), UID.format(2)})
        bailiff = found[UID.format(1)]
        self.assertEqual(bailiff.source, "izsoles")
        self.assertTrue(bailiff.is_auction)
        self.assertEqual(bailiff.url, f"https://izsoles.ta.gov.lv/izsole/{UID.format(1)}")
        self.assertEqual(bailiff.title, "Parauga iela 1 - 2, Jūrmala")
        self.assertEqual(bailiff.price, 17300.0)
        self.assertEqual(bailiff.area_m2, 38.1)
        self.assertEqual(bailiff.auction_deadline, "28.12.2026 13:00")
        self.assertEqual((bailiff.lat, bailiff.lon), (56.968, 23.77))
        self.assertEqual(bailiff.district, "Rīga")
        self.assertEqual(bailiff.property_type, "apartment")
        municipal = found[UID.format(2)]
        self.assertEqual(municipal.price, 9000.0)
        self.assertEqual(municipal.area_m2, 20.9)
        self.assertEqual(municipal.rooms, 1)
        self.assertIsNone(municipal.lat)
        self.assertEqual(municipal.auction_deadline, "10.12.2026 13:00")

    def test_rental_rights_and_movable_property_are_skipped(self):
        titles = [lst.title for lst in self.listings]
        self.assertFalse(any("nomas" in t or "HYUNDAI" in t for t in titles))

    def test_rental_is_skipped_from_the_announcement_text_alone(self):
        page = fixture("izsoles_list.html").replace(
            "Nekustamā īpašuma Parauga ielā 5, Rīgā nomas tiesību elektroniska izsole", "Parauga iela 5, Rīga"
        )
        ids = {lst.id for lst in parse_izsoles_list(page, "Rīga", "apartment")}
        self.assertNotIn(UID.format(3), ids)

    def test_non_residential_premises_are_skipped(self):
        for wording in ("neapdzīvojamā telpa", "nedzīvojamās telpas", "komerctelpa"):
            with self.subTest(wording=wording):
                page = fixture("izsoles_list.html").replace("neizīrēts 1-istabas dzīvoklis", wording)
                ids = [lst.id for lst in parse_izsoles_list(page, "Rīga", "apartment")]
                self.assertEqual(ids, [UID.format(1)])

    def test_pages_and_filter_echo(self):
        page = fixture("izsoles_list.html")
        self.assertEqual(parse_izsoles_pages(page), 2)
        self.assertTrue(izsoles_filters_applied(page, "7", "3"))
        self.assertFalse(izsoles_filters_applied(page, "4", "3"))
        self.assertFalse(izsoles_filters_applied(page, "7", "2"))
        self.assertEqual(parse_izsoles_pages(fixture("izsoles_no_results.html")), 1)

    def test_no_results_page_is_empty_without_a_warning(self):
        with self.assertLogs("homescout.parsers", "INFO") as logs:
            self.assertEqual(parse_izsoles_list(fixture("izsoles_no_results.html"), "Mārupe", "apartment"), [])
        self.assertFalse([r for r in logs.records if r.levelname == "WARNING"])

    def test_empty_or_malformed_pages_return_nothing_and_warn(self):
        broken_rows = fixture("izsoles_list.html").replace('<a href="https://izsoles.ta.gov.lv/izsole/', "<a href=\"")
        for page in ("", "<html><body>Servisa darbs</body></html>", broken_rows):
            with self.subTest(page=page[:40]), self.assertLogs("homescout.parsers", "WARNING"):
                self.assertEqual(parse_izsoles_list(page, "Rīga", "apartment"), [])


class DetailParsingTests(unittest.TestCase):
    def test_detail_page_facts(self):
        self.assertEqual(
            parse_izsoles_detail(fixture("izsoles_detail.html")),
            {
                "register_by": "17.12.2026 23:59",
                "deadline": "28.12.2026 13:00",
                "deposit": 1730.0,
                "start_price": 17300.0,
                "cadastre": "1300 000 0000",
                "lat": 56.968,
                "lon": 23.77,
            },
        )

    def test_missing_detail_facts_are_omitted(self):
        self.assertEqual(parse_izsoles_detail(fixture("izsoles_no_results.html")), {})


class DueDiligenceTests(unittest.TestCase):
    def setUp(self):
        self.found = by_id(parse_izsoles_list(fixture("izsoles_list.html"), "Rīga", "apartment"))

    def test_every_check_is_present_and_none_passes(self):
        for listing in self.found.values():
            self.assertEqual(set(listing.due_diligence), set(CHECKS))
            for check in listing.due_diligence.values():
                self.assertIn(check["status"], (FLAGGED, UNVERIFIED))

    def test_bailiff_sale_flags_encumbrances(self):
        dd = self.found[UID.format(1)].due_diligence
        self.assertEqual(dd["title_debt"]["status"], FLAGGED)
        self.assertIn("hipotēka", dd["title_debt"]["evidence"])
        # "iznomāt (izīrēt)" in the mortgage clause is a ban, not a tenant.
        self.assertEqual(dd["occupancy"], {"status": UNVERIFIED, "evidence": [], "rented": False})
        self.assertEqual(dd["inspection"], {"status": UNVERIFIED, "evidence": []})
        # The payment window, not the creditor's 5-day reply window.
        self.assertEqual(dd["cash_ready"], {"status": UNVERIFIED, "evidence": ["viena mēneša laikā"]})

    def test_municipal_sale_quotes_what_it_states_but_stays_unverified(self):
        dd = self.found[UID.format(2)].due_diligence
        self.assertEqual(dd["title_debt"], {"status": UNVERIFIED, "evidence": []})
        self.assertEqual(dd["occupancy"], {"status": UNVERIFIED, "evidence": ["neizīrēts"], "rented": False})
        self.assertEqual(dd["inspection"], {"status": UNVERIFIED, "evidence": ["apskate tiks nodrošināta 17.11.2026"]})
        self.assertEqual(dd["cash_ready"], {"status": UNVERIFIED, "evidence": ["divu nedēļu laikā"]})

    def test_risk_phrases_are_flagged(self):
        self.assertEqual(assess_due_diligence("Dzīvoklī dzīvo īrnieks.")["occupancy"]["status"], FLAGGED)
        self.assertEqual(
            assess_due_diligence("Dzīvoklī ir deklarētas personas.")["occupancy"]["status"], FLAGGED
        )
        self.assertEqual(
            assess_due_diligence("Īpašuma apskate nav iespējama.")["inspection"]["status"], FLAGGED
        )
        part = assess_due_diligence("Pārdod 1/2 domājamo daļu no divistabu dzīvokļa Nr. 4.")
        self.assertEqual(part["title_debt"]["status"], FLAGGED)

    def test_building_share_of_a_whole_flat_is_not_a_part_sale(self):
        dd = assess_due_diligence("dzīvoklis un kopīpašuma 2090/72790 domājamās daļas no mājas")
        self.assertEqual(dd["title_debt"]["status"], UNVERIFIED)

    def test_debt_is_flagged_but_the_verb_to_show_is_not(self):
        self.assertEqual(assess_due_diligence("Objekts parādīts kartē.")["title_debt"]["status"], UNVERIFIED)
        self.assertEqual(
            assess_due_diligence("Dzīvoklim ir komunālo maksājumu parāds.")["title_debt"]["evidence"], ["parāds"]
        )

    def test_long_scraped_text_is_checked_quickly(self):
        for text in ("x" * 50000, "apskat" * 8334, "samaksa viena mēneša laikā. " * 1800):
            with self.subTest(text=text[:12]):
                start = time.perf_counter()
                dd = assess_due_diligence(text + " Dzīvoklis ir izīrēts.")
                self.assertLess(time.perf_counter() - start, 1.0)
                self.assertTrue(dd["occupancy"]["rented"])


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.auction = by_id(parse_izsoles_list(fixture("izsoles_list.html"), "Rīga", "apartment"))[UID.format(1)]
        self.auction.auction_register_by = "17.12.2026 23:59"
        self.auction.auction_deposit = 1730.0

    def test_russian_card_shows_the_unverified_checklist(self):
        with patch.object(notify, "COMM_LANGUAGE", "ru"):
            text = notify.format_listing(self.auction)
        self.assertIn("стартовая цена €17,300", text)
        self.assertIn("регистрация до 17.12.2026 23:59", text)
        self.assertIn("залог €1,730", text)
        self.assertIn("Право/долги: ⚠️ риск", text)
        self.assertIn("Заселённость: ❔ не проверено", text)
        self.assertIn("Наличные: ❔ не проверено — viena mēneša laikā", text)

    def test_english_card_never_says_passed(self):
        with patch.object(notify, "COMM_LANGUAGE", "en"):
            text = notify.format_listing(self.auction)
        self.assertIn("start price €17,300", text)
        self.assertIn("Check before bidding (nothing verified):", text)
        for label in ("Title/debts: ⚠️ flagged", "Occupancy: ❔ unverified", "Inspection: ❔ unverified",
                      "Cash-ready: ❔ unverified"):
            self.assertIn(label, text)
        self.assertNotIn("passed", text.lower())

    def test_regular_listing_card_is_unchanged(self):
        plain = Listing(id="1", source="ss.lv", url="https://ss.lv/x", title="Flat", price=200000)
        with patch.object(notify, "COMM_LANGUAGE", "en"):
            text = notify.format_listing(plain)
        self.assertNotIn("Auction", text)
        self.assertNotIn("start price", text)


class FakeResponse:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeIzsolesClient:
    def __init__(self, pages):
        self.pages = pages
        self.posts = []
        self.gets = []

    async def post(self, url, data=None, **kwargs):
        self.posts.append((url, data))
        return FakeResponse(status_code=302)

    async def get(self, url, **kwargs):
        self.gets.append(url)
        if url not in self.pages:
            raise AssertionError(f"Unexpected URL: {url}")
        return FakeResponse(self.pages[url])


class InSearchAreaTests(unittest.TestCase):
    def auction(self, **kwargs):
        return Listing(id="a", source="izsoles", url="u", title="t", price=1, district="Rīga", **kwargs)

    def test_riga_auctions_are_kept_only_near_the_centre(self):
        self.assertTrue(sources.in_search_area(self.auction(lat=56.95, lon=24.11)))
        self.assertFalse(sources.in_search_area(self.auction(lat=56.968, lon=23.77)))
        self.assertTrue(sources.in_search_area(self.auction()))  # location unknown

    def test_other_sources_and_towns_pass(self):
        far = {"lat": 56.968, "lon": 23.77}
        self.assertTrue(sources.in_search_area(Listing(id="b", source="ss.lv", url="u", title="t", price=1,
                                                       district="Rīga", **far)))
        jurmala = self.auction(**far)
        jurmala.district = "Jūrmala"
        self.assertTrue(sources.in_search_area(jurmala))


class FetchIzsolesTests(unittest.TestCase):
    def pages(self):
        page = fixture("izsoles_list.html")
        return {
            IZSOLES_URL: page,
            f"{IZSOLES_URL}2": page.replace("-8000-00000000000", "-8000-10000000000"),
        }

    def test_searches_every_page_and_keeps_riga_centre(self):
        client = FakeIzsolesClient(self.pages())
        with patch.object(sources, "IZSOLES_SEARCHES", [("Rīga", "7", "3", "apartment")]):
            listings = asyncio.run(sources.fetch_izsoles(client))
        # The Jūrmala-coordinate rows fall outside the Rīga radius; rows without coordinates stay.
        self.assertEqual([lst.id for lst in listings], [UID.format(2), "00000000-0000-4000-8000-100000000002"])
        self.assertEqual(client.gets, [IZSOLES_URL, f"{IZSOLES_URL}2"])
        url, form = client.posts[0]
        self.assertEqual(url, IZSOLES_URL)
        self.assertEqual(
            form,
            {"type": "1", "ownership_type": "owner", "region": "7", "category": "3",
             "auction_state": "can_register", "init-search": "on"},
        )

    def test_results_without_the_requested_filters_are_ignored(self):
        client = FakeIzsolesClient(self.pages())
        with patch.object(sources, "IZSOLES_SEARCHES", [("Jūrmala", "4", "3", "apartment")]), \
                self.assertLogs("homescout.sources", "WARNING") as logs:
            self.assertEqual(asyncio.run(sources.fetch_izsoles(client)), [])
        self.assertIn("filters not applied", "\n".join(logs.output))
        self.assertEqual(client.gets, [IZSOLES_URL])

    def test_fetch_all_includes_auctions(self):
        async def none(*args):
            return []

        async def one(client):
            return [Listing(id="a", source="izsoles", url="u", title="t", price=1, is_auction=True)]

        with patch.object(sources, "fetch_sslv", none), patch.object(sources, "fetch_city24", none), \
                patch.object(sources, "fetch_izsoles", one):
            self.assertEqual([lst.source for lst in asyncio.run(sources.fetch_all(object()))], ["izsoles"])


class EnrichAuctionsTests(unittest.TestCase):
    def test_detail_page_fills_registration_deposit_and_coordinates(self):
        listing = Listing(id="a", source="izsoles", url="https://izsoles.ta.gov.lv/izsole/a", title="t",
                          price=17300, district="Jūrmala", is_auction=True)
        client = FakeIzsolesClient({listing.url: fixture("izsoles_detail.html")})
        asyncio.run(sources.enrich_auctions([listing], client))
        self.assertEqual(listing.auction_register_by, "17.12.2026 23:59")
        self.assertEqual(listing.auction_deposit, 1730.0)
        self.assertEqual(listing.auction_deadline, "28.12.2026 13:00")
        self.assertEqual((listing.lat, listing.lon), (56.968, 23.77))

    def test_street_is_geocoded_when_the_page_has_no_coordinates(self):
        listing = Listing(id="b", source="izsoles", url="https://izsoles.ta.gov.lv/izsole/b",
                          title="Parauga iela 3A-21, Rīga", price=9000, district="Rīga", is_auction=True)
        other = Listing(id="c", source="ss.lv", url="https://ss.lv/c", title="t", price=1)
        store = Store()
        store.put_geo("Parauga iela 3A, Rīga, Latvija", 56.95, 24.11)
        client = FakeIzsolesClient({listing.url: fixture("izsoles_no_results.html")})
        asyncio.run(sources.enrich_auctions([listing, other], client, store))
        self.assertEqual((listing.lat, listing.lon), (56.95, 24.11))
        self.assertEqual(client.gets, [listing.url])  # non-auction listings are not fetched


class AuctionEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.auction = by_id(parse_izsoles_list(fixture("izsoles_list.html"), "Jūrmala", "apartment"))[UID.format(1)]

    def test_unknown_location_gets_no_town_centre_features(self):
        self.auction.lat = self.auction.lon = None
        store = Store()
        store.put_geo("Jūrmala, Latvija", 56.97, 23.79)  # the town-centre fallback query
        with patch("enrich.commute_minutes", new_callable=AsyncMock, return_value=30.0), \
                patch("enrich.school_ratings", new_callable=AsyncMock, return_value={}):
            asyncio.run(enrich.enrich_all([self.auction], object(), store))
        self.assertIsNone(self.auction.lat)
        self.assertIsNone(self.auction.commute_min)
        self.assertIsNone(self.auction.nearest_school_km)
        self.assertNotIn("commute", self.auction.features)
        self.assertNotIn("schools", self.auction.features)
        self.assertEqual(self.auction.features.get("size"), self.auction.area_m2)

    def test_unknown_location_beyond_cap_gets_no_town_centre_flood_flag(self):
        self.auction.lat = self.auction.lon = None
        store = Store()
        store.put_geo("Jūrmala, Latvija", 56.97, 23.79)  # the town-centre fallback query
        with patch("enrich.flood_risk", new_callable=AsyncMock, return_value=True) as check_flood:
            asyncio.run(enrich.enrich_all([self.auction], object(), store, cap=0))
        self.assertIsNone(self.auction.lat)
        self.assertIsNone(self.auction.flood_risk)
        self.assertNotIn("flood_risk", self.auction.features)
        check_flood.assert_not_awaited()

    def test_start_price_gets_no_market_verdict(self):
        value_listing(self.auction, {"buckets": {"Jūrmala": {"median_ppm2": 1100.0}}})  # 454 €/m² start price
        self.assertIsNone(self.auction.valuation)
        self.assertNotIn("value", self.auction.features)

    def test_start_price_is_scored_neutral(self):
        with patch("enrich.commute_minutes", new_callable=AsyncMock, return_value=30.0), \
                patch("enrich.school_ratings", new_callable=AsyncMock, return_value={}):
            asyncio.run(enrich.enrich_listing(self.auction, object(), Store()))
        self.assertNotIn("price_per_m2", self.auction.features)
        self.auction.features.update({"value": 1.0, "price_per_m2": self.auction.price_per_m2})
        _, breakdown = score_listing(self.auction)
        self.assertEqual(breakdown["value"], WEIGHTS["value"] * 0.5)
        self.assertEqual(breakdown["price_per_m2"], WEIGHTS["price_per_m2"] * 0.5)

    def test_start_price_stays_out_of_area_stats(self):
        flat = Listing(id="f", source="ss.lv", url="https://ss.lv/f", price=200000, area_m2=50, district="Jūrmala")
        store = Store()
        store.filter_new([flat, self.auction])
        for listing in (flat, self.auction):
            store.save_evaluation(listing, "Jūrmala")
        self.assertEqual(store.area_stats("Jūrmala"), {"count": 1, "avg_ppm2": 4000.0})

        from cosmos_store import CosmosStore
        cosmos = CosmosStore.__new__(CosmosStore)
        cosmos._listings = Mock()
        cosmos._listings.read_item.return_value = {"key": f"izsoles:{self.auction.id}"}
        cosmos.save_evaluation(self.auction, "Jūrmala")
        self.assertIsNone(cosmos._listings.replace_item.call_args.kwargs["body"]["ppm2"])

    def test_only_letting_now_fails_the_rented_filter(self):
        filters = HardFilters(min_rooms=None, min_area=None)  # the fixture flat is small
        vacant = (
            "Dzīvoklis nav izīrēts.",
            "Dzīvoklis ir piegružots ar iepriekšējo īrnieku sadzīves priekšmetiem.",
            "Dzīvoklī deklarēto personu nav.",
            "Īres līgums nav noslēgts.",
            "Iemītnieku nav.",
            "Dzīvoklis ir neizīrēts.",
            "Dzīvoklis nebija izīrēts.",
            "Dzīvoklis netika izīrēts.",
            "Saskaņā ar parādnieka sniegto informāciju dzīvoklis neesot izīrēts.",
            "Nav zināms, vai dzīvoklis ir izīrēts.",
            "Nav zināms vai dzīvoklis ir izīrēts.",
            "Tiesu izpildītājam nav ziņu, vai dzīvoklis ir izīrēts.",
            "Nekustamais īpašums nav ieķīlāts, iznomāts, izīrēts vai citādi apgrūtināts.",
            "Dzīvoklis iepriekš izīrēts.",
            "DZĪVOKLIS NEBIJA IZĪRĒTS.",
            "Nav zināms, vai e-pastā minētais dzīvoklis ir izīrēts.",
            "Nav zināms, vai līdz 2027. gadam dzīvoklis ir izīrēts.",
        )
        for text in vacant:
            with self.subTest(text=text):
                self.auction.due_diligence = assess_due_diligence(text)
                self.assertTrue(passes_hard_filters(self.auction, filters))
        let = (
            "Dzīvoklī dzīvo īrnieks.",
            "Dzīvoklis ir izīrēts.",
            "Ar īrnieku ir noslēgts īres līgums.",
            "Īpašumā nav ūdens, dzīvoklis ir izīrēts.",
            "Dzīvoklim nav balkona; dzīvoklī dzīvo īrnieks.",
            "Dzīvoklī deklarēto personu nav, bet dzīvoklis ir izīrēts.",
            "Dzīvoklis ir izīrēts, nav parādu.",
            "Īpašumā nav ūdens. Dzīvoklis ir izīrēts.",
            "Dzīvoklis izīrēts līdz 2027. gadam.",
            "DZĪVOKLIS IR IZĪRĒTS.",
            "Pieteikties pa tālruni vai e-pastu līdz 17.12.2026. Dzīvoklis ir izīrēts.",
            "Tālrunis vai e-pasts uzziņām 60000000. Dzīvoklis ir izīrēts.",
            "Pieteikties pa tālruni vai e-pastu līdz 17.12.2026. Izīrēts dzīvoklis.",
            "Dzīvoklis ir izīrēts līdz 2027. gada 1. jūnijam.",
            "Īpašumā nav ūdens – dzīvoklis ir izīrēts.",
            "Īpašumā nav ūdens — dzīvoklis ir izīrēts.",
            "Īpašumā nav ūdens - dzīvoklis ir izīrēts.",
        )
        for text in let:
            with self.subTest(text=text):
                self.auction.due_diligence = assess_due_diligence(text)
                self.assertEqual(self.auction.due_diligence["occupancy"]["status"], FLAGGED)
                self.assertFalse(passes_hard_filters(self.auction, filters))
        filters.exclude_rented = False
        self.assertTrue(passes_hard_filters(self.auction, filters))

    def test_not_let_wording_is_quoted_not_flagged(self):
        dd = assess_due_diligence("Dzīvoklis nav izīrēts.")
        self.assertEqual(dd["occupancy"], {"status": UNVERIFIED, "evidence": ["nav izīrēts"], "rented": False})


if __name__ == "__main__":
    unittest.main()
