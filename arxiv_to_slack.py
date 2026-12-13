#!/usr/bin/env python3
"""Post new arXiv papers that match a keyword list to a Slack channel.

Reads an arXiv RSS feed (https://rss.arxiv.org/rss/<categories>), filters the
day's announcements on keywords in the title and abstract, and posts each
match to Slack, with the abstract as a threaded reply.

Settings:
    config.yaml        categories, keywords, quotes (see comments in the file)
    SLACK_BOT_TOKEN_arxiv    Slack bot token (xoxb-...)
    SLACK_CHANNEL_ID   channel to post to (or pass --channel)
    SLACK_TEST_CHANNEL_ID  optional test channel, used with --test-channel

The two SLACK_ values can be environment variables or lines in a .env file
next to this script.
"""

import argparse
import collections
import csv
import datetime
import email.utils
import html
import json
import logging
import os
import random
import re
import sys
import time
import unicodedata
try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9: pip install backports.zoneinfo tzdata
    from backports.zoneinfo import ZoneInfo

import feedparser
import requests
import yaml

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
RSS_BASE = "https://rss.arxiv.org/rss/"
SLACK_TEXT_LIMIT = 3000  # max characters in one Slack text block
DEBUG_DIR = os.path.join(SCRIPT_DIR, "debug")
DEBUG_KEEP = 7  # how many saved feed copies to keep
STATE_DIR = os.path.join(SCRIPT_DIR, "state")
STATE_KEEP = 30  # how many daily state files to keep
DAILY_LOG_FIELDS = [
    "date",               # UTC date of the morning check
    "outcome",            # on_time, late, missed, holiday, post_failed
    "found_attempt",      # which check found the new feed (1-4, or 'manual')
    "checked_at_utc",     # time of that check
    "previous_check_utc", # time of the check before it (the feed appeared in between)
    "feed_updated_utc",   # when arXiv rebuilt the feed (its lastBuildDate)
    "minutes_waiting",    # how long the new feed sat there before we picked it up
    "feed_entries",       # papers in the feed (all types)
    "new_entries",        # papers with announce type 'new'
    "matched",            # papers that matched a keyword
    "team_only",          # team papers posted without a keyword match
    "posted",             # papers posted to Slack
    "failed",             # papers that failed to post
    "team_papers",        # matched papers with a team member among the first authors
    "keywords",           # how often each keyword matched, e.g. 'FRB:3; magnetar:1'
]

DEFAULT_CONFIG = {
    "categories": ["astro-ph"],
    "keywords": [],
    "case_sensitive_keywords": [],
    "announce_types": ["new", "cross"],
    "post_abstract": True,
    "max_authors": 3,
    "post_when_empty": True,
    "empty_message": "No new arXiv papers matched the keywords today.",
    "quotes": [],
    "extra_quotes_file": None,
    "arxiv_holidays": {},
    "retry_times_utc": ["08:30", "09:30", "11:00"],
    # Times in Slack messages are shown in these zones (label: IANA zone name).
    # The first one is the main one, the others go in brackets.
    "display_timezones": {"Amsterdam": "Europe/Amsterdam", "Montreal": "America/Toronto"},
    "astroflash_team": [],
    "author_aliases": {},
    "reaction_emoji": None,
    "reaction_min_authors": 1,
    # Which author positions count for team papers: null = every author,
    # 3 = only the first three (the ones visible in Slack).
    "team_author_limit": None,
    # Papers with a team member (see team_author_limit) are posted even without
    # a keyword match (any announce type), with a congratulations reply.
    "congratulate_team": True,
    # File with congratulation remarks, grouped by paper type (see congrats.yaml).
    # Without the file, the built-in CONGRATS below are used.
    "congrats_file": "congrats.yaml",
}

CONGRATS = {
    "any": [
        "The arXiv bot congratulates you on this fine day with your paper.",
        "We celebrate each step, not just publishing. Great job!",
        "The arXiv bot can't read the paper, but it's still proud of you.",
    ],
}


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def load_dotenv(path):
    """Read KEY=value lines from a .env file into os.environ.

    Values already set in the environment (e.g. from .bashrc) take priority.
    """
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def load_config(path):
    with open(path, encoding="utf-8") as f:
        config = {**DEFAULT_CONFIG, **(yaml.safe_load(f) or {})}

    # Optional private file with in-jokes / user mentions, kept out of git.
    extra = config["extra_quotes_file"]
    if extra:
        extra = os.path.join(os.path.dirname(os.path.abspath(path)), extra)
        if os.path.exists(extra):
            with open(extra, encoding="utf-8") as f:
                config["quotes"] = config["quotes"] + (yaml.safe_load(f) or [])

    # Congratulation remarks: {"any": [...], "new": [...], "cross": [...], "replace": [...]}
    config["congrats"] = CONGRATS
    congrats_file = config["congrats_file"]
    if congrats_file:
        congrats_file = os.path.join(os.path.dirname(os.path.abspath(path)), congrats_file)
        if os.path.exists(congrats_file):
            with open(congrats_file, encoding="utf-8") as f:
                config["congrats"] = yaml.safe_load(f) or CONGRATS

    if not config["keywords"] and not config["case_sensitive_keywords"]:
        raise SystemExit("config.yaml needs at least one keyword.")
    return config


def feed_url(categories):
    # arXiv lets you combine categories with '+' in one feed.
    return RSS_BASE + "+".join(categories)


# --------------------------------------------------------------------------- #
# Keyword matching
# --------------------------------------------------------------------------- #
def keyword_regex(keyword, case_sensitive=False):
    """Whole-word match with optional plural 's' and flexible spaces/hyphens.

    'FRB' matches 'FRB' and 'FRBs' but not 'FRBX'; 'PRS' doesn't match inside
    other words; 'fast radio burst' also matches 'Fast-Radio-Bursts'.
    """
    words = [re.escape(w) for w in keyword.split()]
    body = r"[\s\-]+".join(words)
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.compile(rf"(?<!\w){body}s?(?!\w)", flags)


def build_keyword_patterns(config):
    """List of (keyword, compiled regex) pairs."""
    patterns = [(k, keyword_regex(k)) for k in config["keywords"]]
    patterns += [(k, keyword_regex(k, case_sensitive=True)) for k in config["case_sensitive_keywords"]]
    return patterns


def get_matching_keywords(text, patterns):
    return [keyword for keyword, regex in patterns if regex.search(text)]


# --------------------------------------------------------------------------- #
# Reading the feed
# --------------------------------------------------------------------------- #
def get_rss_feed(url, retry_delays=(30, 120, 300)):
    """Download the feed with retries, then parse it.

    feedparser.parse(url) never raises on network errors, so we download with
    requests first: then failures raise and the retries actually happen.
    """
    for attempt in range(len(retry_delays) + 1):
        try:
            response = requests.get(url, headers={"User-Agent": "arxiv-to-slack"}, timeout=30)
            response.raise_for_status()
            return feedparser.parse(response.content), response
        except requests.RequestException as e:
            if attempt == len(retry_delays):
                logging.error(f"Failed to fetch RSS feed after {attempt + 1} attempts: {e}")
                raise
            wait = retry_delays[attempt]
            logging.warning(f"RSS fetch failed (attempt {attempt + 1}): {e}. Retrying in {wait}s.")
            time.sleep(wait)

def log_feed_details(feed, response):
    """Write what arXiv actually sent to the log."""
    h = response.headers
    logging.info(f"HTTP {response.status_code}, {len(response.content)} bytes, "
                 f"Date={h.get('Date')}, Last-Modified={h.get('Last-Modified')}, "
                 f"Age={h.get('Age')}, ETag={h.get('ETag')}")
    info = feed.feed
    logging.info(f"Feed: updated={info.get('updated')}, ttl={info.get('ttl')}, "
                 f"bozo={feed.bozo}")
    types = {}
    for e in feed.entries:
        t = e.get("arxiv_announce_type", "unknown")
        types[t] = types.get(t, 0) + 1
    dates = [e.published_parsed for e in feed.entries if e.get("published_parsed")]
    newest = time.strftime("%Y-%m-%d", max(dates)) if dates else "n/a"
    oldest = time.strftime("%Y-%m-%d", min(dates)) if dates else "n/a"
    logging.info(f"Entries: {len(feed.entries)}, newest={newest}, oldest={oldest}, types={types}")


def save_debug_copy(content, reason):
    """Save the raw feed to debug/ and keep only the last DEBUG_KEEP copies."""
    os.makedirs(DEBUG_DIR, exist_ok=True)
    path = os.path.join(DEBUG_DIR, f"feed-{time.strftime('%Y-%m-%d-%H%M')}-{reason}.xml")
    with open(path, "wb") as f:
        f.write(content)
    for name in sorted(os.listdir(DEBUG_DIR))[:-DEBUG_KEEP]:
        os.remove(os.path.join(DEBUG_DIR, name))
    logging.info(f"Saved raw feed to {path}")

def clean_abstract(description):
    # New arXiv descriptions start with "arXiv:2411.01234v1 Announce Type: new Abstract: ..."
    text = re.sub(r"^\s*arXiv:\S+\s+Announce Type:\s*\S+\s*Abstract:\s*", "",
                  description or "", flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


LATEX_ACCENTS = {"'": "\u0301", "`": "\u0300", "^": "\u0302", '"': "\u0308",
                 "~": "\u0303", "=": "\u0304", ".": "\u0307",
                 "c": "\u0327", "v": "\u030c", "u": "\u0306", "H": "\u030b", "k": "\u0328"}
LATEX_LETTERS = {"o": "ø", "O": "Ø", "l": "ł", "L": "Ł", "ss": "ß", "ae": "æ", "AE": "Æ"}
PLAIN_LETTERS = str.maketrans({"ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D",
                               "ß": "ss", "æ": "ae", "Æ": "AE"})


def latex_to_unicode(text):
    """Turn LaTeX accents into normal letters: "Dant\\'e M. Hewitt" -> "Danté M. Hewitt"."""
    if "\\" not in text and "{" not in text:
        return text
    text = re.sub(r"\\([ij])(?![A-Za-z])", lambda m: m.group(1), text)  # dotless i, j
    text = re.sub(r"""\\(['`^"~=.])\s*\{?([A-Za-z])\}?""",
                  lambda m: m.group(2) + LATEX_ACCENTS[m.group(1)], text)
    text = re.sub(r"\\([cvuHk])\s*\{?([A-Za-z])\}?",
                  lambda m: m.group(2) + LATEX_ACCENTS[m.group(1)], text)
    text = re.sub(r"\\(ss|ae|AE|o|O|l|L)(?![A-Za-z])", lambda m: LATEX_LETTERS[m.group(1)], text)
    text = text.replace("{", "").replace("}", "")
    return unicodedata.normalize("NFC", text)


def name_key(name):
    """(surname, first initial) of 'Dante M. Hewitt', 'C. Bassa' or 'Inés Pastor-Marazuela'.

    Case, accents, dots and hyphens are ignored. The surname is the last word
    longer than one letter, so trailing initials ('Sachin Pradeep E. T.') are skipped.
    """
    text = latex_to_unicode(name).translate(PLAIN_LETTERS)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    words = [w for w in re.sub(r"[.\-']", " ", text).casefold().split() if w.isalpha()]
    surnames = [w for w in words if len(w) > 1]
    if not surnames:
        return None
    return surnames[-1], words[0][0]


def build_team_keys(config):
    """The set of (surname, initial) pairs of everyone on the team, plus aliases."""
    names = list(config["astroflash_team"] or [])
    for alternatives in (config["author_aliases"] or {}).values():
        names += alternatives
    return {key for key in map(name_key, names) if key}


def team_authors(authors, team_keys, config):
    """Team members among the authors (only the first team_author_limit, if set)."""
    limit = config["team_author_limit"]
    candidates = authors[:limit] if limit else authors
    return [a for a in candidates if name_key(a) in team_keys]

def get_authors(entry):
    # The new feed puts all authors in one comma-separated <dc:creator>.
    authors = latex_to_unicode(html.unescape(entry.get("author", ""))).replace(" and ", ", ")
    return [a.strip() for a in authors.split(",") if a.strip()]


def get_arxiv_id(entry):
    match = re.search(r"\d{4}\.\d{4,5}", entry.get("id", "") + " " + entry.get("link", ""))
    return match.group(0) if match else entry.get("link", "")


def get_published(entry):
    # e.g. "Tue, 10 Mar 2026"
    if entry.get("published_parsed"):
        return time.strftime("%a, %d %b %Y", entry.published_parsed)
    return "N/A"


def entry_to_paper(entry):
    """Turn a feed entry into a plain dict with the fields we need."""
    return {
        "id": get_arxiv_id(entry),
        "title": re.sub(r"\s+", " ", html.unescape(entry.get("title", ""))).strip(),
        "authors": get_authors(entry),
        "abstract": clean_abstract(entry.get("summary", "")),
        "link": entry.get("link", "").replace("http://", "https://", 1),
        "type": entry.get("arxiv_announce_type", "unknown"),
        "categories": [tag["term"] for tag in entry.get("tags", []) if tag.get("term")],
        "published": get_published(entry),
    }


def find_matching_papers(feed, config, patterns, team_keys):
    """Return a list of (paper, matched_keywords, team_authors) to post.

    A paper is posted when it matches a keyword (only for announce_types), or
    when a team member is among its authors (see team_author_limit; any type,
    so new papers, cross-lists and new versions all get their moment).
    """
    seen = set()
    matches = []
    for entry in feed.entries:
        paper = entry_to_paper(entry)
        if paper["id"] in seen:
            continue
        seen.add(paper["id"])
        keywords = []
        if not config["announce_types"] or paper["type"] in config["announce_types"]:
            keywords = get_matching_keywords(paper["title"] + "\n" + paper["abstract"], patterns)
        team = team_authors(paper["authors"], team_keys, config)
        if len(team) < config["reaction_min_authors"]:
            team = []
        if keywords or (team and config["congratulate_team"]):
            matches.append((paper, keywords, team))
    return matches


# --------------------------------------------------------------------------- #
# Slack
# --------------------------------------------------------------------------- #
def slack_escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_authors(authors, max_authors):
    if not authors:
        return "N/A"
    if len(authors) > max_authors:
        return ", ".join(authors[:max_authors]) + " et al."
    return ", ".join(authors)


def format_paper_message(paper, max_authors, team=()):
    shown = paper["authors"][:max_authors]
    hidden = [a for a in team if a not in shown]
    if hidden:  # team members behind "et al.": 'A, B, C, including *X*, *Y* et al.'
        authors = ", ".join(slack_escape(a) for a in shown)
        extra = ", ".join(f"*{slack_escape(a)}*" for a in hidden)
        others = len(paper["authors"]) - len(shown) - len(hidden)
        if others > 0:
            authors += f", including {extra} et al."
        else:  # nobody else left to hide behind 'et al.'
            authors += f", {extra}"
    else:
        authors = slack_escape(format_authors(paper["authors"], max_authors))
    return (f"*Title* : {slack_escape(paper['title'])}\n"
            f"*Authors* : {authors}\n"
            f"*Published* : {paper['published']}\n"
            f"*Type* : {paper['type']}\n"
            f"*Link* : {paper['link']}\n")


def format_abstract_message(paper, keywords):
    if keywords:
        header = f"*Keywords* : {', '.join(keywords)}\nAbstract:\n"
    else:
        header = ("*Keywords* : none (team paper). "
                  "The arXiv announcer spotted a paper without a keyword!\nAbstract:\n")
    abstract = slack_escape(paper["abstract"])
    room = SLACK_TEXT_LIMIT - len(header) - 1
    if len(abstract) > room:
        abstract = abstract[:room - 1].rsplit(" ", 1)[0] + "…"
    return header + abstract

TYPE_WORDS = {"new": "new paper", "cross": "paper", "replace": "new version",
              "replace-cross": "new version"}


def format_congrats(paper, team, config):
    """'🎉 Congratulations Omar Ould-Boukattine on your new paper! <random quote>'"""
    what = TYPE_WORDS.get(paper["type"], "paper")
    names = join_and([f"*{slack_escape(name)}*" for name in team])
    pool = config["congrats"] or {}
    kind = "replace" if paper["type"].startswith("replace") else paper["type"]
    remarks = list(pool.get("any") or []) + list(pool.get(kind) or [])
    quote = random.choice(remarks) if remarks else ""
    return f":tada: Congratulations {names} on your {what}! {quote}".rstrip()


def add_reaction(client, channel_id, ts, emojis, test_mode=False):
    """React with one emoji or a list of emoji. A failing reaction is logged and never stops the posting."""
    if isinstance(emojis, str):
        emojis = [emojis]
    for emoji in emojis:
        if test_mode:
            print(f"    [reaction :{emoji}:]\n")
            continue
        try:
            client.reactions_add(channel=channel_id, timestamp=ts, name=emoji)
        except Exception as e:
            reason = e.response.get("error") if hasattr(e, "response") else e
            if reason == "missing_scope":
                reason = "missing_scope, the Slack app needs the reactions:write scope"
            if reason != "already_reacted":
                logging.warning(f"Could not add reaction :{emoji}: ({reason})")
        time.sleep(0.5)  # stay well within Slack's rate limit
            
def send_message(client, channel_id, message, thread_ts=None, test_mode=False, broadcast=False):
    """Post to Slack, or print when test_mode is on. Returns the message timestamp.

    broadcast=True makes a thread reply also show up in the channel itself.
    """
    if test_mode:
        prefix = ("    ↳ " + ("[also sent to channel] " if broadcast else "")) if thread_ts else ""
        print(prefix + message + "\n")
        return "test"
    response = client.chat_postMessage(
        channel=channel_id,
        text=message,
        thread_ts=thread_ts,
        reply_broadcast=bool(thread_ts and broadcast),
        unfurl_links=False,   # no link previews
        unfurl_media=False,
    )
    time.sleep(1.1)  # Slack allows about one message per second per channel
    return response["ts"]

# --------------------------------------------------------------------------- #
# Daily state, holidays and feed freshness
# --------------------------------------------------------------------------- #
def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def today_utc():
    return now_utc().date()


def utc_on(day, hhmm):
    """'09:30' on the given date, as a UTC datetime."""
    hour, minute = map(int, hhmm.split(":"))
    return datetime.datetime(day.year, day.month, day.day, hour, minute,
                             tzinfo=datetime.timezone.utc)


def join_and(items):
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def format_times(moments, config):
    """UTC datetimes in local time, e.g. '10:30 and 12:00 Amsterdam (04:30 and 06:00 Montreal)'."""
    zones = list((config["display_timezones"] or {"UTC": "UTC"}).items())
    parts = [f"{join_and(m.astimezone(ZoneInfo(tz)).strftime('%H:%M') for m in moments)} {label}"
             for label, tz in zones]
    return parts[0] + (f" ({', '.join(parts[1:])})" if len(parts) > 1 else "")


def feed_updated(feed, response):
    """When arXiv last rebuilt the feed, as a UTC datetime, or None.

    Taken from the feed's own <lastBuildDate> (arXiv doesn't send a
    Last-Modified header); the header is only a fallback.
    """
    parsed = feed.feed.get("updated_parsed") if feed is not None else None
    if parsed:
        return datetime.datetime(*parsed[:6], tzinfo=datetime.timezone.utc)
    value = response.headers.get("Last-Modified") if response is not None else None
    try:
        return email.utils.parsedate_to_datetime(value).astimezone(datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def stamp(moment):
    """UTC datetime as 'YYYY-MM-DD HH:MM', or '' for None."""
    return moment.strftime("%Y-%m-%d %H:%M") if moment else ""


def daily_log_path(test_channel):
    return os.path.join(SCRIPT_DIR, "refresh_log-test.csv" if test_channel else "refresh_log.csv")


def write_daily_log(path, row):
    """One row per day in a CSV file. A later run on the same day replaces that day's row."""
    if not path:
        return  # --test runs don't log
    rows = []
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if r.get("date") != row["date"]]
    rows.append(row)
    rows.sort(key=lambda r: r["date"])
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=DAILY_LOG_FIELDS, restval="", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    logging.info(f"Daily log: {row.get('outcome')} written to {path}")


def new_state():
    return {"done": False, "posted_ids": [], "warning_ts": None, "last_check": None}


def state_path(day, test_channel):
    suffix = "-test" if test_channel else ""
    return os.path.join(STATE_DIR, f"{day.isoformat()}{suffix}.json")


def load_state(path):
    """What earlier runs today already did (empty state on the first run)."""
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return new_state()


def save_state(path, state):
    if not path:
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f)
    for name in sorted(os.listdir(STATE_DIR))[:-STATE_KEEP]:
        os.remove(os.path.join(STATE_DIR, name))


def holiday_name(day, config):
    """Name of the arXiv holiday that cancelled last evening's announcement, or None.

    Announcements happen at 20:00 US Eastern, so a holiday on date D means
    there is no new feed on the morning (UTC) of D+1.
    """
    holidays = {str(k): v for k, v in (config["arxiv_holidays"] or {}).items()}
    return holidays.get(str(day - datetime.timedelta(days=1)))


def feed_status(feed, day):
    """Returns (status, newest_date): 'empty', 'stale' (older than today) or 'fresh'."""
    if not feed.entries:
        return "empty", None
    dates = [e.published_parsed for e in feed.entries if e.get("published_parsed")]
    newest = datetime.date(*max(dates)[:3]) if dates else None
    if newest is not None and newest < day:
        return "stale", newest
    return "fresh", newest


def report_not_fresh(client, channel_id, config, state, state_file, status, newest,
                     holiday, attempt, day, test_mode, modified=None, log_path=None, row=None):
    """Say why there are no papers: a new message on check 1, replies in that thread later."""
    checked = now_utc()
    now = format_times([checked], config)
    retry_times = config["retry_times_utc"]
    last = attempt >= len(retry_times) + 1
    previous = state.get("last_check")
    state["last_check"] = checked.isoformat()  # so finish_day can say when the feed appeared
    save_state(state_file, state)
    if row is not None and previous:
        row["previous_check_utc"] = stamp(datetime.datetime.fromisoformat(previous))

    if status == "empty":
        reason = "the feed is still empty"
    else:
        reason = f"the newest papers in the feed are from {newest.strftime('%a %d %b')}"

    if row is not None and ((holiday and attempt == 1) or (last and not holiday)):
        # The feed still holds an earlier day's papers, so its counts would mislead here.
        row.update(outcome="holiday" if holiday else "missed", found_attempt="",
                   feed_entries="", new_entries="",
                   checked_at_utc=stamp(checked), feed_updated_utc=stamp(modified))
        write_daily_log(log_path, row)

    if holiday:
        if attempt != 1:
            return  # the first check already explained the holiday
        text = (f"No new arXiv announcement last night: arXiv holiday ({holiday}). "
                "The next feed is expected tomorrow morning.")
    elif attempt == 1:
        text = (f"arXiv hasn't published today's papers yet ({reason}). "
                f"I'll check again at {format_times([utc_on(day, t) for t in retry_times], config)}.")
    elif not last:
        text = f"Checked again at {now}: still not updated ({reason})."
    else:
        text = (f"Checked again at {now}: still not updated ({reason}). "
                "That was the last check today. arXiv may have postponed today's mailing, "
                "see status.arxiv.org. I'll try again tomorrow.")

    ts = send_message(client, channel_id, text, thread_ts=state["warning_ts"], test_mode=test_mode)
    if state["warning_ts"] is None:
        state["warning_ts"] = ts
        save_state(state_file, state)


def finish_day(client, channel_id, config, state, state_file, modified, test_mode,
               log_path=None, row=None, outcome=None):
    """Mark today as done. If a 'not updated yet' message exists, reply that the feed is here.

    That reply is also sent to the channel, so people see that arXiv has caught up.
    """
    now = now_utc()
    previous = state.get("last_check")
    previous = datetime.datetime.fromisoformat(previous) if previous else None

    if row is not None:
        row.update(outcome=outcome or ("late" if state["warning_ts"] else "on_time"),
                   checked_at_utc=stamp(now), previous_check_utc=stamp(previous),
                   feed_updated_utc=stamp(modified))
        if modified and modified <= now:
            row["minutes_waiting"] = round((now - modified).total_seconds() / 60)
        write_daily_log(log_path, row)
    if outcome == "post_failed":
        return  # not done: the next check tries the failed papers again

    if state["warning_ts"]:
        text = ":white_check_mark: *arXiv has updated: today's papers are in the channel.*\n"
        if modified and (previous is None or previous <= modified <= now):
            text += f"The feed was updated at {format_times([modified], config)}, "
        elif previous:
            text += f"The feed was updated after the check at {format_times([previous], config)}, "
        text += f"and this check at {format_times([now], config)} picked it up."
        send_message(client, channel_id, text, thread_ts=state["warning_ts"],
                     test_mode=test_mode, broadcast=False)
    state["done"] = True
    save_state(state_file, state)
    
# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def parse_args():
    parser = argparse.ArgumentParser(description="Post keyword-matched arXiv papers to Slack.")
    parser.add_argument("--config", default=os.path.join(SCRIPT_DIR, "config.yaml"),
                        help="Path to the YAML config (default: config.yaml next to this script).")
    parser.add_argument("--channel", help="Slack channel ID (default: SLACK_CHANNEL_ID).")
    parser.add_argument("--test-channel", action="store_true",
                        help="Post to the test channel in SLACK_TEST_CHANNEL_ID.")
    parser.add_argument("--test", action="store_true", help="Print messages instead of posting to Slack.")
    parser.add_argument("--no-abstract", action="store_true", help="Don't post abstracts in a thread.")
    parser.add_argument("--force-empty", action="store_true", help="Pretend nothing matched (for testing).")
    parser.add_argument("--log-file", help="Also write the log to this file.")
    parser.add_argument("--attempt", type=int,
                        help="Which check of the day this is (1, 2, 3, 4). Cron sets this; leave out for a manual run.")
    parser.add_argument("--force", action="store_true",
                        help="Ignore today's state file (post again).")
    parser.add_argument("--date", type=datetime.date.fromisoformat,
                        help="Pretend today is this date, YYYY-MM-DD (for testing).")
    return parser.parse_args()


def main():
    args = parse_args()

    handlers = [logging.StreamHandler()]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s - %(levelname)s - %(message)s")

    load_dotenv(os.path.join(SCRIPT_DIR, ".env"))
    config = load_config(args.config)
    channel_id = args.channel or os.environ.get("SLACK_CHANNEL_ID")
    if args.test_channel:
        channel_id = os.environ.get("SLACK_TEST_CHANNEL_ID")
        if not channel_id:
            sys.exit("--test-channel needs SLACK_TEST_CHANNEL_ID to be set.")

    client = None
    if not args.test:
        token = os.environ.get("SLACK_BOT_TOKEN_arxiv")
        if not token or not channel_id:
            message = ("Set SLACK_BOT_TOKEN_arxiv and SLACK_CHANNEL_ID (in .env or your environment), "
                       "or use --test to print instead of posting.")
            logging.error(message)
            sys.exit(message)
        from slack_sdk import WebClient
        client = WebClient(token=token)

    today = args.date or today_utc()
    state_file = None if args.test else state_path(today, args.test_channel)
    state = new_state() if args.force else load_state(state_file)
    if state["done"]:
        logging.info("DECISION: today's papers were already posted. Nothing to do.")
        return
    url = feed_url(config["categories"])
    try:
        feed, response = get_rss_feed(url)
    except Exception as e:
        logging.error(f"DECISION: fetch failed: {e}")
        raise
        
    log_feed_details(feed, response)
    status, newest = feed_status(feed, today)
    holiday = holiday_name(today, config)
    modified = feed_updated(feed, response)
    log_path = None if args.test else daily_log_path(args.test_channel)
    row = {"date": today.isoformat(), "found_attempt": args.attempt or "manual",
           "feed_entries": len(feed.entries),
           "new_entries": sum(e.get("arxiv_announce_type") == "new" for e in feed.entries)}
    # An outdated feed is not posted, unless you use --force.
    if status == "empty" or (status == "stale" and not args.force):
        save_debug_copy(response.content, status)
        logging.info(f"DECISION: feed {status} (newest={newest}, holiday={holiday}, "
                     f"attempt={args.attempt}).")
        if args.attempt:
            report_not_fresh(client, channel_id, config, state, state_file, status, newest,
                             holiday, args.attempt, today, args.test,
                             modified, log_path, row)
        return

    patterns = build_keyword_patterns(config)
    team_keys = build_team_keys(config)
    papers = [] if args.force_empty else find_matching_papers(feed, config, patterns, team_keys)
    matched = sum(1 for _, keywords, _ in papers if keywords)
    team_only = sum(1 for _, keywords, team in papers if team and not keywords)
    logging.info(f"DECISION: feed has {len(feed.entries)} papers, {matched} matched, "
                 f"{team_only} more by the team.")
    keyword_counts = collections.Counter(k for _, keywords, _ in papers for k in keywords)
    row.update(matched=matched, team_only=team_only, posted=0, failed=0,
               team_papers=sum(1 for _, _, team in papers if team),
               keywords="; ".join(f"{k}:{n}" for k, n in keyword_counts.most_common()))

    if not papers:
        if config["post_when_empty"]:
            message = config["empty_message"]
            if config["quotes"]:
                message += f"\n_{random.choice(config['quotes'])}_"
            send_message(client, channel_id, message, test_mode=args.test)
        finish_day(client, channel_id, config, state, state_file, modified, args.test, log_path, row)
        return

    posted, failed = 0, []
    for paper, keywords, team in papers:
        if paper["id"] in state["posted_ids"]:
            continue  # an earlier run already posted this one
        try:
            message = format_paper_message(paper, config["max_authors"], team)
            thread_ts = send_message(client, channel_id, message, test_mode=args.test)
            if config["reaction_emoji"] and team:
                logging.info(f"Team authors: {', '.join(team)}")
                add_reaction(client, channel_id, thread_ts, config["reaction_emoji"],
                             test_mode=args.test)
                             
            if config["post_abstract"] and not args.no_abstract and paper["abstract"]:
                send_message(client, channel_id, format_abstract_message(paper, keywords),
                             thread_ts=thread_ts, test_mode=args.test)
            if team and config["congratulate_team"]:
                send_message(client, channel_id, format_congrats(paper, team, config),
                             thread_ts=thread_ts, test_mode=args.test)

            logging.info(f"Posted {paper['id']}: {paper['title']}")
            posted += 1
            state["posted_ids"].append(paper["id"])
            save_state(state_file, state)
        except Exception as e:  # one failing paper shouldn't stop the rest
            # Slack errors carry a short code like 'not_in_channel' in e.response.
            reason = e.response.get("error") if hasattr(e, "response") else e
            logging.error(f"Failed to post {paper['id']}: {reason}")
            failed.append(str(reason))

    summary = f"{len(papers)} to post, {posted} posted, {len(failed)} failed"
    row.update(posted=len(state["posted_ids"]) if state_file else posted, failed=len(failed))
    if failed:
        logging.error(f"{summary}: {', '.join(sorted(set(failed)))}")
        finish_day(client, channel_id, config, state, state_file, modified, args.test,
                   log_path, row, outcome="post_failed")
        sys.exit(1)
    logging.info(summary)
    finish_day(client, channel_id, config, state, state_file, modified, args.test, log_path, row)


if __name__ == "__main__":
    main()
