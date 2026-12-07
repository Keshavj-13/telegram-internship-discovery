"""Unit tests for Telegram channel scraping, classification, and lead extraction."""

import sys
import unittest
from pathlib import Path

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

    def test_eligibility_and_deadline_extraction(self) -> None:
        elig_2028, years_1 = leads.classify_eligibility("Batch Eligible: 2027, 2028 graduates")
        self.assertEqual(elig_2028, "explicitly_eligible")
        self.assertEqual(years_1, ["2027", "2028"])

        elig_2027, _ = leads.classify_eligibility("Batch Eligible: 2027 graduates")
        self.assertEqual(elig_2027, "ineligible")

        elig_unk, _ = leads.classify_eligibility("Software Engineering Intern - Bangalore")
        self.assertEqual(elig_unk, "unknown")

        self.assertEqual(leads.extract_deadline("Deadline: 20 Dec 2026\nLocation: India"), "20 Dec 2026")

    def test_source_quality_score(self) -> None:
        score = leads.score_source_quality(
            {
                "subs_num": 100_000,
                "classification": {"relevance": "high", "quality": "high", "activity": "daily/weekly"},
            }
        )
        self.assertEqual(score, 100)


if __name__ == "__main__":
    unittest.main()
