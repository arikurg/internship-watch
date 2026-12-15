#!/usr/bin/env python3
"""Email me when a new research position shows up on Georgia Tech ECE's board.

Reads https://researchopportunities.ece.gatech.edu/research-positions/ (public,
no login), compares the postings against state/research_seen.json, and emails
anything new. Undergrad-eligible positions come first, passed deadlines are
marked, and each posting lists which parts of your background it mentions
(the fit_groups in research_config.json). Standard library only, like watch.py,
and it sends through watch.py's send_email, so it uses the same secrets.

Usage:
  python3 research_watch.py                  normal run: email new postings, update state
  python3 research_watch.py --dry-run        print the email instead of sending; state untouched
  python3 research_watch.py --test-email     email every posting on the board now; state untouched
  python3 research_watch.py --page-file F    read the board from a saved HTML file (for testing)
  python3 research_watch.py --if-due         skip unless check_every_minutes have passed since the
                                             last check (watch.yml calls it this way every run)

Email settings: the same environment variables as watch.py (SMTP_USER,
SMTP_PASSWORD, EMAIL_TO, and optional EMAIL_FROM, SMTP_HOST, SMTP_PORT).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html import escape
from html.parser import HTMLParser
from pathlib import Path

from watch import build_notice, send_email

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "research_config.json"
STATE_PATH = ROOT / "state" / "research_seen.json"

# One email when the board has been unreachable or unreadable this long.
ALERT_AFTER = timedelta(hours=24)
# Formidable Forms (the plugin behind the board) paginates with ?frm-page-<id>=<n>.
PAGE_LINK = re.compile(r"[?&]frm-page-\d+=\d+")
MAX_PAGES = 10
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; research-watch/1.0; +https://github.com/arikurg/internship-watch)",
    "Accept": "text/html,application/xhtml+xml",
}


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #

class PageText(HTMLParser):
    """Visible text of a page, one line per block element, plus its links."""

    BLOCKS = {"p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
              "section", "article", "header", "footer", "ul", "ol", "table", "hr", "dt", "dd"}
    SKIP = {"script", "style", "noscript", "template", "svg"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def read_page(html: str) -> tuple[str, list[str]]:
    parser = PageText()
    parser.feed(html)
    parser.close()
    return parser.text(), parser.links


def fetch_html(url: str, attempts: int = 3) -> str:
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not fetch {url}: {last}")


def load_board(url: str, page_file: str | None = None) -> list[dict]:
    """Every posting on the board, following pagination links if the board grows past one page."""
    if page_file:
        text, _ = read_page(Path(page_file).read_text())
        return parse_postings(text, url)

    postings: list[dict] = []
    queue, visited = [url], set()
    while queue and len(visited) < MAX_PAGES:
        page_url = queue.pop(0)
        if page_url in visited:
            continue
        visited.add(page_url)
        text, links = read_page(fetch_html(page_url))
        postings += parse_postings(text, url)
        for href in links:
            full = urllib.parse.urljoin(page_url, href)
            same_board = urllib.parse.urlsplit(full).path == urllib.parse.urlsplit(url).path
            if PAGE_LINK.search(full) and same_board and full not in visited:
                queue.append(full)

    unique: dict[str, dict] = {}
    for p in postings:
        unique.setdefault(p["key"], p)
    return list(unique.values())


# --------------------------------------------------------------------------- #
# Parse
# --------------------------------------------------------------------------- #

# Each posting on the board ends with its "Entry Created" line, so that line
# splits the page into postings. Fields are found by their labels, which keeps
# the parser working if the board reorders fields or changes its HTML.
CREATED = re.compile(
    r"Entry Created:\s*([A-Z][a-z]+\s+\d{1,2},\s+\d{4}\s+at\s+\d{1,2}:\d{2}\s*[ap]m)", re.IGNORECASE
)
LABELS = [
    ("title", re.compile(r"\bResearch:")),
    ("advisor", re.compile(r"\bAdvisor:")),
    ("lab", re.compile(r"\bLab details:")),
    ("tigs", re.compile(r"\bTIGs:")),
    ("seeking", re.compile(r"\bSeeking:")),
    ("due", re.compile(r"\bApplication Due\b:?")),
    ("keywords", re.compile(r"\bResearch keywords:")),
    ("description", re.compile(r"\bDescription:")),
]
DATE = re.compile(r"([A-Z][a-z]+\s+\d{1,2},\s+\d{4})")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
POSITIONS = re.compile(r"(\d+)\s+positions?", re.IGNORECASE)


def flatten(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def parse_date(value: str) -> date | None:
    try:
        return datetime.strptime(flatten(value).replace(" ,", ","), "%B %d, %Y").date()
    except ValueError:
        return None


def parse_created(value: str) -> datetime | None:
    try:
        return datetime.strptime(flatten(value).lower(), "%B %d, %Y at %I:%M %p")
    except ValueError:
        return None


def split_fields(block: str) -> dict[str, str]:
    """Text after each label, up to the next label. Only each label's first use counts."""
    hits = []
    for name, pattern in LABELS:
        m = pattern.search(block)
        if m:
            hits.append((m.start(), m.end(), name))
    hits.sort()
    fields = {}
    for i, (_, end, name) in enumerate(hits):
        stop = hits[i + 1][0] if i + 1 < len(hits) else len(block)
        fields[name] = flatten(block[end:stop]).strip(" ,;|")
    return fields


def parse_postings(text: str, board_url: str) -> list[dict]:
    postings = []
    start = 0
    for m in CREATED.finditer(text):
        block = text[start:m.start()]
        start = m.end()
        fields = split_fields(block)
        if not fields.get("title"):
            continue
        created_text = flatten(m.group(1))
        seeking = fields.get("seeking", "")
        due_text = fields.get("due", "")
        due_date = DATE.search(due_text)
        apply_to = EMAIL.search(due_text)
        count = POSITIONS.search(seeking)
        advisor = fields.get("advisor", "")
        key_src = f"{created_text}|{advisor}".lower()
        postings.append({
            "key": hashlib.sha1(key_src.encode()).hexdigest()[:16],
            "title": fields["title"],
            "advisor": advisor,
            "lab": fields.get("lab", ""),
            "tigs": fields.get("tigs", ""),
            "seeking": POSITIONS.sub("", seeking).strip(" ,"),
            "positions": int(count.group(1)) if count else None,
            "undergrad": "undergrad" in seeking.lower(),
            "due": parse_date(due_date.group(1)) if due_date else None,
            "due_text": due_date.group(1) if due_date else "",
            "apply_to": apply_to.group(0) if apply_to else "",
            "keywords": fields.get("keywords", ""),
            "description": fields.get("description", ""),
            "created": parse_created(created_text),
            "created_text": created_text,
            "url": board_url,
        })
    return postings


# --------------------------------------------------------------------------- #
# Fit
# --------------------------------------------------------------------------- #

def fit_matches(posting: dict, groups: dict[str, list[str]]) -> list[tuple[str, list[str]]]:
    """Which background groups the posting mentions, with the words that matched."""
    haystack = " ".join([posting["title"], posting["keywords"], posting["description"]]).lower()
    found = []
    for group, words in groups.items():
        hits = []
        for word in words:
            w = word.lower()
            # Whole-word match; terms like "c++" or "wi-fi" end in a non-word character.
            pattern = r"(?<![\w])" + re.escape(w) + (r"(?![\w])" if w[-1].isalnum() else "")
            if re.search(pattern, haystack):
                hits.append(word)
        if hits:
            found.append((group, hits))
    return found


def odd_gatech_address(address: str) -> bool:
    """True for addresses like name@ecegatech.edu that are probably missing a dot."""
    domain = address.rsplit("@", 1)[-1].lower()
    return domain.endswith("gatech.edu") and domain != "gatech.edu" and not domain.endswith(".gatech.edu")


# --------------------------------------------------------------------------- #
# Email
# --------------------------------------------------------------------------- #

def tz_from(config: dict):
    name = config.get("timezone") or "America/New_York"
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return timezone.utc


def short(text: str, limit: int = 320) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "…"


def build_email(postings: list[dict], config: dict, heading: str, today: date) -> tuple[str, str, str]:
    groups = config.get("fit_groups", {})
    # Undergrad-eligible first, newest first within each group.
    postings = sorted(postings, key=lambda p: (not p["undergrad"],
                                               -(p["created"].timestamp() if p["created"] else 0)))
    undergrad = sum(1 for p in postings if p["undergrad"])

    if heading == "new" and len(postings) == 1:
        p = postings[0]
        subject = f"New ECE research position: {p['title']} ({p['advisor']})"
        if p["undergrad"]:
            subject += " · undergrads eligible"
    elif heading == "new":
        subject = f"{len(postings)} new ECE research positions ({undergrad} open to undergrads)"
    elif heading == "live":
        subject = f"Research watcher is live: {len(postings)} positions on the ECE board"
    else:
        subject = f"[test] {len(postings)} positions on the ECE research board"

    intro = {
        "new": "New on the Georgia Tech ECE research positions board:",
        "live": "Your research watcher is running. These positions are on the board right now, "
                "and you'll get an email when a new one appears.",
        "test": "Test email. These positions are on the board right now:",
    }[heading]
    if not postings:
        intro += "\n\n(The board has no postings at the moment.)"

    text_lines = [intro, ""]
    html_parts = []
    for p in postings:
        passed = p["due"] is not None and p["due"] < today
        matches = fit_matches(p, groups)
        match_text = "; ".join(f"{g} ({', '.join(w)})" for g, w in matches) or "nothing in your fit_groups"
        seats = f"{p['positions']} position{'s' if p['positions'] != 1 else ''}" if p["positions"] else ""
        who = ", ".join(x for x in [p["seeking"], seats] if x)
        if p["due_text"]:
            apply_line = f"Apply by {p['due_text']}"
            if p["apply_to"]:
                apply_line += f" to {p['apply_to']}"
                if odd_gatech_address(p["apply_to"]):
                    apply_line += " (address looks mistyped: check the dot before gatech.edu)"
            if passed:
                apply_line += " · DEADLINE PASSED"
        else:
            apply_line = f"Apply to {p['apply_to']}" if p["apply_to"] else "No deadline listed"
        advisor_line = " · ".join(x for x in [f"Advisor: {p['advisor']}" if p["advisor"] else "", p["lab"]] if x)

        text_lines += [
            ("[Undergrads eligible] " if p["undergrad"] else "[Grad students only] ") + p["title"],
            f"  {advisor_line}",
            f"  Seeking: {who}",
            f"  {apply_line}",
        ]
        if p["keywords"]:
            text_lines.append(f"  Keywords: {p['keywords']}")
        if p["description"]:
            text_lines.append(f"  {short(p['description'])}")
        text_lines += [f"  Matches your background: {match_text}", f"  Posted {p['created_text']}", ""]

        badge = (
            '<span style="display:inline-block;background:#dcfce7;color:#166534;border-radius:4px;'
            'padding:1px 6px;font-size:12px;font-weight:700;margin-bottom:4px">Undergrads eligible</span>'
            if p["undergrad"] else
            '<span style="display:inline-block;background:#f3f4f6;color:#4b5563;border-radius:4px;'
            'padding:1px 6px;font-size:12px;font-weight:700;margin-bottom:4px">Grad students only</span>'
        )
        passed_html = (
            ' <span style="background:#fee2e2;color:#991b1b;border-radius:4px;padding:1px 6px;'
            'font-size:12px;font-weight:700">Deadline passed</span>' if passed else ""
        )
        apply_html = escape(apply_line.replace(" · DEADLINE PASSED", ""))
        extra = []
        if p["keywords"]:
            extra.append(f'<div style="color:#333;margin-top:4px"><b>Keywords:</b> {escape(p["keywords"])}</div>')
        if p["description"]:
            extra.append(f'<div style="color:#444;margin-top:6px;font-size:14px">{escape(short(p["description"]))}</div>')
        html_parts.append(f"""
        <tr><td style="padding:14px 0;border-bottom:1px solid #e5e5e5">
          {badge}<br>
          <a href="{escape(p['url'])}" style="font-size:16px;font-weight:600;color:#1a56db;text-decoration:none">{escape(p['title'])}</a>
          <div style="color:#333;margin-top:4px">{escape(advisor_line)}</div>
          <div style="color:#333;margin-top:2px"><b>Seeking:</b> {escape(who)}</div>
          <div style="color:#333;margin-top:2px">{apply_html}{passed_html}</div>
          {''.join(extra)}
          <div style="color:#333;margin-top:6px;font-size:14px"><b>Matches your background:</b> {escape(match_text)}</div>
          <div style="color:#777;font-size:13px;margin-top:4px">Posted {escape(p['created_text'])}</div>
        </td></tr>""")

    footer = f"Source: {config['board_url']}"
    text_lines.append(footer)
    text = "\n".join(text_lines)
    intro_html = escape(intro).replace("\n", "<br>")
    html = f"""<!doctype html>
<html><body style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;max-width:620px;margin:0 auto;padding:16px;color:#111">
  <p style="margin:0 0 8px">{intro_html}</p>
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0">{''.join(html_parts)}</table>
  <p style="color:#999;font-size:12px;margin-top:16px"><a href="{escape(config['board_url'])}" style="color:#999">{escape(footer)}</a></p>
</body></html>"""
    return subject, text, html


def deliver(subject: str, text: str, html: str, dry_run: bool) -> None:
    if dry_run:
        print(f"--- dry run: would send ---\nSubject: {subject}\n\n{text}\n---")
        return
    send_email(subject, text, html)
    print(f"sent: {subject}")


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #

def load_state() -> dict | None:
    if not STATE_PATH.exists():
        return None
    return json.loads(STATE_PATH.read_text())


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    state["seen"] = sorted(set(state.get("seen", [])))
    STATE_PATH.write_text(json.dumps(state, indent=1) + "\n")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--test-email", action="store_true")
    parser.add_argument("--page-file", help="read the board from a saved HTML file (for testing)")
    parser.add_argument("--if-due", action="store_true",
                        help="skip unless check_every_minutes have passed since the last check")
    args = parser.parse_args()
    if os.environ.get("TEST_EMAIL") in {"1", "true"}:
        args.test_email = True

    config = json.loads(CONFIG_PATH.read_text())
    tz = tz_from(config)
    now = datetime.now(timezone.utc)
    today = now.astimezone(tz).date()
    state = load_state()

    if args.if_due and state and state.get("last_checked"):
        every = timedelta(minutes=int(config.get("check_every_minutes", 180)))
        last = datetime.fromisoformat(state["last_checked"])
        if now - last < every:
            print(f"not due: last checked {last:%Y-%m-%d %H:%M} UTC, checking every {every}")
            return 0

    try:
        postings = load_board(config["board_url"], args.page_file)
        if not postings:
            raise RuntimeError("the board loaded but no postings could be read; its layout may have changed")
    except Exception as exc:  # noqa: BLE001 (any failure here means we can't read the board)
        print(f"board check failed: {exc}", file=sys.stderr)
        if state is None or args.test_email:
            return 1  # first or manual run: fail loudly so the Actions tab shows it
        failing_since = datetime.fromisoformat(state.get("failing_since") or now.isoformat())
        state["failing_since"] = failing_since.isoformat(timespec="seconds")
        state["last_checked"] = now.isoformat(timespec="seconds")
        if now - failing_since >= ALERT_AFTER and not state.get("failure_alerted"):
            hours = int((now - failing_since).total_seconds() // 3600)
            deliver(*build_notice(
                "GT ECE research board unreachable",
                f"The research watcher hasn't been able to read {config['board_url']} for about {hours} hours.\n\n"
                f"Last error: {exc}\n\nIt keeps trying on every run and will email new postings once the board is "
                "readable again. You won't get another notice about this outage.",
            ), args.dry_run)
            state["failure_alerted"] = True
        if not args.dry_run:
            save_state(state)
        return 0

    if config.get("undergrad_only"):
        postings = [p for p in postings if p["undergrad"]]
    print(f"board has {len(postings)} postings "
          f"({sum(1 for p in postings if p['undergrad'])} open to undergrads)")

    if args.test_email:
        deliver(*build_email(postings, config, "test", today), args.dry_run)
        return 0

    if state is None:
        print("first run: recording current postings as seen")
        if config.get("notify_on_first_run", True):
            deliver(*build_email(postings, config, "live", today), args.dry_run)
        if not args.dry_run:
            save_state({"seen": [p["key"] for p in postings], "last_checked": now.isoformat(timespec="seconds")})
        return 0

    recovered = "failing_since" in state
    state.pop("failing_since", None)
    state.pop("failure_alerted", None)

    seen = set(state.get("seen", []))
    new = [p for p in postings if p["key"] not in seen]
    print(f"{len(new)} new")
    if new:
        # Send first. If the email fails, the run fails and the state stays
        # unchanged, so the next run retries the same postings.
        deliver(*build_email(new, config, "new", today), args.dry_run)
        state["seen"] = sorted(seen | {p["key"] for p in new})
        state["last_new"] = now.isoformat(timespec="seconds")

    if args.if_due:
        state["last_checked"] = now.isoformat(timespec="seconds")
    if not args.dry_run and (new or recovered or args.if_due):
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
