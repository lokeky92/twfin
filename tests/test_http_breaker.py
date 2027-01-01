"""fetch_json 的斷路器：同一主機連續被對方斷線就停手，不在被擋時繼續敲門。不連外網。"""
import gzip
import http.client
import json
import os
import sys
import unittest
import urllib.error
import zlib
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import common  # noqa: E402

URL = "https://blocked.example/api"


class _Resp:
    def __init__(self, payload=None, headers=None, raw_bytes=None):
        self._b = raw_bytes if raw_bytes is not None else json.dumps(payload).encode()
        self.headers = headers or {}

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestBreaker(unittest.TestCase):
    def setUp(self):
        common.reset_host_blocks()
        self.sleep = mock.patch.object(common.time, "sleep", lambda s: None)
        self.rate = mock.patch.object(common, "_respect_rate_limit", lambda h: None)
        self.sleep.start()
        self.rate.start()

    def tearDown(self):
        self.sleep.stop()
        self.rate.stop()
        common.reset_host_blocks()

    def test_stops_calling_host_after_streak(self):
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise http.client.RemoteDisconnected("closed")

        with mock.patch.object(common.urllib.request, "urlopen", boom):
            for _ in range(10):
                with self.assertRaises(ConnectionError):
                    common.fetch_json(URL, retries=3)
        self.assertEqual(len(calls), common.BLOCK_STREAK_LIMIT)          # 第 4 次失敗後不再發請求
        with self.assertRaises(common.HostBlockedError):
            common.fetch_json(URL)

    def test_success_resets_streak(self):
        seq = [http.client.RemoteDisconnected("x")] * 3 + [_Resp({"ok": 1})]

        def fake(*a, **k):
            v = seq.pop(0)
            if isinstance(v, Exception):
                raise v
            return v

        with mock.patch.object(common.urllib.request, "urlopen", fake):
            self.assertEqual(common.fetch_json(URL, retries=4), {"ok": 1})
        self.assertEqual(common._block_streak[common.urlparse(URL).netloc], 0)

    def test_other_hosts_unaffected(self):
        with mock.patch.object(common.urllib.request, "urlopen",
                               side_effect=http.client.RemoteDisconnected("x")):
            for _ in range(3):
                with self.assertRaises(ConnectionError):
                    common.fetch_json(URL, retries=2)
        with mock.patch.object(common.urllib.request, "urlopen", return_value=_Resp([1])):
            self.assertEqual(common.fetch_json("https://other.example/x"), [1])

    def test_timeouts_and_5xx_do_not_trip_breaker(self):
        errs = [TimeoutError("t"), urllib.error.HTTPError(URL, 503, "x", {}, None)]
        for e in errs * 4:
            with mock.patch.object(common.urllib.request, "urlopen", side_effect=e):
                with self.assertRaises(Exception):
                    common.fetch_json(URL, retries=1)
        self.assertLess(common._block_streak.get("blocked.example", 0), common.BLOCK_STREAK_LIMIT)

    def test_403_and_redirect_count_as_blocked(self):
        for code in (403, 307, 403, 307):
            with mock.patch.object(common.urllib.request, "urlopen",
                                   side_effect=urllib.error.HTTPError(URL, code, "x", {}, None)):
                with self.assertRaises(urllib.error.HTTPError):
                    common.fetch_json(URL)
        with self.assertRaises(common.HostBlockedError):
            common.fetch_json(URL)

    def test_retries_incomplete_read_and_recovers(self):
        seq = [
            http.client.IncompleteRead(b"partial", 4198898),
            http.client.IncompleteRead(b"partial2", 2000000),
            _Resp({"recovered": True}),
        ]
        calls = []

        def fake(req, *a, **k):
            calls.append(req)
            v = seq.pop(0)
            if isinstance(v, Exception):
                raise v
            return v

        with mock.patch.object(common.urllib.request, "urlopen", fake):
            result = common.fetch_json(URL, retries=3)
        self.assertEqual(result, {"recovered": True})
        self.assertEqual(len(calls), 3)
        self.assertEqual(common._block_streak.get(common.urlparse(URL).netloc, 0), 0)

    def test_gzip_and_deflate_decompression(self):
        seen_headers = []
        gz_payload = gzip.compress(json.dumps({"enc": "gzip"}).encode("utf-8"))
        df_payload = zlib.compress(json.dumps({"enc": "deflate"}).encode("utf-8"))
        responses = [
            _Resp(headers={"Content-Encoding": "gzip"}, raw_bytes=gz_payload),
            _Resp(raw_bytes=gz_payload),
            _Resp(headers={"Content-Encoding": "deflate"}, raw_bytes=df_payload),
        ]

        def fake(req, *a, **k):
            seen_headers.append(req.get_header("Accept-encoding", ""))
            return responses.pop(0)

        with mock.patch.object(common.urllib.request, "urlopen", fake):
            self.assertEqual(common.fetch_json(URL), {"enc": "gzip"})
            self.assertEqual(common.fetch_json(URL), {"enc": "gzip"})
            self.assertEqual(common.fetch_json(URL), {"enc": "deflate"})
        self.assertTrue(all("gzip" in h.lower() for h in seen_headers))

    def test_retries_truncated_gzip_stream(self):
        full_gz = gzip.compress(json.dumps({"ok": "gz"}).encode("utf-8"))
        truncated_gz = full_gz[: max(1, len(full_gz) // 2)]
        responses = [
            _Resp(headers={"Content-Encoding": "gzip"}, raw_bytes=truncated_gz),
            _Resp(headers={"Content-Encoding": "gzip"}, raw_bytes=full_gz),
        ]
        with mock.patch.object(common.urllib.request, "urlopen", side_effect=responses):
            result = common.fetch_json(URL, retries=2)
        self.assertEqual(result, {"ok": "gz"})


if __name__ == "__main__":
    unittest.main()
