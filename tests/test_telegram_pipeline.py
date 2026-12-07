"""Unit and regression tests for Telegram scraping, SSRF safety, eligibility, and persistence."""

import email.message
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scrapers"))

import extract_and_verify_leads as leads  # noqa: E402
import telegram_channels as tg  # noqa: E402


SAMPLE_HTML = """
<div class="tgme_channel_info_header_title"><span>Sample Tech Internships</span></div>
<div class="tgme_channel_info_counter"><span class="counter_value">25.4K</span></div>
<a href="/s/samplechan?before=100">Previous</a>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message" data-post="samplechan/101">
    <div class="tgme_widget_message_text js-message_text" dir="auto">
      Company name: Acme AI<br>
      Role: ML Research Intern<br>
      Batch Eligible: 2028 graduates<br>
      Deadline: 20 Dec 2026<br>
      Apply: <a href="https://jobs.lever.co/acme/12345">https://jobs.lever.co/acme/12345</a>
    </div>
    <time datetime="2026-12-07T10:00:00+00:00"></time>
  </div>
</div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message" data-post="samplechan/102">
    <div class="tgme_widget_message_text js-message_text" dir="auto">
      Company name: Beta Corp<br>
      Role: SDE Intern<br>
      Batch Eligible: 2027 graduates only<br>
      Apply: https://boards.greenhouse.io/betacorp/jobs/999
    </div>
    <time datetime="2026-12-07T11:00:00+00:00"></time>
  </div>
</div>
"""


class TestTelegramPipeline(unittest.TestCase):
    def test_parse_page_messages_and_cursor(self) -> None:
        title, subs, posts, before = tg.parse_page_messages(SAMPLE_HTML, "samplechan", "Fallback")
        self.assertEqual(title, "Sample Tech Internships")
        self.assertEqual(subs, "25.4K")
        self.assertEqual(before, 100)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["post_num"], 101)
        self.assertIn("https://jobs.lever.co/acme/12345", posts[0]["urls"])
        self.assertIn("https://boards.greenhouse.io/betacorp/jobs/999", posts[1]["urls"])

    def test_parse_subs_num(self) -> None:
        self.assertEqual(tg.parse_subs_num("191K"), 191_000)
        self.assertEqual(tg.parse_subs_num("1.5M"), 1_500_000)
        self.assertEqual(tg.parse_subs_num("527"), 527)

    def test_classify_channel(self) -> None:
        cls = tg.classify_channel(
            "Tech Internships India",
            [{"text": "SDE Intern 2028 hiring software engineer remote"}],
            subs_num=20_000,
            last_ts="2026-12-07T10:00:00+00:00",
        )
        self.assertEqual(cls["relevance"], "high")
        self.assertEqual(cls["language"], "en")
        self.assertEqual(cls["activity"], "daily/weekly")

    def test_conservative_eligibility_and_false_positives(self) -> None:
        elig_2028, years_1 = leads.classify_eligibility("Batch Eligible: 2027, 2028 graduates")
        self.assertEqual(elig_2028, "explicitly_eligible")
        self.assertEqual(years_1, ["2027", "2028"])

        for valid_2028 in (
            "Batch: 2027, 2028 & 2029 graduates",
            "2028 batch SDE Intern",
            "Class of 2028 B.Tech Computer Engineering",
            "Graduating in 2028 | Summer Intern",
            "2027/2028 passout engineering intern",
            "Eligible batch: 2028 graduates",
            "Batch eligibility: 2028 graduates",
        ):
            elig_v, yrs_v = leads.classify_eligibility(valid_2028)
            self.assertEqual(elig_v, "explicitly_eligible", f"Expected eligible for: {valid_2028}")
            self.assertIn("2028", yrs_v)

        elig_2027, _ = leads.classify_eligibility("Batch Eligible: 2027 graduates")
        self.assertEqual(elig_2027, "ineligible")

        # False-positive regression: degree/student wording + project launches, roadmaps, role descriptions must stay unknown
        for phrase in (
            "Pursuing B.Tech/B.E. in Computer Science",
            "Open to current students",
            "All college students can apply",
            "Software Engineering Intern - Bangalore",
            "Application Deadline: 15 Jan 2028",
            "Copyright 2028 Acme Corp - Software Intern",
            "B.Tech intern working on our 2028 product roadmap",
            "BE/BTech student - building next-gen 2028 AI platform",
            "Computer Engineering degree intern | Project launch 2028",
            "Role: Backend Intern (B.Tech) supporting 2028 infrastructure vision",
            "Eligibility: 2028 | SDE Intern",
            "Eligible: 2028 | SDE Intern",
            "Age eligibility: 2028 | SDE Intern",
        ):
            elig, _ = leads.classify_eligibility(phrase)
            self.assertEqual(elig, "unknown", f"Expected unknown for: {phrase}")

        # Same-line deadline/graduation contamination regression
        mixed = "Batch Eligible: 2027 graduates | Deadline: 15 Jan 2028"
        elig_mixed, years_mixed = leads.classify_eligibility(mixed)
        self.assertEqual(elig_mixed, "ineligible")
        self.assertEqual(years_mixed, ["2027"])

        mixed_comma = "Batch Eligible: 2027 graduates, Deadline: 15 Jan 2028"
        elig_comma, years_comma = leads.classify_eligibility(mixed_comma)
        self.assertEqual(elig_comma, "ineligible")
        self.assertEqual(years_comma, ["2027"])

        self.assertEqual(leads.extract_deadline("Deadline: 20 Dec 2026\nLocation: India"), "20 Dec 2026")

    def test_source_quality_score(self) -> None:
        score = leads.score_source_quality(
            {
                "subs_num": 100_000,
                "classification": {"relevance": "high", "quality": "high", "activity": "daily/weekly"},
            }
        )
        self.assertEqual(score, 100)

    def test_ssrf_blocks_private_ips_and_schemes(self) -> None:
        blocked = [
            "http://127.0.0.1:8080/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/cgnat",
            "http://10.0.0.1/internal",
            "http://192.168.1.1/",
            "file:///etc/passwd",
            "ftp://example.com/file",
        ]
        for u in blocked:
            with self.assertRaises(ValueError, msg=f"Should block {u}"):
                leads.validate_public_http_url(u)
            res = leads.resolve_url(u)
            self.assertEqual(res["http_status"], 0)
            self.assertIn("Blocked", res["error"])

        # Redirect to loopback must be blocked by SafeRedirectHandler
        handler = leads.SafeRedirectHandler()
        self.assertEqual(handler.max_redirections, 5)
        req = urllib.request.Request("https://example.com/start")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/secret")

    def test_dns_rebinding_pinned_connection(self) -> None:
        # Simulate DNS returning public IP on first lookup and loopback on second (rebinding)
        public_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]
        rebound_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        conn = leads.PinnedHTTPConnection("rebind.example", 80, timeout=5)
        with (
            mock.patch.object(leads.socket, "getaddrinfo", side_effect=[public_addr, rebound_addr]) as mock_dns,
            mock.patch.object(leads.socket, "create_connection", return_value=mock.MagicMock()) as mock_conn,
        ):
            conn.connect()
            # PinnedHTTPConnection resolves once and connects directly to the pinned public IP (not hostname)
            self.assertEqual(mock_dns.call_count, 1)
            mock_conn.assert_called_once_with(("93.184.216.34", 80), 5, None)

        # If DNS resolves to private/loopback IP, connection is blocked before create_connection
        conn_bad = leads.PinnedHTTPConnection("evil.example", 80, timeout=5)
        with (
            mock.patch.object(leads.socket, "getaddrinfo", return_value=rebound_addr),
            mock.patch.object(leads.socket, "create_connection") as mock_conn_bad,
        ):
            with self.assertRaises(ValueError):
                conn_bad.connect()
            mock_conn_bad.assert_not_called()

        # Full resolve_url DNS rebinding between initial validation and connect()
        with (
            mock.patch.object(leads.socket, "getaddrinfo", side_effect=[public_addr, rebound_addr]),
            mock.patch.object(leads.socket, "create_connection") as mock_conn_rebind,
        ):
            res = leads.resolve_url("https://rebind.example/job")
            self.assertEqual(res["http_status"], 0)
            self.assertIn("Blocked", res["error"])
            mock_conn_rebind.assert_not_called()

    def test_env_proxy_disabled(self) -> None:
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9999", "HTTPS_PROXY": "http://127.0.0.1:9999"}):
            opener = leads.build_safe_opener()
            seen_req: list[urllib.request.Request] = []

            def capture_open(req: urllib.request.Request) -> urllib.response.addinfourl:
                seen_req.append(req)
                resp = urllib.response.addinfourl(io.BytesIO(b"<html><title>OK</title></html>"), email.message.Message(), req.full_url, 200)
                resp.msg = "OK"
                return resp

            with mock.patch.object(leads.PinnedHTTPSHandler, "https_open", side_effect=capture_open):
                opener.open(urllib.request.Request("https://93.184.216.34/test"), timeout=5)
            self.assertEqual(len(seen_req), 1)
            self.assertEqual(seen_req[0].host, "93.184.216.34")
            self.assertNotIn("http_proxy", seen_req[0].headers)

    def test_actual_redirect_chain_limit_and_hop_ssrf(self) -> None:
        opener = leads.build_safe_opener()
        hop_count = 0

        def make_302(url: str, location: str) -> urllib.response.addinfourl:
            headers = email.message.Message()
            headers["Location"] = location
            resp = urllib.response.addinfourl(io.BytesIO(b""), headers, url, 302)
            resp.msg = "Found"
            return resp

        def fake_https_open(req: urllib.request.Request) -> urllib.response.addinfourl:
            nonlocal hop_count
            hop_count += 1
            return make_302(req.full_url, f"https://93.184.216.34/hop{hop_count}")

        with mock.patch.object(leads.PinnedHTTPSHandler, "https_open", side_effect=fake_https_open):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(urllib.request.Request("https://93.184.216.34/hop0"), timeout=5)
            self.assertEqual(ctx.exception.code, 302)
            # Initial request + 5 redirects = 6 total attempts before max_redirections=5 aborts
            self.assertEqual(hop_count, 6)

        # Redirect hop pointing to link-local metadata IP must be blocked before opening
        with mock.patch.object(
            leads.PinnedHTTPSHandler,
            "https_open",
            side_effect=lambda req: make_302(req.full_url, "http://169.254.169.254/latest/meta-data/"),
        ):
            with self.assertRaises(ValueError):
                opener.open(urllib.request.Request("https://93.184.216.34/start"), timeout=5)

    def test_incremental_failure_preserves_cursor(self) -> None:
        prev = {"last_post_num": 500, "last_post_ts": "2026-12-06T00:00:00+00:00", "consecutive_failures": 1}
        with mock.patch.object(tg, "rate_limited_get", side_effect=RuntimeError("HTTP 503")):
            posts, st = tg.fetch_channel_incremental("samplechan", "Sample", prev, max_pages=1, min_interval=0.0)
        self.assertEqual(posts, [])
        self.assertEqual(st["status"], "error")
        self.assertEqual(st["last_post_num"], 500)
        self.assertEqual(st["consecutive_failures"], 2)
        self.assertIn("503", st["error"])

    def test_save_outputs_persistence_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_json = tmp_path / "channels.json"
            out_md = tmp_path / "channels.md"
            state_json = tmp_path / "state.json"

            p1 = {
                "id": "a/1",
                "post_num": 1,
                "handle": "a",
                "channel_name": "Chan A",
                "timestamp": "2026-12-07T10:00:00+00:00",
                "post_url": "https://t.me/a/1",
                "text": "Role: SDE Intern 2028",
                "urls": ["https://example.com/1"],
                "content_hash": "hash_same",
            }
            p2_dup = {
                "id": "b/1",
                "post_num": 1,
                "handle": "b",
                "channel_name": "Chan B",
                "timestamp": "2026-12-07T11:00:00+00:00",
                "post_url": "https://t.me/b/1",
                "text": "Role: SDE Intern 2028",
                "urls": ["https://example.com/1"],
                "content_hash": "hash_same",
            }
            with mock.patch.multiple(tg, OUT_JSON=out_json, OUT_MD=out_md, STATE_JSON=state_json):
                s1 = tg.save_outputs([p1], {"a": {"status": "ok"}})
                self.assertEqual(s1["total_posts"], 1)
                self.assertEqual(s1["new_posts"], 1)
                s2 = tg.save_outputs([p1, p2_dup], {"a": {"status": "ok"}, "b": {"status": "ok"}})
                self.assertEqual(s2["total_posts"], 2)
                self.assertEqual(s2["new_posts"], 1)
                self.assertEqual(s2["unique_content_posts"], 1)
                self.assertEqual(s2["duplicate_rate_pct"], 50.0)
                saved = json.loads(out_json.read_text(encoding="utf-8"))
                self.assertEqual(len(saved["posts"]), 2)


if __name__ == "__main__":
    unittest.main()
