# Public Telegram Job & Internship Discovery Pipeline

Incremental discovery, classification, eligibility filtering, and official-listing verification across **117 active public Telegram tech/job channels** (`https://t.me/s/<handle>`).

## Architecture
- `scrapers/telegram_channels.py` — Incremental scraper with `?before=<id>` pagination, thread-safe rate limiting, exponential-backoff retries, per-channel health/cursor state, channel classification (`relevance`, `quality`, `activity`, `language`), and content-hash deduplication.
- `scrapers/extract_and_verify_leads.py` — Extracts structured internship leads, ranks source quality (`0-100`), separates `explicitly_eligible` / `ineligible` / `unknown` graduation-year targets, flags shortlinks/spam/duplicates, and checks official employer URLs for live HTTP status and closed signals.
- `chats/telegram_channels_list.json` & `chats/telegram_channels_directory.md` — Sanitized directory of verified public channel handles and metadata.
- `scrapers/whatsapp_channels.py` & `scrapers/whatsapp_baileys/` — Experimental WhatsApp Web/Baileys `@newsletter` tools (kept disabled/unused by default; public Telegram is the zero-login, zero-account-risk primary pipeline).
- `tests/test_telegram_pipeline.py` — Unit tests for HTML parsing, pagination cursors, channel classification, eligibility filtering, deadline extraction, and source-quality scoring.

## Quickstart
```bash
# Run unit tests (Python stdlib only)
python -m unittest discover -s tests -v

# Scrape all 117 public Telegram channels incrementally
python scrapers/telegram_channels.py --max-pages 1

# Extract, rank, and verify official employer URLs
python scrapers/extract_and_verify_leads.py
```

## Privacy & Safety
All personal candidate data (`.env`, resumes, PDFs, `application_tracker.json`, approval logs, private reports, raw scraped posts, and auth state) is excluded from version control via a default-deny `.gitignore` and stays strictly local.
