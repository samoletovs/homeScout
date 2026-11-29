"""Enrichment dataset tests (offline; uses the committed OSM asset)."""
import asyncio
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, call, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))

import enrich  # noqa: E402
from enrich import _amenities, nearby  # noqa: E402
from geo import nearest  # noqa: E402
from models import Listing  # noqa: E402


class FakeResponse:
    def __init__(self, data=None, text=""):
        self.data = data or {}
        self.text = text

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def _flood_identify(river, sea):
    """An ArcGIS identify payload for the 1% river (29) and sea-surge (81) depth rasters."""
    return {"results": [
        {"layerId": layer, "layerName": "Ūdens dziļums",
         "attributes": {"Classify.Pixel Value": "NoData" if value is None else value}}
        for layer, value in ((29, river), (81, sea))
    ]}


class FakeClient:
    def __init__(self):
        self.urls = []

    async def get(self, url, **kwargs):
        self.urls.append(url)
        if url == enrich.FLOOD_IDENTIFY_URL:
            return FakeResponse(_flood_identify(None, None))
        if url == enrich.SCHOOL_RESULTS_DATASET_URL:
            return FakeResponse({
                "success": True,
                "result": {"resources": [{
                    "format": "CSV",
                    "url": "https://data.gov.lv/dati/school-results.csv",
                    "last_modified": "2025-01-01",
                }]},
            })
        if url.endswith("school-results.csv"):
            return FakeResponse(text="Skolas nosaukums;Vidējais rezultāts (%)\nRīgas skola;80,0\nRīgas skola;90,0\n")
        if "/route/v1/driving/" in url:
            return FakeResponse({"routes": [{"duration": 750}]})
        raise AssertionError(f"Unexpected URL: {url}")


class FakeOrsClient:
    async def post(self, url, **kwargs):
        return FakeResponse({"durations": [[600]]})

    async def get(self, url, **kwargs):
        raise AssertionError("OSRM should not be used when ORS succeeds")


class AmenitiesDatasetTests(unittest.TestCase):
    def test_dataset_loads(self):
        self.assertGreater(len(_amenities()), 50)

    def test_nearby_filters_by_kind(self):
        schools = nearby("school")
        self.assertTrue(schools)
        self.assertTrue(all(p["kind"] == "school" for p in schools))
        self.assertTrue(all("lat" in p and "lon" in p for p in schools))

    def test_nearest_school_in_riga_is_close(self):
        # A central-Rīga point should have a school within a few km.
        best = nearest(56.9496, 24.1052, nearby("school"))
        self.assertIsNotNone(best)
        self.assertLess(best[1], 3.0)


class AdditionalSourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        enrich._school_ratings_cache = None

    def tearDown(self):
        enrich._school_ratings_cache = None

    async def test_flood_risk_identifies_one_percent_depth_rasters_not_study_area(self):
        client = AsyncMock()
        client.get.return_value = FakeResponse(_flood_identify(None, None))

        with patch("enrich.asyncio.sleep", new_callable=AsyncMock):
            await enrich.flood_risk(56.975, 24.17, client)

        request = client.get.await_args
        self.assertTrue(request.args[0].endswith("/MapServer/identify"))
        self.assertNotIn("/111/", request.args[0])
        params = request.kwargs["params"]
        self.assertEqual(params["layers"], "all:29,81")
        self.assertEqual(params["geometryType"], "esriGeometryPoint")
        self.assertEqual(
            json.loads(params["geometry"]),
            {"x": 24.17, "y": 56.975, "spatialReference": {"wkid": 4326}},
        )

    async def test_flood_risk_teika_outside_flood_extent_is_false(self):
        # Live identify response for Teika (56.975, 24.17): inside the modelled study area
        # (layer 111) but dry in both 1% scenarios.
        client = AsyncMock()
        client.get.return_value = FakeResponse(_flood_identify(None, None))

        with patch("enrich.asyncio.sleep", new_callable=AsyncMock):
            self.assertIs(await enrich.flood_risk(56.975, 24.17, client), False)

    async def test_flood_risk_water_depth_in_either_scenario_is_true(self):
        for river, sea in (("2", None), (None, "3")):
            with self.subTest(river=river, sea=sea):
                client = AsyncMock()
                client.get.return_value = FakeResponse(_flood_identify(river, sea))
                with patch("enrich.asyncio.sleep", new_callable=AsyncMock):
                    self.assertTrue(await enrich.flood_risk(57.0, 24.06, client))

    async def test_flood_risk_missing_scenario_is_unknown(self):
        client = AsyncMock()
        client.get.return_value = FakeResponse({"results": _flood_identify(None, None)["results"][:1]})

        with patch("enrich.asyncio.sleep", new_callable=AsyncMock), self.assertLogs(
            "homescout.enrich", level="ERROR"
        ):
            self.assertIsNone(await enrich.flood_risk(56.95, 24.11, client))

    async def test_flood_risk_lookups_are_serialised_and_rate_limited(self):
        original_sleep = asyncio.sleep
        active = 0
        peak = 0

        async def slow_get(*_args, **_kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await original_sleep(0)
            active -= 1
            return FakeResponse(_flood_identify(None, None))

        client = AsyncMock()
        client.get.side_effect = slow_get
        with patch("enrich.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await asyncio.gather(*(enrich.flood_risk(56.95, 24.11, client) for _ in range(3)))

        self.assertEqual(peak, 1)
        self.assertEqual(sleep.await_args_list, [call(enrich._FLOOD_RATE_LIMIT_SECONDS)] * 3)

    async def test_flood_risk_arcgis_error_response_is_unknown(self):
        client = AsyncMock()
        client.get.return_value = FakeResponse({
            "error": {"code": 400, "message": "Invalid query"},
        })

        with self.assertLogs("homescout.enrich", level="ERROR") as logs:
            with patch("enrich.asyncio.sleep", new_callable=AsyncMock):
                self.assertIsNone(await enrich.flood_risk(56.95, 24.11, client))

        self.assertIn("flood map query error", logs.output[0])

    async def test_flood_risk_failure_keeps_listing_processable_and_unset(self):
        listing = Listing(id="flood-fail", source="city24", url="u", lat=56.95, lon=24.11)
        client = AsyncMock()
        client.get.side_effect = RuntimeError("service unavailable")
        with patch("enrich.nearby", return_value=[]), patch(
            "enrich.commute_minutes", new_callable=AsyncMock, return_value=None
        ):
            result = await enrich.enrich_listing(listing, client, MagicMock())

        self.assertIs(result, listing)
        self.assertIsNone(listing.flood_risk)
        self.assertNotIn("flood_risk", listing.features)

    async def test_enrich_all_uses_osrm_and_school_results(self):
        client = FakeClient()
        listing = Listing(
            id="1", source="test", url="https://example.test/1",
            lat=56.95, lon=24.11,
        )
        school_points = [{"name": "Rīgas skola", "lat": 56.95, "lon": 24.11}]
        with patch("enrich.ORS_API_KEY", ""), patch(
            "enrich.nearby",
            side_effect=lambda kind: school_points if kind == "school" else [],
        ):
            await enrich.enrich_all([listing], client, object())

        self.assertEqual(listing.commute_min, 12.5)
        self.assertFalse(listing.flood_risk)
        self.assertFalse(listing.features["flood_risk"])
        self.assertEqual(listing.features["school_rating"], 85.0)
        self.assertEqual(listing.features["schools"], 1.0)
        self.assertTrue(any("/route/v1/driving/" in url for url in client.urls))
        self.assertEqual(client.urls.count(enrich.SCHOOL_RESULTS_DATASET_URL), 1)

    async def test_ors_remains_primary_commute_source(self):
        with patch("enrich.ORS_API_KEY", "test-key"):
            minutes = await enrich.commute_minutes(56.95, 24.11, FakeOrsClient())
        self.assertEqual(minutes, 10.0)

    def test_school_rating_parser_handles_latvian_headers_and_decimal_commas(self):
        ratings = enrich._parse_school_ratings(
            "Skolas kods;Izglītības iestādes nosaukums;Vidējais rezultāts (%)\n"
            "123;Rīgas skola;82,5\n"
        )
        self.assertEqual(ratings["rigasskola"], 82.5)

    async def test_school_ratings_logs_catalog_and_resource_failures(self):
        resource_url = "https://data.gov.lv/dati/school-results.csv"
        dataset = FakeResponse({
            "success": True,
            "result": {"resources": [{"format": "CSV", "url": resource_url}]},
        })
        cases = [
            ([RuntimeError("catalog unavailable")], enrich.SCHOOL_RESULTS_DATASET_URL, "catalog unavailable"),
            ([dataset, RuntimeError("CSV unavailable")], resource_url, "CSV unavailable"),
        ]
        for responses, url, error in cases:
            with self.subTest(url=url):
                client = AsyncMock()
                client.get.side_effect = responses
                with self.assertLogs("homescout.enrich", level="ERROR") as logs:
                    self.assertEqual(await enrich.school_ratings(client), {})
                self.assertIn("school ratings fetch failed", logs.output[0])
                self.assertIn(url, logs.output[0])
                self.assertIn(error, logs.output[0])
                self.assertIsNone(enrich._school_ratings_cache)

    async def test_school_ratings_logs_invalid_catalog(self):
        client = AsyncMock()
        client.get.return_value = FakeResponse({"success": False})
        with self.assertLogs("homescout.enrich", level="ERROR") as logs:
            self.assertEqual(await enrich.school_ratings(client), {})
        self.assertIn(enrich.SCHOOL_RESULTS_DATASET_URL, logs.output[0])
        self.assertIn("school results dataset lookup failed", logs.output[0])
        self.assertIsNone(enrich._school_ratings_cache)


class AmenitiesCacheTests(unittest.TestCase):
    def test_missing_dataset_is_cached_as_empty(self):
        with patch.object(enrich, "_amenities_cache", None), patch.object(
            enrich, "_AMENITIES_PATH", "/missing/amenities.json"
        ):
            self.assertEqual(enrich._amenities(), [])
            with patch("builtins.open", side_effect=AssertionError("dataset should be cached")):
                self.assertEqual(enrich._amenities(), [])


class GeocodeTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_cached_coordinates_without_request(self):
        store = MagicMock()
        store.get_geo.return_value = (56.9, 24.1)
        client = AsyncMock()
        self.assertEqual(await enrich.geocode("Mārupe", client, store), (56.9, 24.1))
        client.get.assert_not_awaited()

    async def test_success_stores_coordinates_and_waits_for_rate_limit(self):
        response = MagicMock()
        response.json.return_value = [{"lat": "56.9", "lon": "24.1"}]
        client = AsyncMock()
        client.get.return_value = response
        store = MagicMock()
        store.get_geo.return_value = None

        with patch("enrich.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await enrich.geocode("Mārupe", client, store)

        self.assertEqual(result, (56.9, 24.1))
        store.put_geo.assert_called_once_with("Mārupe", 56.9, 24.1)
        sleep.assert_awaited_once_with(1.0)
        self.assertEqual(client.get.await_args.args[0], enrich.NOMINATIM_URL)

    async def test_concurrent_requests_are_serialized_and_paced(self):
        original_sleep = asyncio.sleep
        active_requests = 0
        max_active_requests = 0
        cooldown_started = asyncio.Event()
        release_cooldown = asyncio.Event()
        sleep_calls = 0

        async def get(*args, **kwargs):
            nonlocal active_requests, max_active_requests
            active_requests += 1
            max_active_requests = max(max_active_requests, active_requests)
            await original_sleep(0)
            active_requests -= 1
            return FakeResponse([{"lat": "56.9", "lon": "24.1"}])

        async def rate_limit_sleep(seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 1:
                cooldown_started.set()
                await release_cooldown.wait()

        client = AsyncMock()
        client.get.side_effect = get
        store = MagicMock()
        store.get_geo.return_value = None

        with patch("enrich.asyncio.sleep", new_callable=AsyncMock) as sleep:
            sleep.side_effect = rate_limit_sleep
            first = asyncio.create_task(enrich.geocode("Mārupe", client, store))
            await cooldown_started.wait()
            second = asyncio.create_task(enrich.geocode("Rīga", client, store))
            await original_sleep(0)
            requests_during_cooldown = client.get.await_count
            release_cooldown.set()
            results = await asyncio.gather(first, second)

        self.assertEqual(results, [(56.9, 24.1), (56.9, 24.1)])
        self.assertEqual(requests_during_cooldown, 1)
        self.assertEqual(max_active_requests, 1)
        self.assertEqual(sleep.await_args_list, [call(1.0)] * 2)

    async def test_empty_search_result_returns_none(self):
        response = MagicMock()
        response.json.return_value = []
        client = AsyncMock()
        client.get.return_value = response
        store = MagicMock()
        store.get_geo.return_value = None

        with patch("enrich.asyncio.sleep", new_callable=AsyncMock):
            self.assertIsNone(await enrich.geocode("unknown", client, store))
        store.put_geo.assert_not_called()

    async def test_request_failure_returns_none(self):
        client = AsyncMock()
        client.get.side_effect = RuntimeError("network unavailable")
        store = MagicMock()
        store.get_geo.return_value = None
        with patch("enrich.asyncio.sleep", new_callable=AsyncMock) as sleep, self.assertLogs(
            "homescout.enrich", level="ERROR"
        ) as logs:
            self.assertIsNone(await enrich.geocode("Mārupe", client, store))
        sleep.assert_awaited_once_with(1.0)
        self.assertIn("geocode failed: Mārupe", logs.output[0])
        self.assertIn("network unavailable", logs.output[0])
        store.put_geo.assert_not_called()


class CommuteTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_api_key_skips_request(self):
        client = AsyncMock()
        with patch.object(enrich, "ORS_API_KEY", ""):
            self.assertIsNone(await enrich.commute_minutes(56.9, 24.1, client))
        client.post.assert_not_awaited()

    async def test_parses_response_and_sends_lon_lat_order(self):
        response = MagicMock()
        response.json.return_value = {"durations": [[1200]]}
        client = AsyncMock()
        client.post.return_value = response
        destination = (56.95, 24.11)

        with patch.object(enrich, "ORS_API_KEY", "test-key"), patch.object(
            enrich, "COMMUTE_DEST", destination
        ):
            minutes = await enrich.commute_minutes(56.9, 24.1, client)

        self.assertEqual(minutes, 20.0)
        request = client.post.await_args.kwargs
        self.assertEqual(request["json"]["locations"], [[24.1, 56.9], [24.11, 56.95]])
        self.assertEqual(request["headers"]["Authorization"], "test-key")

    async def test_concurrent_requests_are_serialized_and_paced(self):
        original_sleep = asyncio.sleep
        active_requests = 0
        max_active_requests = 0
        cooldown_started = asyncio.Event()
        release_cooldown = asyncio.Event()
        sleep_calls = 0

        async def post(*args, **kwargs):
            nonlocal active_requests, max_active_requests
            active_requests += 1
            max_active_requests = max(max_active_requests, active_requests)
            await original_sleep(0)
            active_requests -= 1
            return FakeResponse({"durations": [[600]]})

        async def rate_limit_sleep(seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 1:
                cooldown_started.set()
                await release_cooldown.wait()

        client = AsyncMock()
        client.post.side_effect = post

        with patch.object(enrich, "ORS_API_KEY", "test-key"), patch(
            "enrich.asyncio.sleep", new_callable=AsyncMock
        ) as sleep:
            sleep.side_effect = rate_limit_sleep
            first = asyncio.create_task(enrich.commute_minutes(56.9, 24.1, client))
            await cooldown_started.wait()
            second = asyncio.create_task(enrich.commute_minutes(56.8, 24.2, client))
            await original_sleep(0)
            requests_during_cooldown = client.post.await_count
            release_cooldown.set()
            results = await asyncio.gather(first, second)

        self.assertEqual(results, [10.0, 10.0])
        self.assertEqual(requests_during_cooldown, 1)
        self.assertEqual(max_active_requests, 1)
        self.assertEqual(sleep.await_args_list, [call(1.0)] * 2)

    async def test_request_failure_returns_none(self):
        client = AsyncMock()
        client.post.side_effect = RuntimeError("service unavailable")
        with patch.object(enrich, "ORS_API_KEY", "test-key"), patch(
            "enrich.asyncio.sleep", new_callable=AsyncMock
        ) as sleep:
            self.assertIsNone(await enrich.commute_minutes(56.9, 24.1, client))
        sleep.assert_awaited_once_with(1.0)


class EnrichListingTests(unittest.IsolatedAsyncioTestCase):
    async def test_enriches_existing_coordinates_and_populates_features(self):
        listing = Listing(
            id="1", source="city24", url="u", lat=56.9, lon=24.1, price=200000, area_m2=100
        )
        schools = [{"lat": 56.901, "lon": 24.1, "kind": "school"}]
        kindergartens = [{"lat": 56.902, "lon": 24.1, "kind": "kindergarten"}]
        client = AsyncMock()
        with patch("enrich.nearby", side_effect=lambda kind: {
            "school": schools, "kindergarten": kindergartens
        }[kind]), patch(
            "enrich.flood_risk", new_callable=AsyncMock, return_value=True
        ), patch(
            "enrich.commute_minutes", new_callable=AsyncMock, return_value=22.5
        ) as commute:
            result = await enrich.enrich_listing(listing, client, MagicMock())

        self.assertIs(result, listing)
        self.assertAlmostEqual(listing.nearest_school_km, nearest(56.9, 24.1, schools)[1], places=2)
        self.assertEqual(listing.nearest_kindergarten_km, round(nearest(56.9, 24.1, kindergartens)[1], 2))
        self.assertEqual(listing.commute_min, 22.5)
        self.assertTrue(listing.flood_risk)
        self.assertTrue(listing.features["flood_risk"])
        self.assertEqual(listing.features["commute"], 22.5)
        self.assertEqual(listing.features["price_per_m2"], 2000)
        self.assertEqual(listing.features["size"], 100)
        commute.assert_awaited_once_with(56.9, 24.1, client)

    async def test_returns_unchanged_when_geocoding_fails(self):
        listing = Listing(id="1", source="ss.lv", url="u", district="Mārupe")
        client, store = AsyncMock(), MagicMock()
        with patch("enrich.geocode", new_callable=AsyncMock, return_value=None) as geocode, patch(
            "enrich.commute_minutes", new_callable=AsyncMock
        ) as commute:
            result = await enrich.enrich_listing(listing, client, store)

        self.assertIs(result, listing)
        geocode.assert_awaited_once_with("Mārupe, Latvija", client, store)
        commute.assert_not_awaited()

    async def test_enrich_all_respects_cap(self):
        listings = [Listing(id=str(i), source="x", url="u") for i in range(4)]
        with patch("enrich.enrich_listing", new_callable=AsyncMock) as enrich_one, patch(
            "enrich.geocode", new_callable=AsyncMock, return_value=None
        ):
            await enrich.enrich_all(listings, AsyncMock(), MagicMock(), cap=2)
        self.assertEqual(enrich_one.await_count, 2)
        self.assertEqual([call.args[0].id for call in enrich_one.await_args_list], ["0", "1"])

    async def test_enrich_all_checks_flood_risk_beyond_full_enrichment_cap(self):
        listings = [
            Listing(id=str(i), source="x", url="u", lat=56.9, lon=24.1 + i)
            for i in range(3)
        ]
        with patch("enrich.enrich_listing", new_callable=AsyncMock) as enrich_one, patch(
            "enrich.flood_risk", new_callable=AsyncMock, side_effect=[False, True]
        ) as check_flood:
            await enrich.enrich_all(listings, AsyncMock(), MagicMock(), cap=1)

        self.assertEqual(enrich_one.await_count, 1)
        self.assertEqual(
            [call.args[:2] for call in check_flood.await_args_list],
            [(56.9, 25.1), (56.9, 26.1)],
        )
        self.assertFalse(listings[1].flood_risk)
        self.assertTrue(listings[2].flood_risk)
        self.assertTrue(listings[2].features["flood_risk"])

    async def test_enrich_all_geocodes_for_flood_check_beyond_full_enrichment_cap(self):
        listing = Listing(id="ss", source="ss.lv", url="u", district="Mārupe")
        with patch(
            "enrich.geocode", new_callable=AsyncMock, return_value=(56.95, 24.11)
        ) as geocode, patch(
            "enrich.flood_risk", new_callable=AsyncMock, return_value=False
        ) as check_flood:
            await enrich.enrich_all([listing], AsyncMock(), MagicMock(), cap=0)

        geocode.assert_awaited_once_with("Mārupe, Latvija", unittest.mock.ANY, unittest.mock.ANY)
        check_flood.assert_awaited_once_with(56.95, 24.11, unittest.mock.ANY)
        self.assertFalse(listing.flood_risk)


if __name__ == "__main__":
    unittest.main()
