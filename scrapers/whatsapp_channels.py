"""Scrape public WhatsApp Channels via Playwright (Brave/Chrome, headless or visible).

Only clicks the Channels tab and reads `#main` for the configured channels.
Never reads `#pane-side` chat previews.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Page, sync_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_PROFILE_DIR = BASE_DIR / ".whatsapp-channels-profile"
PRIMARY_BRAVE_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "BraveSoftware" / "Brave-Browser" / "User Data"
BRAVE_EXE = Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe")

OUT_JSON = BASE_DIR / "chats" / "whatsapp_channels.json"
OUT_MD = BASE_DIR / "chats" / "whatsapp_channels_latest.md"

CHANNELS = [
    ("0029Va6I79K60eBfQ92DwH0W", "Krishan Kumar - Jobs & Internships Updates", "Krishan Kumar"),
    ("0029VamO3lQKbYMQCXe5Zt14", "Job Opportunities - Internships, Freshers & Experienced", "Job Opportunities"),
    ("0029Va6rl972UPBNla83Jg3M", "Jobs & Walk Ins", "Jobs & Walk Ins"),
    ("0029VbDBB5yDTkK3UVaf4642", "Jobs, Internships & Competitions.", "Jobs, Internships & Competitions"),
]

URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")


def is_logged_in(page: Page) -> bool:
    """Return True when WhatsApp Web main workspace is loaded (past QR screen)."""
    return page.locator('#pane-side, [aria-label="Channels"], [data-icon="newsletter-outline"]').count() > 0


def wait_for_login(page: Page, timeout_ms: int = 180_000) -> bool:
    """Wait until WhatsApp Web finishes syncing past the QR screen."""
    for _ in range(timeout_ms // 1000):
        if is_logged_in(page):
            return True
        page.wait_for_timeout(1000)
    return False


def open_channels_tab(page: Page) -> None:
    """Switch left sidebar to Channels so we never touch personal Chats."""
    for sel in ('[aria-label="Channels"]', '[title="Channels"]', '[data-icon="newsletter-outline"]'):
        loc = page.locator(sel)
        if loc.count() > 0:
            loc.first.click()
            page.wait_for_timeout(2000)
            return
    raise RuntimeError("Could not find Channels tab in WhatsApp Web.")


def extract_channel_posts(page: Page, channel_id: str, channel_name: str, search_name: str, scrolls: int) -> list[dict[str, Any]]:
    """Select channel from Channels tab and extract messages strictly from `#main`."""
    open_channels_tab(page)
    target = page.locator("#pane-side").get_by_text(search_name, exact=False)
    if target.count() == 0:
        print(f"[{channel_name}] not found in followed Channels list—follow it first.")
        return []
    target.first.click()
    page.wait_for_timeout(3500)

    if page.locator("#main").count() == 0:
        print(f"[{channel_name}] #main panel did not open.")
        return []

    main_box = page.locator("#main").bounding_box()
    if main_box:
        page.mouse.move(main_box["x"] + main_box["width"] / 2, main_box["y"] + main_box["height"] / 2)
        for _ in range(scrolls):
            page.mouse.wheel(0, -1500)
            page.wait_for_timeout(1200)

    raw_posts: list[dict[str, Any]] = page.evaluate(
        """() => {
            const main = document.querySelector('#main');
            if (!main) return [];
            const seen = new Set();
            const results = [];
            const candidates = main.querySelectorAll('[data-testid="msg-container"], div.copyable-text, div[role="row"]');
            for (const el of candidates) {
                const text = (el.innerText || '').trim();
                if (!text || text.length < 15 || seen.has(text)) continue;
                seen.add(text);
                const links = Array.from(el.querySelectorAll('a[href]'))
                    .map(a => a.href)
                    .filter(h => h && !h.startsWith('https://web.whatsapp.com'));
                results.push({ text, links });
            }
            return results;
        }"""
    )

    posts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    now_iso = datetime.now(timezone.utc).isoformat()
    for item in raw_posts:
        text = item["text"]
        post_id = hashlib.sha256(f"{channel_id}:{text}".encode("utf-8")).hexdigest()[:16]
        if post_id in seen_ids:
            continue
        seen_ids.add(post_id)
        found_urls = sorted(set(item["links"]) | set(URL_RE.findall(text)))
        posts.append(
            {
                "id": post_id,
                "channel_id": channel_id,
                "channel_name": channel_name,
                "text": text,
                "urls": found_urls,
                "scraped_at": now_iso,
            }
        )
    return posts


def save_outputs(posts: list[dict[str, Any]]) -> tuple[int, int]:
    """Merge new posts into OUT_JSON and write a readable OUT_MD summary."""
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, dict[str, Any]] = {}
    if OUT_JSON.exists():
        try:
            data = json.loads(OUT_JSON.read_text(encoding="utf-8"))
            for p in data.get("posts", []):
                existing[p["id"]] = p
        except Exception:
            pass

    new_count = 0
    for p in posts:
        if p["id"] not in existing:
            new_count += 1
            existing[p["id"]] = p

    all_posts = list(existing.values())
    OUT_JSON.write_text(
        json.dumps({"updated_at": datetime.now(timezone.utc).isoformat(), "posts": all_posts}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    md_lines = [f"# WhatsApp Channels Digest ({datetime.now().strftime('%Y-%m-%d %H:%M')})", ""]
    for cid, cname, _ in CHANNELS:
        ch_posts = [p for p in posts if p["channel_id"] == cid]
        md_lines.append(f"## {cname} (`{cid}`) — {len(ch_posts)} posts")
        md_lines.append("")
        for p in ch_posts:
            snippet = " ".join(p["text"].split())[:400]
            md_lines.append(f"- {snippet}")
            for u in p["urls"]:
                md_lines.append(f"  - {u}")
        md_lines.append("")

    OUT_MD.write_text("\n".join(md_lines), encoding="utf-8")
    return len(posts), new_count


def open_context(p: Any, args: argparse.Namespace) -> tuple[BrowserContext, bool]:
    """Open either a CDP-attached context or a persistent Brave/Chrome context."""
    if args.cdp:
        browser = p.chromium.connect_over_cdp(args.cdp)
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        return ctx, True

    profile_dir = PRIMARY_BRAVE_DIR if args.primary_brave else Path(args.profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": args.headless and not args.login,
        "viewport": {"width": 1280, "height": 900},
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    if args.browser == "brave":
        if not BRAVE_EXE.exists():
            raise FileNotFoundError(f"Brave not found at {BRAVE_EXE}")
        launch_kwargs["executable_path"] = str(BRAVE_EXE)
    else:
        launch_kwargs["channel"] = "chrome"

    return p.chromium.launch_persistent_context(**launch_kwargs), False


def main() -> int:
    parser = argparse.ArgumentParser(description="Scrape configured WhatsApp Channels.")
    parser.add_argument("--browser", choices=["brave", "chrome"], default="brave", help="Browser binary (default: brave).")
    parser.add_argument("--primary-brave", action="store_true", help="Use primary Brave profile (close Brave first).")
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR), help="Persistent profile dir.")
    parser.add_argument("--cdp", default="", help="Attach to running browser CDP URL, e.g. http://127.0.0.1:9222.")
    parser.add_argument("--login", action="store_true", help="Wait up to 180s for QR scan, then scrape immediately.")
    parser.add_argument("--headless", action="store_true", help="Run headless (only after login).")
    parser.add_argument("--scrolls", type=int, default=4, help="Scroll-up steps per channel.")
    args = parser.parse_args()

    with sync_playwright() as p:
        context, is_cdp = open_context(p, args)
        page = context.new_page() if is_cdp else (context.pages[0] if context.pages else context.new_page())

        page.goto("https://web.whatsapp.com/", wait_until="domcontentloaded", timeout=45_000)
        wait_ms = 180_000 if args.login else 30_000
        if args.login:
            print("Scan QR code in browser window if shown. Will scrape immediately after login...")
        if not wait_for_login(page, timeout_ms=wait_ms):
            print("Not logged in. Run with --login first.")
            if is_cdp:
                page.close()
            else:
                context.close()
            return 1

        page.wait_for_timeout(5000)
        all_posts: list[dict[str, Any]] = []
        for cid, cname, search_name in CHANNELS:
            posts = extract_channel_posts(page, cid, cname, search_name, scrolls=args.scrolls)
            print(f"[{cname}] extracted {len(posts)} posts")
            all_posts.extend(posts)

        total, new_count = save_outputs(all_posts)
        print(f"Saved {total} posts ({new_count} new) -> {OUT_JSON} and {OUT_MD}")
        if is_cdp:
            page.close()
        else:
            context.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
