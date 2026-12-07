"""Classify Telegram channels, extract job/internship leads, and verify official listings."""

from __future__ import annotations

import concurrent.futures
import html as html_lib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
STATE_JSON = BASE_DIR / "chats" / "telegram_channel_state.json"
POSTS_JSON = BASE_DIR / "chats" / "telegram_channels.json"
TRACKER_JSON = BASE_DIR / "application_tracker.json"
OUT_LEADS_JSON = BASE_DIR / "chats" / "telegram_extracted_leads.json"
OUT_LEADS_MD = BASE_DIR / "chats" / "telegram_extracted_leads.md"

ROLE_KW = (
    "intern", "internship", "sde", "swe", "software engineer", "ai ", "ml ",
    "machine learning", "research", "data engineer", "data scientist",
    "backend", "systems", "cuda", "gpu", "cybersecurity", "security engineer",
)
EXCLUDE_KW = (
    "govt job", "sarkari", "upsc", "ssc ", "railway", "bank po", "ibps",
    "walk-in drive", "bpo", "telecaller", "sales executive", "hr intern",
    "marketing intern", "content writer", "graphic design", "video editor",
)
TRACK_RE = re.compile(r"\b(intern|internship|sde|swe|software|ai|ml|machine learning|research|data|backend|systems|cuda|gpu|cybersecurity|security)\b", re.I)
BATCH_RE = re.compile(r"\b(202[3-9])\b")
COMPANY_RE = re.compile(r"(?:Company(?:\s+name)?\s*:\s*|🏢\s*)([^\n|]+)", re.I)
ROLE_RE = re.compile(r"(?:Role(?:\s+name)?\s*:\s*|Position\s*:\s*|💻\s*)([^\n|]+)", re.I)
LOC_RE = re.compile(r"(?:Location\s*:\s*|📍\s*)([^\n|]+)", re.I)
STIPEND_RE = re.compile(r"(?:Stipend|Salary|Compensation|Expected CTC)\s*:\s*([^\n]+)", re.I)
DEADLINE_RE = re.compile(r"(?:Deadline|Last\s*Date|Apply\s*(?:by|before)|Closing\s*Date)\s*[:\-]?\s*([^\n|]{4,50})", re.I)

ATS_DOMAINS = (
    "lever.co", "greenhouse.io", "myworkdayjobs.com", "ashbyhq.com", "smartrecruiters.com",
    "icims.com", "taleo.net", "workable.com", "breezy.hr", "recruitee.com", "keka.com",
    "careers.", "jobs.", "linkedin.com/jobs", "unstop.com", "internshala.com",
    "tracelink.com", "stripe.com", "google.com", "amazon.jobs", "microsoft.com",
)
SHORTENER_DOMAINS = ("bit.ly", "tinyurl.com", "t.co", "rb.gy", "cutt.ly", "ow.ly", "goo.gl", "is.gd", "shorturl.at")
BAD_REDIRECT_DOMAINS = ("whatsapp.com", "t.me", "telegram.me", "youtube.com", "instagram.com", "facebook.com")


CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_disallowed_ip(ip_str: str) -> bool:
    """Return True if IP is not globally routable (private, CGNAT, loopback, link-local, etc.)."""
    addr = ipaddress.ip_address(ip_str)
    if addr.version == 4 and addr in CGNAT_NET:
        return True
    return (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def resolve_public_ip(host: str, port: int) -> str:
    """Validate host and return a single pinned public IP address (anti-DNS-rebinding)."""
    clean_host = host.strip("[]")
    try:
        if _is_disallowed_ip(clean_host):
            raise ValueError(f"Blocked private/reserved IP address: {clean_host}")
        return clean_host
    except ValueError as exc:
        if str(exc).startswith("Blocked"):
            raise
        try:
            infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as gai_err:
            raise ValueError(f"DNS resolution failed for {clean_host}: {gai_err}") from gai_err
        if not infos:
            raise ValueError(f"No DNS records for host: {clean_host}")
        for info in infos:
            resolved_ip = info[4][0].split("%")[0]
            if _is_disallowed_ip(resolved_ip):
                raise ValueError(f"Blocked DNS resolution to private/reserved IP {resolved_ip} for {clean_host}")
        return infos[0][4][0].split("%")[0]


def validate_public_http_url(url: str) -> str:
    """Validate URL scheme and ensure resolved host IPs are public (SSRF protection)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Blocked disallowed URL scheme or host: {url}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    resolve_public_ip(parsed.hostname, port)
    return url


class PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that pins the validated public IP at connect time."""

    def connect(self) -> None:
        pinned_ip = resolve_public_ip(self.host, self.port)
        self.sock = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that pins the validated public IP while preserving TLS SNI."""

    def connect(self) -> None:
        pinned_ip = resolve_public_ip(self.host, self.port)
        raw_sock = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


class PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(PinnedHTTPConnection, req)


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(PinnedHTTPSConnection, req, context=ssl.create_default_context())


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """HTTP redirect handler enforcing max_redirections=5 and SSRF validation per hop."""

    max_redirections = 5

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> urllib.request.Request | None:
        target = urljoin(req.full_url, newurl)
        validate_public_http_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def build_safe_opener() -> urllib.request.OpenerDirector:
    """Build urllib opener with env proxies disabled, DNS-pinned sockets, and safe redirects."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        PinnedHTTPHandler(),
        PinnedHTTPSHandler(),
        SafeRedirectHandler(),
    )


def resolve_url(url: str) -> dict[str, Any]:
    """Resolve redirects safely (DNS-pinned, SSRF-hardened) and check live HTTP status."""
    try:
        validate_public_http_url(url)
    except ValueError as exc:
        return {
            "original_url": url,
            "canonical_url": url,
            "http_status": 0,
            "page_title": "",
            "closed_signal": False,
            "error": str(exc)[:120],
        }

    opener = build_safe_opener()
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )
    try:
        with opener.open(req, timeout=12) as resp:
            final_url = resp.geturl()
            status = resp.status
            body = resp.read(120_000).decode("utf-8", errors="replace")
            title_m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
            title = html_lib.unescape(re.sub(r"\s+", " ", title_m.group(1))).strip() if title_m else ""
            lower = body.lower()
            closed = any(
                phrase in lower
                for phrase in (
                    "no longer accepting",
                    "job not found",
                    "position has been filled",
                    "this job is no longer available",
                    "posting has expired",
                    "page not found",
                    "404 not found",
                )
            )
            return {
                "original_url": url,
                "canonical_url": final_url,
                "http_status": status,
                "page_title": title[:120],
                "closed_signal": closed,
                "error": None,
            }
    except urllib.error.HTTPError as exc:
        return {
            "original_url": url,
            "canonical_url": exc.geturl() or url,
            "http_status": exc.code,
            "page_title": "",
            "closed_signal": exc.code in (404, 410),
            "error": f"HTTP {exc.code}",
        }
    except Exception as exc:
        return {
            "original_url": url,
            "canonical_url": url,
            "http_status": 0,
            "page_title": "",
            "closed_signal": False,
            "error": str(exc)[:120],
        }


GRAD_FORWARD_RE = re.compile(
    r"\b(?:eligible\s+batch|batch(?:\s+eligib(?:le|ility))?|eligibility\s+for\s+(?:the\s+)?batch|class\s+of|cohort|graduat(?:ing|es?|ion)(?:\s+(?:in|year|batch))?|pass\s*-?\s*outs?|expected(?:\s+graduation)?)\b"
    r"[:\-\s]*(?:(?:in|of|year|batch)\s+)*((?:202[3-9])(?:\s*(?:,|/|&|\band\b|\bor\b)\s*202[3-9])*)",
    re.I,
)
GRAD_BACKWARD_RE = re.compile(
    r"\b((?:202[3-9])(?:\s*(?:,|/|&|\band\b|\bor\b)\s*202[3-9])*)\s*(?:batch|graduates?|graduating|pass\s*-?\s*outs?|cohort)\b",
    re.I,
)
NON_GRAD_DATE_RE = re.compile(r"\b(deadline|last\s*date|closing\s*date|expires?|copyright)\b|©", re.I)


CLAUSE_SPLIT_RE = re.compile(
    r"[\n|;]+|(?=\b(?:deadline|last\s*date|closing\s*date|expires?|copyright)\b)|(?=©)",
    re.I,
)


def _years_in_grad_context(text: str) -> list[str]:
    """Return years (2023-2029) explicitly tied to graduation/batch/cohort wording."""
    matched: set[str] = set()
    for clause in CLAUSE_SPLIT_RE.split(text):
        if not clause.strip():
            continue
        if NON_GRAD_DATE_RE.search(clause):
            continue
        for pat in (GRAD_FORWARD_RE, GRAD_BACKWARD_RE):
            for m in pat.finditer(clause):
                matched.update(BATCH_RE.findall(m.group(1)))
    return sorted(matched)


def classify_eligibility(text: str) -> tuple[str, list[str]]:
    """Conservatively classify 2028 eligibility: unknown unless 2028 is stated in grad/batch context."""
    grad_years = _years_in_grad_context(text)
    low = text.lower()
    if "2028" in grad_years:
        return "explicitly_eligible", grad_years
    if grad_years and "2028" not in grad_years:
        return "ineligible", grad_years
    if "experienced" in low or "years of experience" in low or "2+ years" in low or "3+ years" in low or "phd only" in low:
        return "ineligible", grad_years
    return "unknown", grad_years


def extract_deadline(text: str) -> str:
    """Extract explicit application deadline mention if present."""
    m = DEADLINE_RE.search(text)
    return m.group(1).strip()[:50] if m else ""


def score_source_quality(ch_state: dict[str, Any]) -> int:
    """Rank source channel quality (0-100) using relevance, quality, activity, and subscribers."""
    cls = ch_state.get("classification", {})
    score = 0
    score += {"high": 40, "medium": 20, "low": 0}.get(cls.get("relevance", "low"), 0)
    score += {"high": 30, "medium": 15, "low": 0}.get(cls.get("quality", "low"), 0)
    score += {"daily/weekly": 20, "monthly": 10, "stale": 0}.get(cls.get("activity", "stale"), 0)
    subs = int(ch_state.get("subs_num") or 0)
    if subs >= 50_000:
        score += 10
    elif subs >= 5_000:
        score += 5
    return score


def pick_apply_url(urls: list[str]) -> str | None:
    """Select most likely job application URL from post links, skipping channel promo links."""
    filtered = [
        u for u in urls
        if not any(d in urlparse(u).netloc.lower() for d in BAD_REDIRECT_DOMAINS)
    ]
    if not filtered:
        return None
    for u in filtered:
        if any(d in u.lower() for d in ATS_DOMAINS):
            return u
    return filtered[0]


def main() -> int:
    state_data = json.loads(STATE_JSON.read_text(encoding="utf-8"))
    posts_data = json.loads(POSTS_JSON.read_text(encoding="utf-8"))
    tracker_data = json.loads(TRACKER_JSON.read_text(encoding="utf-8"))

    channels = state_data.get("channels", {})
    rel_counts = Counter(c.get("classification", {}).get("relevance", "?") for c in channels.values())
    qual_counts = Counter(c.get("classification", {}).get("quality", "?") for c in channels.values())
    act_counts = Counter(c.get("classification", {}).get("activity", "?") for c in channels.values())
    lang_counts = Counter(c.get("classification", {}).get("language", "?") for c in channels.values())
    print("Channel classification:", {
        "relevance": dict(rel_counts),
        "quality": dict(qual_counts),
        "activity": dict(act_counts),
        "language": dict(lang_counts),
    })

    existing_urls = {a.get("url", "").rstrip("/").lower() for a in tracker_data.get("applications", [])}
    existing_keys = {
        (a.get("company", "").strip().lower(), str(a.get("requisition", "")).strip().lower())
        for a in tracker_data.get("applications", [])
    }

    candidates: list[dict[str, Any]] = []
    seen_apply_urls: set[str] = set()

    for p in posts_data.get("posts", []):
        ts = p.get("timestamp", "")
        if ts < "2026-11-25":
            continue
        ch_cls = channels.get(p["handle"], {}).get("classification", {})
        if ch_cls.get("language") != "en" or ch_cls.get("relevance") == "low":
            continue
        text = p.get("text", "")
        low = text.lower()
        if any(ex in low for ex in EXCLUDE_KW):
            continue
        if "intern" not in low:
            continue
        if not TRACK_RE.search(text):
            continue

        apply_url = pick_apply_url(p.get("urls", []))
        if not apply_url:
            continue

        elig, years = classify_eligibility(text)
        comp_m = COMPANY_RE.search(text)
        role_m = ROLE_RE.search(text)
        loc_m = LOC_RE.search(text)
        stip_m = STIPEND_RE.search(text)
        deadline = extract_deadline(text)
        source_score = score_source_quality(channels.get(p["handle"], {}))

        company = comp_m.group(1).strip() if comp_m else ""
        role = role_m.group(1).strip() if role_m else ""
        if not company:
            # Try "X Is Hiring For Y" pattern
            m_hire = re.match(r"^([A-Z][A-Za-z0-9 .&-]{1,40}?)\s+(?:is\s+)?[Hh]iring\s+(?:for\s+)?([^\n]+)", text)
            if m_hire:
                company = m_hire.group(1).strip()
                role = role or m_hire.group(2).strip()

        flags = []
        if any(s in urlparse(apply_url).netloc.lower() for s in SHORTENER_DOMAINS):
            flags.append("shortlink")
        if "referral" in low or "micro1" in low:
            flags.append("suspicious_referral_or_mass_blast")
        if apply_url.rstrip("/").lower() in existing_urls:
            flags.append("already_in_tracker")
        if apply_url in seen_apply_urls:
            flags.append("duplicate_across_channels")
        seen_apply_urls.add(apply_url)

        candidates.append(
            {
                "post_id": p["id"],
                "channel": f"@{p['handle']}",
                "timestamp": ts,
                "company": company[:60],
                "role": role[:80],
                "location": loc_m.group(1).strip()[:60] if loc_m else "",
                "stipend": stip_m.group(1).strip()[:60] if stip_m else "",
                "deadline": deadline,
                "source_quality_score": source_score,
                "eligibility": elig,
                "years_mentioned": years,
                "apply_url": apply_url,
                "flags": flags,
                "post_url": p["post_url"],
                "snippet": " ".join(text.split())[:280],
            }
        )

    # Prioritize explicitly_eligible + unknown for live official URL verification (up to 40 unique URLs)
    to_verify = [
        c for c in candidates
        if c["eligibility"] in ("explicitly_eligible", "unknown")
        and "duplicate_across_channels" not in c["flags"]
        and "suspicious_referral_or_mass_blast" not in c["flags"]
    ][:40]

    url_results: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(resolve_url, c["apply_url"]): c["apply_url"] for c in to_verify}
        for fut in concurrent.futures.as_completed(futs):
            u = futs[fut]
            url_results[u] = fut.result()

    for c in candidates:
        res = url_results.get(c["apply_url"])
        if res:
            c["verification"] = res
            if res["closed_signal"] or res["http_status"] in (404, 410):
                c["flags"].append("expired_or_missing")
            elif res["http_status"] == 200:
                c["flags"].append("live_verified")

    OUT_LEADS_JSON.write_text(
        json.dumps(
            {
                "total_candidates": len(candidates),
                "verified_checked": len(url_results),
                "candidates": candidates,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    elig_list = [c for c in candidates if c["eligibility"] == "explicitly_eligible" and "duplicate_across_channels" not in c["flags"]]
    unk_list = [c for c in candidates if c["eligibility"] == "unknown" and "duplicate_across_channels" not in c["flags"]]
    inelig_list = [c for c in candidates if c["eligibility"] == "ineligible" and "duplicate_across_channels" not in c["flags"]]

    md = [
        "# Telegram Extracted Internship Leads (Checked 2026-12-07)",
        "",
        f"- **Total recent internship candidates (`>= 2026-11-25`):** {len(candidates)}",
        f"- **Explicitly 2028-eligible (unique URLs):** {len(elig_list)}",
        f"- **Unknown graduation year (unique URLs):** {len(unk_list)}",
        f"- **Ineligible (2027/earlier only, unique URLs):** {len(inelig_list)}",
        f"- **Official URLs live-checked:** {len(url_results)}",
        "",
        "## Explicitly 2028-Eligible Leads",
        "",
    ]
    for c in elig_list:
        v = c.get("verification", {})
        st = f"HTTP {v.get('http_status', '?')} | closed={v.get('closed_signal', '?')} | canonical={v.get('canonical_url', c['apply_url'])}" if v else c["apply_url"]
        md.append(f"- **{c['company'] or 'Unknown'} — {c['role'] or 'Intern'}** ({c['channel']}, {c['timestamp'][:10]}) | flags={c['flags']}")
        md.append(f"  - {st}")

    OUT_LEADS_MD.write_text("\n".join(md), encoding="utf-8")
    print(f"Candidates: {len(candidates)} | Eligible(2028): {len(elig_list)} | Unknown: {len(unk_list)} | Ineligible: {len(inelig_list)} | Live-checked: {len(url_results)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
