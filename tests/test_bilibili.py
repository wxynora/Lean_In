from __future__ import annotations

import json
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from together_watch import (
    BilibiliSource,
    MediaDescriptor,
    SamplePlan,
    SourceCandidateFailure,
    SourceSamplingFailure,
    bilibili_coverage_end,
)


class BilibiliSourceTest(unittest.TestCase):
    def setUp(self) -> None:
        requests = self.requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                cookie = self.headers.get("Cookie")
                requests.append((url.path, query, cookie))
                if url.path == "/":
                    self.send_response(200)
                    self.send_header("Set-Cookie", "buvid3=guest; Path=/")
                    self.end_headers()
                    return
                if cookie != "buvid3=guest" or query["bvid"] == ["blocked"]:
                    self.send_response(412)
                    self.end_headers()
                    return
                if url.path == "/x/web-interface/wbi/view":
                    data = {"pages": [{"page": 1, "cid": 123}, {"page": 2, "cid": 456}]}
                elif url.path == "/x/player/playurl":
                    data = {"dash": {
                        "video": [
                            {"height": 480, "codecs": "hev1", "baseUrl": "https://cdn.test/hevc"},
                            {"height": 480, "codecs": "avc1", "baseUrl": "https://cdn.test/avc",
                             "backupUrl": ["https://cdn.test/backup"]},
                        ],
                        "audio": [{"baseUrl": "https://cdn.test/audio"}],
                    }}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"code": 0, "data": data}).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_port}"
        self.enterContext(patch.multiple(
            "together_watch.bilibili", HOME_URL=f"{base_url}/", API_BASE_URL=base_url,
        ))
        self.source = BilibiliSource()

    def test_guest_session_is_reused_and_actual_412_is_reported(self):
        self.assertEqual(self.source.metadata("public")["pages"][1]["cid"], 456)
        self.assertEqual(self.source.resolve_streams("public", 2).audio_urls, ("https://cdn.test/audio",))
        with self.assertRaisesRegex(SourceSamplingFailure, "HTTP 412"):
            self.source.metadata("blocked")
        self.assertEqual([path for path, _, _ in self.requests], [
            "/", "/x/web-interface/wbi/view", "/x/web-interface/wbi/view",
            "/x/player/playurl", "/x/web-interface/wbi/view",
        ])
        self.assertEqual(self.requests[3][1]["cid"], ["456"])
        self.assertEqual(self.requests[3][1]["qn"], ["32"])

    def test_rolling_frames_align_to_subtitles_and_stay_before_eof(self):
        media = MediaDescriptor(
            "bili:demo", "bilibili_embed", "Demo", 110_000, content_end_ms=100_000,
        )
        plan = SamplePlan(
            "plan", "watch", media.media_id, 0, "rolling", "gateway",
            0, 100_000, 4, True, target_timestamps_ms=(0, 20_000, 40_000, 100_000),
        )
        attempts = []

        def extract(url, at_ms):
            attempts.append((url, at_ms))
            if url.endswith("/avc"):
                raise SourceCandidateFailure("primary unavailable")
            return b"frame"

        frames = self.source.sample_frames(
            "public", media, plan, extract_frame=extract,
            subtitle_cues_ms=((22_000, 24_000), (43_000, 47_000)),
        )
        self.assertEqual([at_ms for at_ms, _ in frames], [0, 23_000, 45_000, 99_000])
        self.assertEqual([url for url, _ in attempts], [
            "https://cdn.test/avc",
            *["https://cdn.test/backup"] * 4,
        ])
        self.assertEqual(bilibili_coverage_end(media, plan, covered_until_ms=99_000), 100_000)
        self.assertEqual(bilibili_coverage_end(media, plan, covered_until_ms=98_999), 98_999)


if __name__ == "__main__":
    unittest.main()
