#!/usr/bin/env python3
"""Telegram stock alert bot. Python standard library only.

    python3 bot.py            one check: sends whatever is due right now
    python3 bot.py --test     sends a test message and reports what works
    python3 bot.py --loop     keeps running (for an always-on computer)
    python3 bot.py --dry-run  prints messages instead of sending them
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
NY = ZoneInfo("America/New_York")
UA = "Mozilla/5.0 (compatible; personal-stock-bot/1.0)"

# Checked in this order: the first match is the headline's category.
CATEGORIES = [
    ("🚨 Major", r"\bhalt(s|ed)?\b|bankrupt|chapter 11|resign|steps? down|ousted|layoffs?|job cuts|"
                 r"data breach|hack(ed|ers)?\b|outage|recall|stock split|delist|stock offering|"
                 r"share sale|dividend|buyback|repurchase"),
    ("💰 Earnings", r"\bearnings\b|\brevenues?\b|\bprofits?\b|\bEPS\b|quarterly (results|report|loss|sales)|"
                   r"\bQ[1-4]\b|fiscal (20\d\d|first|second|third|fourth)|net (income|loss)|"
                   r"\bsales (rise|fall|jump|drop|grow)"),
    ("🧭 Guidance", r"guidance|\boutlook\b|(raises|lowers|cuts|boosts|reaffirms)\b.{0,30}\bforecast|"
                   r"forecasts?\b.{0,30}\b(sales|revenue|profit)"),
    ("🤝 Deals", r"\bacquir|acquisition|merger|\bmerge\b|buyout|takeover|partner(s|ship|ing)?\b|teams? up|"
                r"joint venture|\bdeal\b|\bcontract\b|agreement|\binvest(s|ing|ment)?\b.{0,20}\bin\b|"
                r"takes?\b.{0,20}\bstake"),
    ("⚖️ Regulatory", r"antitrust|\bFTC\b|\bDOJ\b|\bSEC\b|regulat|lawsuit|\bsues?\b|\bsued\b|probe|"
                      r"investigat|\bban(s|ned)?\b|tariff|export (control|curb|restriction|license)|"
                      r"approv|\bFDA\b|\bFAA\b|\bfine[sd]?\b|\bcourt\b|ruling"),
    ("📊 Analyst", r"upgrade|downgrade|price target|initiat\w+ coverage|overweight|underweight|"
                  r"outperform|underperform|\b(buy|sell|hold|neutral) rating|analyst"),
    ("🆕 Product", r"\blaunch|unveil|introduc|\bdebut|announc\w+\b.{0,15}\bnew\b|rolls? out|reveals?\b"),
]
CATEGORIES = [(name, re.compile(rx, re.I)) for name, rx in CATEGORIES]

# Clickbait and automated "some fund bought shares" filler.
JUNK = re.compile(
    r"price prediction|should you (buy|sell)|is .{0,40}\ba (buy|sell)\b|stocks? to (buy|watch)|"
    r"better (stock|buy)|millionaire|if you('d| had) invested|short interest|"
    r"\b[\d,]{3,}\s+shares\b|\$[\d.]+ (million|billion|thousand) (stake|position|holdings)|"
    r"(stake|position|holdings) (in .{0,50})?(lowered|raised|boosted|trimmed|cut|increased|decreased) by",
    re.I,
)


# ---------------------------------------------------------------- basics
def load_config():
    return json.loads((HERE / "config.json").read_text(encoding="utf-8"))


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    tmp.replace(STATE_FILE)


def http(url, headers=None, data=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def esc(text):
    return html.escape(str(text), quote=True)


class Finnhub:
    """Free plan allows 60 calls a minute; we stay under it."""

    def __init__(self, key, per_minute=55):
        self.key, self.per_minute, self.calls = key, per_minute, deque()

    def get(self, path, **params):
        now = time.monotonic()
        while self.calls and now - self.calls[0] > 60:
            self.calls.popleft()
        if len(self.calls) >= self.per_minute:
            time.sleep(max(0, 61 - (now - self.calls[0])))
        self.calls.append(time.monotonic())
        time.sleep(0.05)
        url = f"https://finnhub.io/api/v1/{path}?{urllib.parse.urlencode(params)}"
        return json.loads(http(url, {"X-Finnhub-Token": self.key}))


class Telegram:
    def __init__(self, token, chat_id, dry_run=False):
        self.token, self.chat_id, self.dry_run = token, chat_id, dry_run

    def send(self, blocks):
        """Pack blocks into messages under Telegram's 4096-character limit."""
        messages, current = [], ""
        for block in blocks:
            candidate = f"{current}\n\n{block}" if current else block
            if len(candidate) > 4000 and current:
                messages.append(current)
                current = block
            else:
                current = candidate
        if current:
            messages.append(current)
        for text in messages:
            self._post(text)

    def _post(self, text):
        if self.dry_run:
            print(text + "\n" + "-" * 30)
            return
        body = json.dumps({"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                           "link_preview_options": {"is_disabled": True}}).encode()
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        for attempt in range(3):
            try:
                http(url, {"Content-Type": "application/json"}, body)
                time.sleep(1)
                return
            except urllib.error.HTTPError as err:
                if err.code == 429 and attempt < 2:
                    time.sleep(10)
                    continue
                raise RuntimeError(f"Telegram refused the message (HTTP {err.code})") from None


# ---------------------------------------------------------------- prices
def arrow(pct):
    return "▲" if pct > 0 else "▼" if pct < 0 else "•"


def pct_change(new, old):
    return (new - old) / old * 100 if old else 0.0


def get_quotes(fh, symbols, today, errors, any_day=False):
    """Return (quotes, missing). A quote counts only if it traded today."""
    quotes, missing = {}, []
    for sym in symbols:
        try:
            q = fh.get("quote", symbol=sym)
            fresh = any_day or datetime.fromtimestamp(q.get("t") or 0, NY).date() == today
            if q.get("c") and q.get("pc") and fresh:
                q["pct"] = pct_change(q["c"], q["pc"])
                quotes[sym] = q
            else:
                missing.append(sym)
        except Exception as err:
            missing.append(sym)
            errors.append(f"price {sym}: {err}")
            if getattr(err, "code", None) in (401, 403):
                break
    return quotes, missing


def breadth(quotes):
    up = sum(q["pct"] > 0 for q in quotes.values())
    down = sum(q["pct"] < 0 for q in quotes.values())
    return f"🟢 {up} up · 🔴 {down} down"


def index_line(index_quotes):
    return " · ".join(f"{s} {arrow(q['pct'])}{abs(q['pct']):.2f}%" for s, q in index_quotes.items())


def open_report(quotes):
    rows = [f"{'TICK':<5}{'PREV':>9}{'OPEN':>9}{'GAP%':>7}"]
    for sym, q in sorted(quotes.items(), key=lambda kv: -pct_change(kv[1]["o"], kv[1]["pc"])):
        rows.append(f"{sym:<5}{q['pc']:>9.2f}{q['o']:>9.2f}{pct_change(q['o'], q['pc']):>+7.2f}")
    return "<pre>" + "\n".join(rows) + "</pre>"


def hourly_report(quotes, last):
    rows = [f"{'TICK':<5}{'PRICE':>9}  {'DAY':<6} {'LAST':>6}"]
    for sym, q in sorted(quotes.items(), key=lambda kv: -kv[1]["pct"]):
        since = f"{pct_change(q['c'], last[sym]):+6.2f}" if last.get(sym) else "     -"
        rows.append(f"{sym:<5}{q['c']:>9.2f} {arrow(q['pct'])}{abs(q['pct']):5.2f}% {since}")
    return "<pre>" + "\n".join(rows) + "</pre>"


def close_report(quotes):
    rows = []
    for sym, q in sorted(quotes.items(), key=lambda kv: -kv[1]["pct"]):
        rows.append(f"{sym:<5}{q['c']:>9.2f} {arrow(q['pct'])}{abs(q['pct']):.2f}%")
        rows.append(f"  O {q['o']:.2f} H {q['h']:.2f} L {q['l']:.2f}")
    return "<pre>" + "\n".join(rows) + "</pre>"


# ---------------------------------------------------------------- news
def title_tokens(title):
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 2}


def title_key(title):
    return hashlib.sha1(" ".join(sorted(title_tokens(title))).encode()).hexdigest()[:16]


def similar(a, b):
    return bool(a and b) and len(a & b) / len(a | b) >= 0.6


def mentions(title, names):
    for name in names:
        flags = 0 if name.isupper() else re.I
        if re.search(rf"(?<![A-Za-z]){re.escape(name)}(?![A-Za-z])", title, flags):
            return True
    return False


def categorize(title):
    for rank, (label, rx) in enumerate(CATEGORIES):
        if rx.search(title):
            return rank, label
    return None


def google_news(query, limit=30):
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": f"{query} when:1d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
    items = []
    for node in ET.fromstring(http(url)).findall(".//item")[:limit]:
        title = (node.findtext("title") or "").strip()
        source = (node.findtext("source") or "").strip()
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3]
        try:
            ts = parsedate_to_datetime(node.findtext("pubDate")).timestamp()
        except (TypeError, ValueError):
            ts = 0
        items.append({"title": title, "source": source, "url": node.findtext("link") or "", "ts": ts})
    return items


def finnhub_news(fh, sym, today):
    raw = fh.get("company-news", symbol=sym, **{"from": str(today - timedelta(days=1)), "to": str(today)})
    return [{"title": (n.get("headline") or "").strip(), "source": n.get("source", ""),
             "url": n.get("url", ""), "ts": n.get("datetime", 0)} for n in raw]


def link(item):
    return f'<a href="{esc(item["url"])}">{esc(item["title"])}</a> <i>{esc(item["source"])}</i>'


def company_news(cfg, state, fh, now, today, errors):
    """Pick new, relevant headlines. Returns (blocks, function that marks them sent)."""
    companies = [c for c in cfg["watchlist"] if c.get("news", True)]
    # Google News is asked about a rotating slice so it does not rate-limit us.
    start = state.get("google_pointer", 0) % len(companies)
    count = min(cfg["google_news_companies_per_run"], len(companies))
    google_now = {companies[(start + i) % len(companies)]["symbol"] for i in range(count)}
    state["google_pointer"] = (start + count) % len(companies)

    cutoff = now.timestamp() - cfg["news_lookback_hours"] * 3600
    seen = state.setdefault("seen", {})
    recent = [set(t) for _, t in state.setdefault("titles", [])]
    blocked = {s.lower() for s in cfg["blocked_news_sources"]}
    found, google_failures = [], 0

    for company in companies:
        sym, names = company["symbol"], company["names"]
        items = []
        try:
            items += finnhub_news(fh, sym, today)
        except Exception as err:
            errors.append(f"news {sym}: {err}")
        if sym in google_now and google_failures < 3:
            try:
                items += google_news(f'"{names[0]}" stock')
            except Exception as err:
                google_failures += 1
                errors.append(f"Google News: {err}")
        for item in items:
            title = item["title"]
            if (not title or not item["url"] or item["ts"] < cutoff
                    or item["source"].lower() in blocked or JUNK.search(title)
                    or not mentions(title, names) or title_key(title) in seen):
                continue
            category = categorize(title)
            if category:
                found.append((category[0], -item["ts"], sym, category[1], item))

    chosen, per_company, skipped, keys, tokens_new = [], {}, 0, [], []
    for _, _, sym, label, item in sorted(found, key=lambda f: f[:3]):
        tokens = title_tokens(item["title"])
        if any(similar(tokens, other) for other in recent + tokens_new):
            continue
        keys.append(title_key(item["title"]))
        tokens_new.append(tokens)
        if per_company.get(sym, 0) >= cfg["news_max_per_company"] or len(chosen) >= cfg["news_max_per_run"]:
            skipped += 1
            continue
        per_company[sym] = per_company.get(sym, 0) + 1
        chosen.append(f"<b>{sym}</b> · {label}\n{link(item)}")

    def mark_sent():
        for key in keys:
            seen[key] = int(now.timestamp())
        state["titles"] += [[int(now.timestamp()), sorted(t)] for t in tokens_new]

    if not chosen:
        return [], mark_sent
    blocks = ["📰 <b>News on your stocks</b>"] + chosen
    if skipped:
        blocks.append(f"<i>+{skipped} lower-priority headlines skipped</i>")
    return blocks, mark_sent


# ---------------------------------------------------------------- calendar
def upcoming_events(cfg, today):
    found = []
    for key, event in cfg["economic_events"].items():
        for d in event["dates"]:
            if date.fromisoformat(d) >= today:
                found.append((date.fromisoformat(d), event["time_et"], key, event))
    return sorted(found, key=lambda e: e[:3])


def event_datetime(day, time_et):
    hour, minute = map(int, time_et.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=NY)


def clock(moment, tz):
    return moment.astimezone(tz).strftime("%I:%M %p").lstrip("0")


def money(value):
    if value is None:
        return "?"
    if abs(value) >= 1e9:
        return f"${value / 1e9:.2f}B"
    return f"${value / 1e6:.0f}M"


def watchlist_earnings(cfg, fh, start, end):
    symbols = {c["symbol"] for c in cfg["watchlist"]}
    data = fh.get("calendar/earnings", **{"from": str(start), "to": str(end)})
    rows = [r for r in data.get("earningsCalendar") or [] if r.get("symbol") in symbols]
    return sorted(rows, key=lambda r: (r.get("date", ""), r.get("symbol", "")))


def earnings_result(row):
    lines = [f"📣 <b>{row['symbol']} reported earnings</b>"]
    for label, actual, estimate, fmt in (
            ("EPS", "epsActual", "epsEstimate", lambda v: "?" if v is None else f"{v:.2f}"),
            ("Revenue", "revenueActual", "revenueEstimate", money)):
        a, e = row.get(actual), row.get(estimate)
        if a is None:
            continue
        verdict = "" if e is None else " ✅ beat" if a > e else " ❌ miss" if a < e else " in line"
        lines.append(f"{label}: {fmt(a)} vs {fmt(e)} expected{verdict}")
    return "\n".join(lines)


def morning_brief(cfg, fh, now, today, trading, tz, errors):
    close = "13:00" if str(today) in cfg["early_closes"] else "16:00"
    blocks = [f"☀️ <b>Morning briefing — {today.strftime('%a %b %d')}</b>"]
    if trading:
        blocks.append(f"Market open {clock(event_datetime(today, '09:30'), tz)} – "
                      f"{clock(event_datetime(today, close), tz)}")
    else:
        blocks.append("Market is closed today (holiday).")

    events = upcoming_events(cfg, today)
    if events:
        lines = ["🗓 <b>Economic reports ahead</b>"]
        for day, time_et, _, event in events[:5]:
            away = (day - today).days
            when = "⚠️ TODAY" if away == 0 else "tomorrow" if away == 1 else f"in {away} days"
            lines.append(f"{day.strftime('%b %d')} {clock(event_datetime(day, time_et), tz)} — "
                         f"{event['label']} ({when})")
        blocks.append("\n".join(lines))
    if len(events) < 6:
        blocks.append("⚠️ The report calendar is running out. Add next year's dates to config.json.")

    try:
        rows = [r for r in watchlist_earnings(cfg, fh, today, today + timedelta(days=7))
                if r.get("epsActual") is None]
        timing = {"bmo": "before open", "amc": "after close", "dmh": "during market"}
        lines = ["💼 <b>Earnings in the next 7 days</b>"] + [
            f"{date.fromisoformat(r['date']).strftime('%a %b %d')} — <b>{r['symbol']}</b> "
            f"{timing.get(r.get('hour'), '')}" for r in rows]
        blocks.append("\n".join(lines if rows else lines + ["None scheduled for your list."]))
    except Exception as err:
        errors.append(f"earnings calendar: {err}")

    industry = []
    for topic in cfg["industry_topics"]:
        try:
            for item in google_news(topic):
                if not JUNK.search(item["title"]) and categorize(item["title"]):
                    industry.append(f"• {link(item)}")
                    break
        except Exception as err:
            errors.append(f"Google News: {err}")
    if industry:
        blocks.append("\n".join(["🏭 <b>Industry</b>"] + industry))
    return blocks


# ---------------------------------------------------------------- X / Twitter (optional, paid)
def x_posts(cfg, state, token, now, today):
    used = state.get("x_used", {}).get(str(today), 0)
    remaining = cfg["x_daily_post_limit"] - used
    if remaining < 10 or not cfg["x_accounts"]:
        return [], lambda: None
    query = "(" + " OR ".join(f"from:{a}" for a in cfg["x_accounts"]) + ") -is:retweet -is:reply"
    params = {"query": query, "max_results": 10, "tweet.fields": "author_id",
              "expansions": "author_id", "user.fields": "username"}
    # Recent search only reaches back 7 days, so drop an old bookmark.
    if state.get("x_since_id") and now.timestamp() - state.get("x_since_ts", 0) < 6 * 86400:
        params["since_id"] = state["x_since_id"]
    data = json.loads(http("https://api.x.com/2/tweets/search/recent?" + urllib.parse.urlencode(params),
                           {"Authorization": f"Bearer {token}"}))
    posts = data.get("data") or []
    users = {u["id"]: u["username"] for u in data.get("includes", {}).get("users", [])}
    # Posts are billed when read, so count them now whether or not sending works.
    state["x_used"] = {str(today): used + len(posts)}

    blocks = []
    for post in posts:
        user = users.get(post.get("author_id"), "unknown")
        text = post.get("text", "")
        url = f"https://x.com/{user}/status/{post['id']}"
        blocks.append(f'<b>@{esc(user)}</b>: {esc(text[:280])} <a href="{url}">open</a>')

    def mark_sent():
        if data.get("meta", {}).get("newest_id"):
            state["x_since_id"] = data["meta"]["newest_id"]
            state["x_since_ts"] = int(now.timestamp())

    return (["🐦 <b>From X</b>"] + blocks if blocks else []), mark_sent


# ---------------------------------------------------------------- one run
def prune(state, now):
    old = now.timestamp() - 4 * 86400
    state["seen"] = {k: v for k, v in state.get("seen", {}).items() if v > old}
    state["titles"] = [t for t in state.get("titles", []) if t[0] > now.timestamp() - 2 * 86400][-400:]
    for key in ("sent", "moves"):
        state[key] = {d: v for d, v in state.get(key, {}).items() if d >= str((now - timedelta(days=10)).date())}
    state["reported"] = {k: v for k, v in state.get("reported", {}).items() if v > now.timestamp() - 30 * 86400}


def run_once(cfg, state, fh, tg, now=None, x_token=None):
    now = (now or datetime.now(NY)).astimezone(NY)
    tz = ZoneInfo(cfg["timezone"])
    today = now.date()
    day = str(today)
    minute = now.hour * 60 + now.minute
    weekday = today.weekday() < 5
    holidays = set(cfg["market_holidays"])
    trading = weekday and day not in holidays
    close_minute = 13 * 60 if day in cfg["early_closes"] else 16 * 60
    errors = []
    prune(state, now)
    sent = state["sent"].setdefault(day, [])
    symbols = [c["symbol"] for c in cfg["watchlist"]]

    def deliver(label, job):
        """One failing feature must not stop the others."""
        try:
            job()
        except Exception as err:
            errors.append(f"{label}: {err}")

    def brief():
        tg.send(morning_brief(cfg, fh, now, today, trading, tz, errors))
        sent.append("brief")

    if weekday and "brief" not in sent and now.astimezone(tz).hour >= 5:
        deliver("briefing", brief)

    def prices():
        market_open = 9 * 60 + 31 <= minute < close_minute
        closing = close_minute + 5 <= minute < 20 * 60 and "close" not in sent
        if not (trading and (market_open or closing)):
            return
        quotes, missing = get_quotes(fh, symbols, today, errors)
        if not quotes:
            return
        note = f"\n<i>No price today for: {', '.join(missing)}</i>" if missing else ""
        monday = str(today - timedelta(days=today.weekday()))
        week = state.get("week", {})
        if week.get("monday") != monday:
            week = state["week"] = {"monday": monday, "since": day, "base": {}}
        for sym, q in quotes.items():
            week["base"].setdefault(sym, q["pc"])

        hour_slot = f"h{now.hour}"
        want_open = market_open and "open" not in sent
        want_hour = market_open and minute >= 10 * 60 and hour_slot not in sent
        if want_open or want_hour or closing:
            idx, _ = get_quotes(fh, cfg["market_index"], today, errors)
            stamp = clock(now, tz)

        if want_open:
            tg.send([f"🔔 <b>Market open</b> · {stamp}\n{index_line(idx)}\n{breadth(quotes)}",
                     open_report(quotes) + note])
            sent.append("open")
        if want_hour:
            tg.send([f"⏰ <b>Hourly update</b> · {stamp}\n{index_line(idx)}\n{breadth(quotes)}",
                     hourly_report(quotes, state.get("last", {}).get(day, {})) + note])
            sent.append(hour_slot)
        if want_open or want_hour:
            state["last"] = {day: {s: q["c"] for s, q in quotes.items()}}
        if closing:
            tg.send([f"🏁 <b>Market close</b> · {today.strftime('%a %b %d')}\n{index_line(idx)}\n"
                     f"{breadth(quotes)}", close_report(quotes) + note])
            sent.append("close")

        # Big-move alerts: once per 5% level per direction per day.
        step = cfg["big_move_step_pct"]
        levels = state["moves"].setdefault(day, {})
        alerts, new_levels = [], {}
        for sym, q in quotes.items():
            level = int(abs(q["pct"]) // step) * step
            key = sym + ("+" if q["pct"] > 0 else "-")
            if market_open and level >= step and level > levels.get(key, 0):
                word = "up" if q["pct"] > 0 else "down"
                alerts.append(f"{'🚀' if q['pct'] > 0 else '🔻'} <b>{sym}</b> {word} "
                              f"{abs(q['pct']):.1f}% today at ${q['c']:.2f}")
                new_levels[key] = level
        if alerts:
            tg.send(["⚡ <b>Big move</b>"] + alerts)
            levels.update(new_levels)

        # Weekly recap after the last close of the week.
        later_days = [today + timedelta(days=i) for i in range(1, 5 - today.weekday())]
        if closing and all(str(d) in holidays for d in later_days):
            moves = {s: pct_change(q["c"], week["base"][s]) for s, q in quotes.items()}
            rows = [f"{s:<5} {arrow(p)}{abs(p):6.2f}%" for s, p in sorted(moves.items(), key=lambda kv: -kv[1])]
            tg.send([f"📅 <b>Week in review</b> (from {week['since']})", "<pre>" + "\n".join(rows) + "</pre>"])

    deliver("prices", prices)

    # Economic reports: headlines 10+ minutes after each release.
    for event_day, time_et, key, event in upcoming_events(cfg, today):
        if event_day != today:
            break
        tag = f"event-{key}"
        if tag not in sent and now >= event_datetime(today, time_et) + timedelta(minutes=10):
            def follow_up(event=event, tag=tag):
                items = [i for i in google_news(event["search"]) if i["ts"] >= event_datetime(today, event["time_et"]).timestamp()]
                if not items:
                    return  # nothing published yet, try again next run
                tg.send([f"🏛 <b>{event['label']}: first headlines</b>"] + [f"• {link(i)}" for i in items[:4]])
                sent.append(tag)
            deliver(key, follow_up)

    def earnings():
        for row in watchlist_earnings(cfg, fh, today - timedelta(days=1), today):
            key = f"{row['symbol']}-{row.get('date')}"
            if row.get("epsActual") is not None and key not in state["reported"]:
                tg.send([earnings_result(row)])
                state["reported"][key] = int(now.timestamp())

    deliver("earnings", earnings)

    def news():
        blocks, mark_sent = company_news(cfg, state, fh, now, today, errors)
        if blocks:
            tg.send(blocks)
        mark_sent()

    deliver("news", news)

    if x_token:
        def from_x():
            blocks, mark_sent = x_posts(cfg, state, x_token, now, today)
            if blocks:
                tg.send(blocks)
            mark_sent()

        deliver("X", from_x)

    if errors:
        print("Problems:\n" + "\n".join(errors), file=sys.stderr)
        if "warned" not in sent:
            deliver("warning", lambda: (tg.send(
                ["⚠️ <b>Bot had trouble (reported once a day)</b>\n" + esc("\n".join(errors[:4]))]),
                sent.append("warned")))
    return errors


def self_test(cfg, fh, tg):
    today = datetime.now(NY).date()
    errors = []
    symbols = [c["symbol"] for c in cfg["watchlist"]]
    quotes, missing = get_quotes(fh, symbols, today, errors, any_day=True)
    lines = ["✅ <b>Your stock bot is connected</b>", f"Prices working: {len(quotes)}/{len(symbols)}"]
    if missing:
        lines.append("No price for: " + ", ".join(missing))
    for label, job in (("Company news", lambda: finnhub_news(fh, "AAPL", today)),
                       ("Google News", lambda: google_news('"Nvidia" stock')),
                       ("Earnings calendar", lambda: watchlist_earnings(cfg, fh, today, today + timedelta(days=30)))):
        try:
            job()
            lines.append(f"{label}: OK")
        except Exception as err:
            lines.append(f"{label}: FAILED ({esc(err)})")
    if errors:
        lines.append(esc("\n".join(errors[:3])))
    blocks = ["\n".join(lines)]
    if quotes:
        blocks.append("Latest prices:\n" + hourly_report(quotes, {}))
    tg.send(blocks)


def main():
    dry_run = "--dry-run" in sys.argv
    env = {k: os.environ.get(k, "").strip() for k in
           ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "FINNHUB_API_KEY", "X_BEARER_TOKEN")}
    needed = ["FINNHUB_API_KEY"] + ([] if dry_run else ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"])
    absent = [k for k in needed if not env[k]]
    if absent:
        sys.exit("Missing secret(s): " + ", ".join(absent))

    cfg = load_config()
    fh = Finnhub(env["FINNHUB_API_KEY"])
    tg = Telegram(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"], dry_run)
    if "--test" in sys.argv:
        self_test(cfg, fh, tg)
        return

    def tick():
        state = load_state()
        try:
            run_once(cfg, state, fh, tg, x_token=env["X_BEARER_TOKEN"])
        finally:
            if not dry_run:
                save_state(state)

    if "--loop" not in sys.argv:
        tick()
        return
    while True:
        if 5 <= datetime.now(ZoneInfo(cfg["timezone"])).hour <= 20:
            try:
                tick()
            except Exception as err:
                print(f"run failed: {err}", file=sys.stderr)
        # Wake at :06, :21, :36 and :51.
        now = time.time()
        time.sleep(900 - ((now - 360) % 900))


if __name__ == "__main__":
    main()
