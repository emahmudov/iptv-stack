import threading
import time
import unittest
from unittest.mock import patch

from iptv_stack import check


class ThrottleTests(unittest.TestCase):
    def test_per_host_concurrency_is_capped(self):
        active, peak, lock = {"n": 0}, {"n": 0}, threading.Lock()

        def fake_probe(url, timeout, entry=None):
            with lock:
                active["n"] += 1
                peak["n"] = max(peak["n"], active["n"])
            time.sleep(0.02)
            with lock:
                active["n"] -= 1
            return (3, 200, 1, "")

        urls = [f"https://jmp2.uk/plu-{i}.m3u8" for i in range(40)]
        entries = [type("E", (), {"url": u, "extinf_attrs": {}})() for u in urls]
        with patch.object(check, "_probe_url_tiered", side_effect=fake_probe):
            report = check.health_check_entries(entries, timeout=1, workers=20, retries=1, retry_sleep_seconds=0)
        self.assertEqual(len(report), 40)
        self.assertLessEqual(peak["n"], check.PER_HOST_CONCURRENCY)

    def test_throttled_detection(self):
        self.assertTrue(check._throttled((1, 200, 5, "variant:HTTP Error 401: Unauthorized")))
        self.assertTrue(check._throttled((2, 200, 5, "segment:HTTP Error 429: Too Many Requests")))
        self.assertFalse(check._throttled((0, 401, 5, "entry:HTTP Error 401: Unauthorized")))
        self.assertFalse(check._throttled((3, 200, 5, "")))


if __name__ == "__main__":
    unittest.main()


class EnglishGroupTests(unittest.TestCase):
    def test_english_source_keeps_non_anglo_country_in_en(self):
        from iptv_stack.classify import _find_country
        from iptv_stack.models import StreamEntry
        e = StreamEntry(name="NDTV 24x7", url="https://x.test/a.m3u8", source_name="eng", source_weight=90,
                        source_tags=["en"], extinf_attrs={"tvg-id": "NDTV24x7.in@SD"})
        self.assertEqual(_find_country(e, []), "en")
        e2 = StreamEntry(name="NDTV 24x7", url="https://x.test/a.m3u8", source_name="movies", source_weight=85,
                         source_tags=["cinema"], extinf_attrs={"tvg-id": "NDTV24x7.in@SD"})
        self.assertEqual(_find_country(e2, []), "other")
        e3 = StreamEntry(name="TRT World", url="https://x.test/b.m3u8", source_name="eng", source_weight=90,
                         source_tags=["en"], extinf_attrs={"tvg-id": "TRTWorld.tr@HD"})
        self.assertEqual(_find_country(e3, []), "tr")
