"""Incremental public Telegram channel scraper via https://t.me/s/<handle>.

Supports all channels in chats/telegram_channels_list.json by default,
incremental ?before=<id> pagination, retries with backoff, rate limiting,
per-channel health/state tracking, channel classification, and deduplication.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import html as html_lib
import json
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
LIST_JSON = BASE_DIR / "chats" / "telegram_channels_list.json"
STATE_JSON = BASE_DIR / "chats" / "telegram_channel_state.json"
OUT_JSON = BASE_DIR / "chats" / "telegram_channels.json"
OUT_MD = BASE_DIR / "chats" / "telegram_channels_latest.md"

FALLBACK_CHANNELS = [
    ("jobs_and_internships_updates", "Krishan Kumar - Jobs & Internships Updates"),
    ("internfreak", "InternFreak"),
    ("fresheroffcampus", "FresherOffCampus Official Channel"),
    ("offcampusjobs4u", "OffCampusJobs4u.com"),
    ("placementlelo", "Placement Lelo"),
]

MSG_SPLIT_RE = re.compile(r'<div class="tgme_widget_message_wrap\b')
POST_ID_RE = re.compile(r'data-post="([^"]+)"')
DT_RE = re.compile(r'<time[^>]*datetime="([^"]+)"')
TEXT_DIV_RE = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>\s*(?:<div class="tgme_widget_message_footer|<div class="tgme_widget_message_keyboard|<div class="tgme_widget_message_media|$)', re.S)
TEXT_DIV_FALLBACK_RE = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
TITLE_RE = re.compile(r'<div class="tgme_channel_info_header_title"[^>]*><span[^>]*>(.*?)</span>', re.S)
SUBS_RE = re.compile(r'<div class="tgme_channel_info_counter"[^>]*>.*?<span class="counter_value">(.*?)</span>', re.S)
HREF_RE = re.compile(r'href="(https?://[^"]+)"')
BARE_URL_RE = re.compile(r'https?://[^\s<>\"\'\)\]]+')
TAG_RE = re.compile(r"<[^>]+>")
BEFORE_LINK_RE = re.compile(r'href="/s/[^"]+\?before=(\d+)"')

_RATE_LOCK = threading.Lock()
_LAST_REQ_AT = 0.0

HIGH_REL_KW = ("intern", "offcampus", "off-campus", "fresher", "sde", "software", "ai", "ml", "data science", "placement", "engineering", "developer", "remote", "hiring")
LOW_REL_KW = ("govt", "sarkari", "upsc", "ssc", "bank", "company secretary", "gamedev", "game dev", "unity", "unreal", "cg work", "crypto news")


def rate_limited_get(url: str, min_interval: float = 0.12, retries: int = 3) -> str:
    """Fetch URL with global rate limiting and exponential backoff on 429/5xx."""
    global _LAST_REQ_AT
    last_err: Exception | None = None
    for attempt in range(retries):
        with _RATE_LOCK:
            now = time.monotonic()
            wait = min_interval - (now - _LAST_REQ_AT)
            if wait > 0:
                time.sleep(wait)
            _LAST_REQ_AT = time.monotonic()

        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (2**attempt))
                continue
            raise
        except Exception as exc:
            last_err = exc
            time.sleep(1.0 * (2**attempt))
    raise RuntimeError(f"Failed after {retries} attempts: {last_err}")


def clean_html_text(raw: str) -> str:
    """Convert Telegram message HTML snippet into clean readable text."""
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
    text = TAG_RE.sub("", text)
    text = html_lib.unescape(text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def parse_subs_num(subs_str: str) -> int:
    """Parse subscriber strings like '191K' or '1.2M' into integer estimate."""
    s = str(subs_str).strip().upper().replace(",", "")
    if s.endswith("K"):
        return int(float(s[:-1]) * 1_000)
    if s.endswith("M"):
        return int(float(s[:-1]) * 1_000_000)
    try:
        return int(float(s))
    except ValueError:
        return 0


def classify_channel(title: str, posts: list[dict[str, Any]], subs_num: int, last_ts: str) -> dict[str, Any]:
    """Classify channel by relevance, quality, activity, and primary language."""
    sample = (title + " " + " ".join(p["text"][:300] for p in posts[:5])).lower()
    latin = sum(1 for c in sample if "a" <= c <= "z")
    cyrillic = sum(1 for c in sample if "\u0400" <= c <= "\u04ff")
    lang = "en" if latin >= cyrillic * 2 else ("ru/mixed" if cyrillic > 10 else "other")

    if any(k in title.lower() for k in LOW_REL_KW):
        relevance = "low"
    elif any(k in sample for k in HIGH_REL_KW) and lang == "en":
        relevance = "high"
    else:
        relevance = "medium"

    if lang == "en" and subs_num >= 5_000 and len(posts) >= 5:
        quality = "high"
    elif subs_num >= 500 and len(posts) >= 3:
        quality = "medium"
    else:
        quality = "low"

    days_old = 999
    if last_ts:
        try:
            dt = datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
            days_old = max(0, (datetime.now(timezone.utc) - dt).days)
        except ValueError:
            pass
    activity = "daily/weekly" if days_old <= 7 else ("monthly" if days_old <= 35 else "stale")

    return {
        "relevance": relevance,
        "quality": quality,
        "activity": activity,
        "language": lang,
        "days_since_last_post": days_old,
    }


def parse_page_messages(page_html: str, handle: str, label: str) -> tuple[str, str, list[dict[str, Any]], int | None]:
    """Extract channel title, subs, messages, and next ?before cursor from t.me/s/ HTML."""
    title_m = TITLE_RE.search(page_html)
    title = html_lib.unescape(TAG_RE.sub("", title_m.group(1))).strip() if title_m else label
    subs_m = SUBS_RE.search(page_html)
    subs = subs_m.group(1).strip() if subs_m else "0"

    before_m = BEFORE_LINK_RE.search(page_html)
    next_before = int(before_m.group(1)) if before_m else None

    chunks = MSG_SPLIT_RE.split(page_html)[1:]
    posts: list[dict[str, Any]] = []
    for chunk in chunks:
        pid_m = POST_ID_RE.search(chunk)
        dt_m = DT_RE.search(chunk)
        if not pid_m or not dt_m:
            continue
        post_id = pid_m.group(1)
        try:
            post_num = int(post_id.split("/")[-1])
        except ValueError:
            post_num = 0
        dt = dt_m.group(1)
        txt_m = TEXT_DIV_RE.search(chunk) or TEXT_DIV_FALLBACK_RE.search(chunk)
        body_html = txt_m.group(1) if txt_m else ""
        text = clean_html_text(body_html)
        if not text:
            continue

        hrefs = {html_lib.unescape(u) for u in HREF_RE.findall(body_html)}
        bares = set(BARE_URL_RE.findall(text))
        urls = sorted(
            u.rstrip(".,;:)")
            for u in (hrefs | bares)
            if not u.startswith("https://t.me/") and not u.startswith("https://telegram.org/")
        )
        norm = re.sub(r"\s+", " ", text).strip().lower()
        content_hash = hashlib.sha256((norm + "|" + "|".join(urls)).encode("utf-8")).hexdigest()[:16]
        posts.append(
            {
                "id": post_id,
                "post_num": post_num,
                "handle": handle,
                "channel_name": title,
                "timestamp": dt,
                "post_url": f"https://t.me/{post_id}",
                "text": text,
                "urls": urls,
                "content_hash": content_hash,
            }
        )
    return title, subs, posts, next_before


def fetch_channel_incremental(
    handle: str,
    label: str,
    prev_state: dict[str, Any],
    max_pages: int,
    min_interval: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch new posts for a channel incrementally using ?before=<num> pagination."""
    last_seen_num = int(prev_state.get("last_post_num") or 0)
    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cursor: int | None = None
    title = label
    subs = prev_state.get("subs", "0")
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        for page_idx in range(max_pages):
            url = f"https://t.me/s/{handle}" + (f"?before={cursor}" if cursor else "")
            page_html = rate_limited_get(url, min_interval=min_interval)
            t_cur, s_cur, msgs, next_before = parse_page_messages(page_html, handle, label)
            if page_idx == 0:
                title, subs = t_cur, s_cur
            if not msgs:
                break

            hit_old = False
            for m in msgs:
                if m["post_num"] and last_seen_num and m["post_num"] <= last_seen_num:
                    hit_old = True
                    continue
                if m["id"] not in seen_ids:
                    seen_ids.add(m["id"])
                    collected.append(m)

            if hit_old or not next_before or next_before == cursor:
                break
            cursor = next_before

        max_num = max([m["post_num"] for m in collected] + [last_seen_num])
        last_ts = max([m["timestamp"] for m in collected] + [prev_state.get("last_post_ts", "")])
        subs_num = parse_subs_num(subs)
        cls = classify_channel(title, collected, subs_num, last_ts) if collected else prev_state.get("classification", classify_channel(title, [], subs_num, last_ts))

        state = {
            "handle": handle,
            "title": title,
            "subs": subs,
            "subs_num": subs_num,
            "last_post_num": max_num,
            "last_post_ts": last_ts,
            "last_checked": now_iso,
            "status": "ok" if (collected or last_seen_num > 0) else "empty",
            "new_posts_last_run": len(collected),
            "consecutive_failures": 0,
            "error": None,
            "classification": cls,
        }
        return collected, state
    except Exception as exc:
        state = dict(prev_state)
        state.update(
            {
                "handle": handle,
                "title": title,
                "last_checked": now_iso,
                "status": "error",
                "new_posts_last_run": 0,
                "consecutive_failures": int(prev_state.get("consecutive_failures") or 0) + 1,
                "error": str(exc),
            }
        )
        return [], state


def load_channels(handles_filter: list[str] | None) -> list[tuple[str, str]]:
    """Load channel list from LIST_JSON (117 channels) or fallback."""
    if LIST_JSON.exists():
        items = json.loads(LIST_JSON.read_text(encoding="utf-8"))
        channels = [(x["handle"], x.get("title", x["handle"])) for x in items]
    else:
        channels = list(FALLBACK_CHANNELS)

    if handles_filter:
        wanted = {h.lstrip("@").lower() for h in handles_filter}
        known = {h.lower(): l for h, l in channels}
        return [(h, known.get(h, h)) for h in wanted]
    return channels


def save_outputs(
    new_posts: list[dict[str, Any]],
    states: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Merge new posts into OUT_JSON, save STATE_JSON, and write OUT_MD digest."""
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, dict[str, Any]] = {}
    if OUT_JSON.exists():
        try:
            prev = json.loads(OUT_JSON.read_text(encoding="utf-8"))
            for p in prev.get("posts", []):
                existing[p["id"]] = p
        except Exception:
            pass

    added = 0
    for p in new_posts:
        if p["id"] not in existing:
            added += 1
        existing[p["id"]] = p

    all_posts = sorted(existing.values(), key=lambda x: x.get("timestamp", ""), reverse=True)
    unique_hashes = {p.get("content_hash") or p["id"] for p in all_posts}
    dup_count = len(all_posts) - len(unique_hashes)
    dup_rate = round((dup_count / len(all_posts)) * 100, 2) if all_posts else 0.0

    OUT_JSON.write_text(
        json.dumps(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "total_posts": len(all_posts),
                "unique_content_posts": len(unique_hashes),
                "duplicate_rate_pct": dup_rate,
                "posts": all_posts,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    STATE_JSON.write_text(
        json.dumps(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "channel_count": len(states),
                "channels": states,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    md_lines = [
        f"# Telegram Channels Digest ({datetime.now().strftime('%Y-%m-%d %H:%M')})",
        "",
        f"- **Channels tracked:** {len(states)} | **Total posts:** {len(all_posts)} | **Unique content:** {len(unique_hashes)} | **Duplicate rate:** {dup_rate}%",
        "",
    ]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for p in all_posts:
        grouped.setdefault(p["handle"], []).append(p)
    for handle, ch_posts in sorted(grouped.items(), key=lambda kv: kv[1][0].get("timestamp", ""), reverse=True)[:40]:
        label = ch_posts[0].get("channel_name", handle)
        top = ch_posts[:10]
        md_lines.append(f"## {label} (`@{handle}`) — latest {len(top)} posts")
        md_lines.append("")
        for p in top:
            dt = p["timestamp"][:16].replace("T", " ")
            snippet = " ".join(p["text"].split())[:360]
            md_lines.append(f"- **[{dt}]** {snippet} ([post]({p['post_url']}))")
            for u in p["urls"][:5]:
                md_lines.append(f"  - {u}")
        md_lines.append("")

    OUT_MD.write_text("\n".join(md_lines), encoding="utf-8")
    return {
        "total_posts": len(all_posts),
        "new_posts": added,
        "unique_content_posts": len(unique_hashes),
        "duplicate_rate_pct": dup_rate,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Incremental public Telegram channel scraper.")
    parser.add_argument("--handles", nargs="*", help="Optional subset of channel handles.")
    parser.add_argument("--max-pages", type=int, default=2, help="Max t.me/s pages per channel (default: 2).")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent workers (default: 8).")
    parser.add_argument("--min-interval", type=float, default=0.10, help="Min seconds between HTTP requests.")
    parser.add_argument("--reset-state", action="store_true", help="Ignore prior channel cursors and re-fetch.")
    args = parser.parse_args()

    channels = load_channels(args.handles)
    prev_states: dict[str, dict[str, Any]] = {}
    if not args.reset_state and STATE_JSON.exists():
        try:
            prev_states = json.loads(STATE_JSON.read_text(encoding="utf-8")).get("channels", {})
        except Exception:
            prev_states = {}

    t0 = time.monotonic()
    new_posts: list[dict[str, Any]] = []
    states: dict[str, dict[str, Any]] = dict(prev_states)

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {
            ex.submit(fetch_channel_incremental, h, l, prev_states.get(h, {}), args.max_pages, args.min_interval): h
            for h, l in channels
        }
        for fut in concurrent.futures.as_completed(futs):
            handle = futs[fut]
            posts, st = fut.result()
            states[handle] = st
            new_posts.extend(posts)

    ok_count = sum(1 for h, _ in channels if states.get(h, {}).get("status") == "ok")
    err_count = sum(1 for h, _ in channels if states.get(h, {}).get("status") == "error")
    empty_count = sum(1 for h, _ in channels if states.get(h, {}).get("status") == "empty")

    summary = save_outputs(new_posts, states)
    elapsed = round(time.monotonic() - t0, 2)
    print(
        f"Scraped {len(channels)} channels in {elapsed}s | ok={ok_count} empty={empty_count} err={err_count} | "
        f"new={summary['new_posts']} total={summary['total_posts']} unique={summary['unique_content_posts']} dup_rate={summary['duplicate_rate_pct']}%"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
