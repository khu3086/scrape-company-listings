"""Recently funded startups (pre-seed to Series C), for reaching out to founders.

Sources, all free:
  - Google News RSS searches for "raises ... seed / Series A ..." (US and India editions)
  - TechCrunch, Crunchbase News, Inc42 and Entrackr RSS feeds
  - SEC Form D filings (US companies must file within 15 days of selling shares).
    They list founders / officers by name, but SEC only serves requests whose
    User-Agent carries a contact email, so this source is on only when the
    SEC_CONTACT_EMAIL environment variable (a GitHub secret in CI) is set.

Each round gets: company, round (or a guess from the amount for Form D), amount in
USD, date, headline + link, India flag, founders (Form D), whether the company is
already on the watch list, and a job board found by probing Ashby / Greenhouse /
Lever. A probed board can belong to a different company with the same name, so
it is shown as a lead, never added to companies.yaml automatically.

Google News sometimes gives an old article a new date, and headlines don't always say what
the company does or which round it was. So every new round is looked up by company name
first (LookUps): one already reported weeks earlier gets that date (or is dropped if it is
over 90 days old), one that another outlet also reports is marked confirmed, and the other headlines fill in the missing details.

State lives in funding.json (committed by CI): rounds from the last 90 days, rounds
rejected by that check, the Form D filings already read, and board probes. scrape.py emails
rounds that are new since the last run; board.py shows them all in a "Funded" tab.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "funding.json")
KEEP_DAYS = 90
TIMEOUT = 30
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

ROUNDS = ("pre-seed", "seed", "series a", "series b", "series c")
UNNAMED = "unnamed"  # a raise whose coverage never says which round it was
ROUND_LABEL = {UNNAMED: "Round not named", "pre-seed": "Pre-seed", "seed": "Seed", "series a": "Series A",
               "series b": "Series B", "series c": "Series C"}


def _gnews(q, india=False):
    loc = "hl=en-IN&gl=IN&ceid=IN:en" if india else "hl=en-US&gl=US&ceid=US:en"
    return f"https://news.google.com/rss/search?q={urllib.parse.quote(q)}+when:7d&{loc}"


# (url, india edition?)
FEEDS = [(_gnews(f'"raises" "{r}"', india), india)
         for r in ("pre-seed", "seed round", "seed funding", "Series A", "Series B", "Series C")
         for india in (False, True)] + [
    # Raises that don't name the round ("Rox raises $100M at $1.3B valuation").
    (_gnews("intitle:raises (startup OR AI OR platform) million"), False),
    (_gnews("intitle:raises AI valuation"), False),
    (_gnews("intitle:raises cybersecurity million"), False),
    (_gnews("intitle:raises crore startup", True), True),
    ("https://techcrunch.com/feed/", False),
    ("https://news.crunchbase.com/feed/", False),
    ("https://inc42.com/feed/", True),
    ("https://entrackr.com/rss", True),
]

VERB = r"(?:raises|raised|secures|secured|bags|bagged|lands|landed|closes|closed|nets|snags|gets|grabs|picks up|scores)"
ROUND_RE = re.compile(r"\b(pre[- ]?seed|seed|series [a-e])\b", re.I)
AMOUNT_RE = re.compile(
    r"(?P<cur>[$€£₹]|rs\.?\s?|inr\s?|usd\s?)\s?(?P<num>\d[\d,]*(?:\.\d+)?)\s?"
    r"(?P<unit>billion|bn|b\b|million|mn|mln|m\b|crore|cr\b|lakh|k\b)?", re.I)
# Words that mark the end of a descriptor before the company name:
# "Agentic AI regulatory startup Reversa raises ..." -> "Reversa".
DESCRIPTOR_RE = re.compile(r"^.*\b(startup|start-up|company|firm|platform|maker|provider|unicorn|"
                           r"developer|specialist|creator|issuer|player|venture|app|co\.|protocol|spinout|spin-off|"
                           r"lab|network|marketplace|tool|solution|brand)\s+", re.I)
PREFIX_RE = re.compile(r"^(exclusive|first look|funding|breaking|scoop|report|news|watch)\s*[:|-]\s*", re.I)
TECH_RE = re.compile(r"\b(ai|a\.i\.|agents?|agentic|llms?|genai|software|saas|developer|devtools?|data|cloud|"
                     r"security|cyber|fintech|api|robot\w*|ml|machine learning|automation|infra\w*|platform|"
                     r"compute|gpu|chips?|semiconductor|analytics|observability|database|search|voice|"
                     r"coding|code|open[- ]source|model|inference|quantum|web3|crypto|blockchain|edtech|"
                     r"healthtech|insurtech|legaltech|proptech|deeptech|tech|defen[cs]e|drones?|satellites?|"
                     r"spacecraft|photonics?|autonomous|cryptography)\b", re.I)
NOT_STARTUP_RE = re.compile(r"\b(fund (i{1,3}|iv|v|\d)|launches .*fund|first close|corpus|vc firm|venture fund|"
                            r"debt fund|ipo|acquires|acquired|merger)\b", re.I)
# "raises" that isn't a startup round, for headlines that don't name one.
NOT_ROUND_RE = re.compile(r"\b(price target|stock|shares?|bonds?|rights issue|spending|refinanc\w*|preferred|spac|"
                          r"offering|guidance|quarterly|lease|loan|debt|credit facility|private placement|concerns?|"
                          r"fund|funds|etf|nasdaq|nyse|recap|charity|campaign|gst|penalty|tax demand|subsidiary|unit|grants?|bank of|wrap|weekly|biggest)\b", re.I)
# Clearer tech words, for judging a company by other headlines about it ("platform" or
# "tech" alone would let in an ice cream brand's distribution network).
CLEAR_TECH_RE = re.compile(r"\b(ai|agents?|agentic|llms?|genai|software|saas|cloud|cyber\w*|fintech|robot\w*|"
                           r"machine learning|gpus?|semiconductors?|wafers?|quantum|developers?|blockchain|crypto|"
                           r"stablecoins?|defen[cs]e|drones?|satellites?|data (?:platform|infra\w*|security))\b", re.I)
TECH_NAME_RE = re.compile(r"\b(ai|labs|robotics|semiconductors?|quantum|software|cyber\w*)$|\.ai$|silicon$", re.I)
LATE_RE = re.compile(r"\bseries [d-k]\b|\bpre-ipo\b", re.I)
FUNDED_RE = re.compile(r"\b(rais\w+|secur(?:es|ed)|funding|financing|lands|closes|bags|nets|series [a-k]|seed)\b", re.I)
UNNAMED_MAX_M = 150    # a bigger raise with no round named is almost always past Series C
OLD_GAP_DAYS = 14      # coverage this much older than the article means the article is re-dated
LOOKUPS_PER_RUN = 15   # searches (6 companies each); Google News refuses after a few dozen
# Outlets whose old articles Google News is known to re-date: need another outlet to back them up.
REDATED_SOURCES = {"the robot report"}
INDIA_RE = re.compile(r"\b(india|indian|bengaluru|bangalore|mumbai|delhi|gurugram|gurgaon|noida|hyderabad|pune|"
                      r"chennai|kolkata|ahmedabad|crore|lakh|inc42|entrackr|yourstory|economic times|"
                      r"moneycontrol|business standard|livemint|mint|vccircle|the hindu)\b|₹|\brs\.?\s?\d", re.I)

USD_PER = {"$": 1.0, "usd": 1.0, "€": 1.08, "£": 1.27, "₹": 1 / 84, "rs": 1 / 84, "inr": 1 / 84}


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _get(url, **kw):
    r = requests.get(url, headers={"User-Agent": UA, **kw.pop("headers", {})}, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


# --- parsing headlines ------------------------------------------------------
def amount_usd_m(text):
    """'$11 million' -> 11.0, '₹300 Cr' -> 3.57, '€750k' -> 0.81 (USD millions), or None."""
    for m in AMOUNT_RE.finditer(text or ""):
        cur = m.group("cur").lower().strip().rstrip(".").strip()
        cur = "rs" if cur.startswith("rs") else cur
        try:
            n = float(m.group("num").replace(",", ""))
        except ValueError:
            continue
        unit = (m.group("unit") or "").lower()
        if unit in ("crore", "cr"):
            n *= 10           # 1 crore = 10 million
        elif unit == "lakh":
            n *= 0.1
        elif unit in ("billion", "bn", "b"):
            n *= 1000
        elif unit == "k":
            n /= 1000
        elif unit in ("million", "mn", "mln", "m"):
            pass
        elif n >= 10_000:     # a bare "$500,000"
            n /= 1_000_000
        else:
            continue
        return round(n * USD_PER.get(cur, 1.0), 2)  # n is in millions of the local currency
    return None


PLACE = (r"(?:UAE|US|UK|EU|Saudi|Indian|Israeli|Egyptian|Turkish|Serbian|Canadian|Chinese|Japanese|Korean|German|"
         r"French|British|Irish|Finnish|Swedish|Dutch|Spanish|Italian|Polish|Brazilian|Mexican|Nigerian|Kenyan|"
         r"Moroccan|Pakistani|Singaporean|Australian|American|European|African|Swiss|Danish|Norwegian|Estonian)")


def company_from_title(title):
    """'Agentic AI regulatory startup Reversa raises €750k in pre-seed' -> 'Reversa'."""
    t = PREFIX_RE.sub("", title.strip())
    m = re.search(rf"^(?P<co>.+?)\s+(?:has\s+|have\s+)?{VERB}\b", t, re.I)
    if not m:
        return ""
    co = m.group("co").strip(" ,:;-'\"‘’“”")
    # "Personal AI Agent 'Pickle", "“Defense AI” Newtype Industries", "Top News Today: SynSense"
    co = re.sub(r"^.*[”\"]\s+(?=[A-Z0-9])|^.*[‘'][^’']+['’]\s+(?=[A-Z])|^.*\s[‘'“\"](?=[A-Z])|^.*\b(?:news|today|exclusive|security|business):\s+", "", co, flags=re.I)
    left, comma, right = co.partition(", ")
    if comma and (DESCRIPTOR_RE.search(right) or re.match(r"(backed|built|founded|led) by\b|after\b|following\b", left, re.I)):
        co = right  # "Four months after founding, Israeli cyber startup Kora"
    co = re.sub(r"[«»]", "", co)
    co = re.sub(r",.*$|\s+(?:pre-)?series [a-k]$", "", co, flags=re.I)  # "Vuon, founded by ...", "Crux Series C"
    co = DESCRIPTOR_RE.sub("", co)
    # "Sebastian Thrun's Dulo", "Egypt's Chipverse" -> the name after the possessive
    if re.search(r"['’]s\s+\S", co):
        co = re.split(r"['’]s\s+", co)[-1]
    co = re.sub(r"^(the|how|why|india'?s|us-based|uk-based|[a-z]+-based)\s+", "", co, flags=re.I)
    # "Nvidia-backed Genesis AI", "Fintech Payhawk", "YC-backed Foo" -> the company itself
    co = re.sub(r"^(?:.*-(backed|founded|led|owned|chaired|inspired|featured)\s+)+", "", co, flags=re.I)
    # "UAE Fintech Byzanlink", "Jaipur healthtech Zoomedo", "Serbian Petrichor AI"
    co = re.sub(rf"^(?:{PLACE}|[A-Z]\w+(?=\s+\w+tech\s))\s+(?=\S)", "", co)
    co = re.sub(r"^(?:[A-Z]?[a-z]+\s+)?(?:[a-z]+tech|[a-z]+maker|ai|edge)\s+(?=[A-Z0-9]|[a-z]+[A-Z])", "", co)
    co = re.sub(r"^(fintech|edtech|healthtech|insurtech|proptech|agritech|agtech|deeptech|cleantech|climate ?tech|"
                r"legaltech|saas|b2b|d2c|ai|gen ?ai|crypto|web3|robotics|quantum|biotech|defen[cs]e ?tech|"
                r"cybersecurity|logistics|ev|spacetech|healthcare|insurance|payments?|adtech)\s+(?=[A-Z0-9])", "", co, flags=re.I)
    co = re.sub(r"['’]s$", "", co).strip(" ,:;-")
    words = co.split()
    if not words or len(words) > 5 or not re.match(r"[A-Z0-9]|[a-z]+[A-Z]", words[0]):
        return ""
    if re.match(r"(built|backed|founded|led) by\b", co, re.I):
        return ""
    if re.search(r"\b(startup|start-up|company|firm|platform|maker|provider|unicorn|startups|founders?|it|this|"
                 r"report|sources?)$", co, re.I):
        return ""  # "Israeli startup raises ...": no name in the headline
    return co


def round_of(text):
    m = ROUND_RE.search(text or "")
    if not m:
        return ""
    r = re.sub(r"pre[- ]?seed", "pre-seed", m.group(1).lower())
    return r if r in ROUNDS else ""


def parse_feed(xml, india_edition):
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
        def tag(name):
            m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", item, re.S)
            v = m.group(1) if m else ""
            v = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", v.strip(), flags=re.S)
            return html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(v))).strip()
        title, link, desc = tag("title"), tag("link"), tag("description")
        source = tag("source")
        if " - " in title and not source:
            source = title.rsplit(" - ", 1)[1]
        headline = re.sub(r"\s+-\s+[^-]{2,60}$", "", title) if "news.google.com" in link else title
        rnd = round_of(headline) or round_of(desc[:300])
        if NOT_STARTUP_RE.search(headline):
            continue
        if not rnd:
            # No round named: only a plain "X raises $100M ..." about something that isn't clearly
            # a late-stage round, a fund, a bond, a share sale, ...
            amt = amount_usd_m(headline)
            if (not amt or not 0.1 <= amt <= UNNAMED_MAX_M or LATE_RE.search(f"{headline} {desc[:300]}")
                    or NOT_ROUND_RE.search(headline)
                    or not re.search(rf"\b{VERB}\s+(?:about |over |more than |nearly |another |additional )?"
                                     r"(?:[A-Z]{0,3}[$€£₹]|rs\b|inr|usd)", headline, re.I)):
                continue
            rnd = UNNAMED
        co = company_from_title(headline)
        if not co:
            continue
        text = f"{headline} {desc[:400]}"
        try:
            date = email.utils.parsedate_to_datetime(tag("pubDate")).date().isoformat()
        except (TypeError, ValueError):
            date = dt.date.today().isoformat()
        out.append({
            "company": co, "round": rnd, "amount_m": amount_usd_m(headline) or amount_usd_m(desc[:300]),
            "date": date, "headline": headline, "url": link, "source": source,
            "india": bool(INDIA_RE.search(f"{text} {source}")) or (india_edition and "₹" in text),
            "tech": bool(TECH_RE.search(text) or TECH_NAME_RE.search(co)),
        })
    return out


def from_news():
    def one(feed):
        url, india = feed
        try:
            return parse_feed(_get(url).text, india)
        except requests.RequestException as e:
            print(f"[funding] feed failed ({url[:70]}): {e}", file=sys.stderr)
            return []
    with ThreadPoolExecutor(max_workers=8) as pool:
        return [r for batch in pool.map(one, FEEDS) for r in batch]


# --- SEC Form D -------------------------------------------------------------
SEC_TECH = {"Other Technology", "Computers", "Telecommunications"}


def round_from_amount(m):
    """Form D doesn't name the round; guess it from the amount raised (USD millions)."""
    if m is None:
        return ""
    return "seed" if m < 3 else "series a" if m < 20 else "series b" if m < 60 else "series c" if m < 150 else ""


def from_form_d(seen_filings, days=7):
    """Tech startups that filed a Form D in the last `days` days. Returns (rounds, filings read)."""
    contact = os.environ.get("SEC_CONTACT_EMAIL", "").strip()
    if not contact:
        return [], []
    headers = {"User-Agent": f"scrape-company-listings job watcher {contact}"}
    filings, filed_on = [], {}
    today = dt.date.today()
    for back in range(days):
        d = today - dt.timedelta(days=back)
        if d.weekday() >= 5:
            continue
        q = (d.month - 1) // 3 + 1
        url = f"https://www.sec.gov/Archives/edgar/daily-index/{d.year}/QTR{q}/form.{d:%Y%m%d}.idx"
        try:
            r = requests.get(url, headers=headers, timeout=TIMEOUT)
        except requests.RequestException:
            continue
        if r.status_code != 200:
            continue
        for line in r.text.splitlines():
            if line.startswith("D ") and not line.startswith("D/A"):
                path = line.split()[-1]
                if path not in seen_filings:
                    filings.append(path)
                    filed_on[path] = d.isoformat()
        time.sleep(0.2)

    def read(path):
        cik = path.split("/")[2]
        acc = os.path.basename(path)[:-4].replace("-", "")
        try:
            time.sleep(0.3)  # SEC asks for at most 10 requests a second
            r = requests.get(f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/primary_doc.xml",
                             headers=headers, timeout=TIMEOUT)
            return path, (r.text if r.status_code == 200 else None)
        except requests.RequestException:
            return path, None

    rounds, done = [], []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for path, xml in pool.map(read, filings[:1500]):
            if xml is None:
                continue
            done.append(path)
            g = lambda t: (re.search(rf"<{t}>(.*?)</{t}>", xml, re.S) or [None, ""])[1].strip()
            industry = g("industryGroupType")
            if industry not in SEC_TECH or "<isAmendment>true" in xml:
                continue
            year = re.search(r"<yearOfInc>.*?<value>(\d{4})</value>", xml, re.S)
            if g("entityType") != "Corporation" or (year and int(year.group(1)) < 2015):
                continue
            try:
                sold = float(g("totalAmountSold") or 0) / 1e6
            except ValueError:
                sold = 0
            if not 0.25 <= sold <= 150:
                continue
            people = []
            for p in re.findall(r"<relatedPersonInfo>(.*?)</relatedPersonInfo>", xml, re.S):
                first = (re.search(r"<firstName>(.*?)</firstName>", p) or [None, ""])[1]
                last = (re.search(r"<lastName>(.*?)</lastName>", p) or [None, ""])[1]
                rel = re.findall(r"<relationship>(.*?)</relationship>", p)
                if "Executive Officer" in rel and first and first != "*":
                    people.append(html.unescape(f"{first} {last}".strip()))
            name = html.unescape(g("entityName"))
            name = re.sub(r",?\s+(inc|corp|corporation|co|ltd|llc|technologies inc)\.?$", "", name, flags=re.I)
            filed = re.search(r"/(\d{10})-(\d{2})-", path)
            rounds.append({
                "company": name.title() if name.isupper() else name, "round": round_from_amount(sold),
                "round_guessed": True, "amount_m": round(sold, 2), "date": filed_on.get(path, today.isoformat()),
                "headline": f"Form D: sold ${sold:.1f}M ({industry}), {g('city').title()}, {g('stateOrCountry')}",
                "url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={path.split('/')[2]}&type=D",
                "source": "SEC Form D", "india": False, "tech": True, "founders": people[:4],
            })
    return [r for r in rounds if r["round"]], done


# --- checking a round against other coverage ----------------------------------
def same_amount(a, b):
    return bool(a and b) and abs(a - b) <= 0.12 * max(a, b)


def _days(a, b):
    return abs((dt.date.fromisoformat(a) - dt.date.fromisoformat(b)).days)


def _google_titles(query):
    """[(date, headline, outlet)] for a Google News search."""
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"
    out = []
    for item in re.findall(r"<item>(.*?)</item>", _get(url).text, re.S):
        t = re.search(r"<title>(.*?)</title>", item, re.S)
        d = re.search(r"<pubDate>(.*?)</pubDate>", item)
        if not (t and d):
            continue
        title, _, outlet = html.unescape(t.group(1)).rpartition(" - ")
        try:
            out.append((email.utils.parsedate_to_datetime(d.group(1)).date().isoformat(), title, outlet.strip()))
        except (TypeError, ValueError):
            pass
    return out


def judge(r, coverage):
    """What other headlines about the company say about round `r`:
    older (date it was first reported, if weeks before r's date), confirmed (another outlet
    reported it around then), tech, round (if r doesn't name one) and late (Series D or later)."""
    name = re.compile(rf"(?<!\w){re.escape(r['company'])}(?!\w)", re.I)
    start = (dt.date.fromisoformat(r["date"]) - dt.timedelta(days=OLD_GAP_DAYS)).isoformat()
    v = {"older": "", "confirmed": False, "tech": False, "round": "", "late": False}
    about = []
    for date, title, outlet in sorted(coverage):
        if not name.search(title) or not FUNDED_RE.search(title):
            continue
        # What the company does can come from any recent funding headline, not just this round's.
        if date >= (dt.date.fromisoformat(r["date"]) - dt.timedelta(days=400)).isoformat():
            about.append(bool(CLEAR_TECH_RE.search(name.sub(" ", title))))
        amt, rnd = amount_usd_m(title), round_of(title)
        if amt and r.get("amount_m"):
            same = same_amount(amt, r["amount_m"]) and (not rnd or r["round"] in (rnd, UNNAMED) or date >= start)
            # An old raise of roughly this size with no round named may be an earlier round.
            if same and not rnd and date < start and abs(amt - r["amount_m"]) > 0.02 * amt:
                same = False
        else:
            same = bool(rnd) and rnd == r["round"]
        if not same:
            continue
        if date < start:
            # Calling a round old needs a headline about this very company ("Cost-effective AI ..."
            # isn't Effective AI) that gives the same amount, if we know ours.
            subject = title.startswith(r["company"]) or norm(company_from_title(title)) == norm(r["company"])
            if not subject or (r.get("amount_m") and not amt):
                continue
            v["older"] = v["older"] or date
            continue
        v["late"] = v["late"] or bool(LATE_RE.search(title))
        v["round"] = v["round"] or rnd
        if outlet.lower() != (r.get("source") or "").lower():
            v["confirmed"] = True
    v["tech"] = sum(about) >= max(1, 0.2 * len(about))  # not just one stray mention
    return v


class LookUps:
    """judge() for many rounds with few Google News searches: up to BATCH companies share one
    search, `pause` seconds apart. A search holds at most 100 headlines, so a full one is
    split in two. Stops for this run once `budget` searches are spent or Google refuses."""
    BATCH = 6

    def __init__(self, budget, pause):
        self.budget, self.pause, self.refused = budget, pause, False

    def _search(self, batch):
        if self.budget <= 0:
            return None
        self.budget -= 1
        time.sleep(self.pause)
        names = " OR ".join(f'intitle:"{r["company"]}"' for r in batch)
        try:
            return _google_titles(f"({names}) (raises OR raised OR funding OR secures)")
        except requests.RequestException:
            self.budget, self.refused = 0, True
            return None

    def run(self, rounds):
        """Yield (round, verdict); verdict is None if it couldn't be looked up this run."""
        queue = [rounds[i:i + self.BATCH] for i in range(0, len(rounds), self.BATCH)]
        while queue:
            batch = queue.pop(0)
            coverage = self._search(batch)
            if coverage is not None and len(coverage) >= 95 and len(batch) > 1:
                half = len(batch) // 2
                queue[:0] = [batch[:half], batch[half:]]
                continue
            for r in batch:
                yield r, (None if coverage is None else judge(r, coverage))


def reject_reason(r, v):
    """Why a looked-up round shouldn't be listed, or ""."""
    if v["older"] and v["older"] < (dt.date.today() - dt.timedelta(days=KEEP_DAYS)).isoformat():
        return f"old: first reported {v['older']}"
    if v["late"] and r["round"] == UNNAMED:
        return "Series D or later"
    if not (r.get("tech", True) or v["tech"]):
        return "not tech"
    if (r.get("source") or "").lower() in REDATED_SOURCES and not (v["older"] or v["confirmed"] or r.get("confirmed")):
        return "date can't be trusted: only outlet is one Google News re-dates"
    return ""


def apply_lookup(r, v):
    """Record what the look-up settled: the date it was first reported, whether that's
    backed by another report, and the round if the headline didn't name it."""
    if v["older"]:
        r["date"] = v["older"]
    r["checked"], r["confirmed"] = True, bool(r.get("confirmed") or v["confirmed"] or v["older"])
    if r["round"] == UNNAMED and v["round"]:
        r["round"] = v["round"]


def _words(name):
    return re.findall(r"\w+", name.lower())


def same_deal(a, b):
    """Two records of one raise: same company, or one name inside the other ("Orca" / "ORCA
    Computing"), announced within a month, with the same amount (or round, if either has none)."""
    wa, wb = sorted((_words(a["company"]), _words(b["company"])), key=len)
    if not wa or _days(a["date"], b["date"]) > 31:
        return False
    if norm(a["company"]) != norm(b["company"]):
        if len("".join(wa)) < 3 or not any(wb[i:i + len(wa)] == wa for i in range(len(wb))):
            return False
    if a.get("amount_m") and b.get("amount_m"):
        return same_amount(a["amount_m"], b["amount_m"])
    return a["round"] == b["round"] or UNNAMED in (a["round"], b["round"])


def absorb(cur, r):
    """Fold another report of the same raise into `cur`."""
    if norm(cur["company"]) != norm(r["company"]):
        short, long = sorted((cur["company"], r["company"]), key=len)
        # "Orca" + "ORCA Computing" -> the full name; "Pickle" + "AI Agent Pickle" -> the short one
        full = _words(long)[:len(_words(short))] == _words(short) and not re.search(r"\bby\b|[:,]", long)
        cur["company"] = long if full else short
    if cur["round"] == UNNAMED and r["round"] != UNNAMED:
        cur["round"], cur["headline"] = r["round"], r["headline"]
    cur["date"] = min(cur["date"], r["date"])
    cur["india"] = cur["india"] or r["india"]
    cur["amount_m"] = cur.get("amount_m") or r.get("amount_m")
    if r.get("founders") and not cur.get("founders"):
        cur["founders"] = r["founders"]
    if (r.get("source") or "") != (cur.get("source") or "") or r.get("confirmed"):
        cur["confirmed"] = True
    cur["checked"] = cur.get("checked", False) or r.get("checked", False)
    for u in r.get("sources") or [r["url"]]:
        if u not in cur["sources"]:
            cur["sources"].append(u)


def merge_duplicates(rounds):
    """One record per raise. The key (which outreach notes hang on) seen first is kept."""
    for r in rounds.values():  # names saved before company_from_title learned to strip a prefix
        clean = company_from_title(r["headline"])
        if clean and clean != r["company"] and re.search(rf"\s\W?{re.escape(clean)}$|^{re.escape(clean)}(,| Series )", r["company"]):
            r["company"] = clean
    out = {}
    for k, r in sorted(rounds.items(), key=lambda kv: (kv[1]["first_seen"], kv[1]["date"], kv[0])):
        twin = next((c for c in out.values() if same_deal(c, r)), None)
        if twin:
            absorb(twin, r)
        else:
            out[k] = r
    return out


# --- enrich -----------------------------------------------------------------
def tracked_names():
    with open(os.path.join(HERE, "companies.yaml")) as f:
        doc = yaml.safe_load(f) or {}
    return {norm(n): n for n in list(doc.get("companies") or {}) + list(doc.get("unresolved") or [])}


def probe_board(company):
    """First Ashby / Greenhouse / Lever board found under an obvious slug: (url, open jobs) or None."""
    base = norm(company)
    slugs = list(dict.fromkeys([base, re.sub(r"[^a-z0-9]+", "-", company.lower()).strip("-"),
                                re.sub(r"(ai|labs|hq|inc)$", "", base) or base]))
    for s in slugs:
        for url, api, count in (
            (f"https://jobs.ashbyhq.com/{s}", f"https://api.ashbyhq.com/posting-api/job-board/{s}",
             lambda d: len(d.get("jobs") or [])),
            (f"https://job-boards.greenhouse.io/{s}", f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs",
             lambda d: len(d.get("jobs") or [])),
            (f"https://jobs.lever.co/{s}", f"https://api.lever.co/v0/postings/{s}?mode=json",
             lambda d: len(d) if isinstance(d, list) else 0),
        ):
            try:
                r = requests.get(api, timeout=15)
                if r.status_code == 200:
                    n = count(r.json())
                    if n:
                        return {"url": url, "jobs": n}
            except (requests.RequestException, ValueError):
                pass
    return None


def links(company):
    q = urllib.parse.quote
    return {
        "linkedin": f"https://www.linkedin.com/search/results/people/?keywords={q(company + ' founder')}",
        "x": f"https://x.com/search?q={q(company + ' founder')}&f=user",
        "web": f"https://www.google.com/search?q={q(company + ' startup')}",
    }


# --- state ------------------------------------------------------------------
def load_state(path=STATE):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def update(path=STATE, lookups=LOOKUPS_PER_RUN, pause=3):
    """Fetch, merge into funding.json, and return the rounds that are new since the last run
    (empty on the very first run, which only records what is out there)."""
    state = load_state(path)
    first_run = not state
    today = dt.date.today()
    rejected = {k: v for k, v in (state.get("rejected") or {}).items()
                if v["on"] >= (today - dt.timedelta(days=KEEP_DAYS)).isoformat()}
    rounds = merge_duplicates({k: r for k, r in state.get("rounds", {}).items()
                               if f"{k}|{r['round']}" not in rejected})
    sec_seen = set(state.get("sec_seen", []))
    probes = state.get("probes", {})

    sec, read = from_form_d(sec_seen)
    sec_seen.update(read)
    # Named rounds first, so an unnamed report of the same raise folds into the named one.
    found = sorted(from_news() + sec, key=lambda r: (r["round"] == UNNAMED, r["date"]))

    look = LookUps(lookups, pause)

    def reject(key, r, why):
        rejected[f"{key}|{r['round']}"] = {"on": today.isoformat(), "why": why, "headline": r["headline"][:140]}

    tracked = tracked_names()
    new, fresh = [], []
    for r in found:
        if len(norm(r["company"])) < 2:
            continue
        r["sources"] = [r["url"]]
        twin = next((c for c in fresh if same_deal(c, r)), None)
        if twin:
            twin["tech"] = twin["tech"] or r["tech"]
            absorb(twin, r)
        else:
            fresh.append({**r, "confirmed": False})
    todo = []
    for r in fresh:
        key = norm(r["company"])
        cur = next((c for c in rounds.values() if same_deal(c, r)), None)
        old = rounds.get(key)
        if cur:
            absorb(cur, r)
        elif f"{key}|{r['round']}" in rejected:
            pass
        elif old and (r["round"] == UNNAMED or old["round"] != UNNAMED
                      and ROUNDS.index(r["round"]) <= ROUNDS.index(old["round"])):
            pass  # a recap of an earlier round
        else:
            todo.append(r)
    filings = [r for r in todo if r["source"] == "SEC Form D"]
    for r, v in [(r, None) for r in filings] + list(look.run([r for r in todo if r["source"] != "SEC Form D"])):
        key, checked = norm(r["company"]), r["source"] == "SEC Form D"
        if v:
            why = reject_reason(r, v)
            if why:
                reject(key, r, why)
                continue
            checked = True
            apply_lookup(r, v)
        elif not checked and (not r["tech"] or r["round"] == UNNAMED or _days(r["date"], today.isoformat()) < 3):
            continue  # still in the feeds next run; look it up then
        rec = {k: r[k] for k in ("company", "round", "amount_m", "date", "headline", "india")}
        rec.update(round_guessed=r.get("round_guessed", False), founders=r.get("founders", []),
                   sources=r["sources"], source=r["source"], first_seen=today.isoformat(),
                   confirmed=r["confirmed"], checked=checked)
        rounds[key] = rec
        new.append(rec)

    # Spend what's left of the budget on rounds not looked up yet.
    keys = {id(r): k for k, r in rounds.items()}
    left = sorted((r for r in rounds.values() if not r.get("checked") and r.get("source") != "SEC Form D"),
                  key=lambda r: (not r.get("confirmed"), r["date"]), reverse=True)  # single-outlet ones first
    for r, v in look.run(left):
        if v is None:
            break
        why = reject_reason(r, v)
        if why:
            reject(keys[id(r)], r, why)
            del rounds[keys[id(r)]]
        else:
            apply_lookup(r, v)
    if look.refused:
        print("[funding] Google News refused more look-ups; the rest wait for the next run.", file=sys.stderr)

    # Watch-list status and job-board probes (probe each company once).
    to_probe = [k for k, r in rounds.items() if k not in probes and k not in tracked]
    with ThreadPoolExecutor(max_workers=8) as pool:
        for k, res in zip(to_probe, pool.map(lambda k: probe_board(rounds[k]["company"]), to_probe)):
            probes[k] = res
    for k, r in rounds.items():
        r["tracked"] = tracked.get(k, "")
        r["board"] = probes.get(k)
        r["links"] = links(r["company"])

    cutoff = (dt.date.today() - dt.timedelta(days=KEEP_DAYS)).isoformat()
    rounds = {k: r for k, r in rounds.items() if r["date"] >= cutoff}
    probes = {k: v for k, v in probes.items() if k in rounds}
    with open(path, "w") as f:
        json.dump({"updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
                   "rounds": rounds, "rejected": rejected, "probes": probes, "sec_seen": sorted(sec_seen)[-20000:]},
                  f, indent=1, ensure_ascii=False)
    # A company seen twice in one run (e.g. "seed" then "Series A") keeps only the last record.
    # One whose date turned out to be over a month ago is listed but isn't news.
    recent = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    new = [r for r in new if r["date"] >= recent and any(c is r for c in rounds.values())]
    return [] if first_run else sorted(new, key=lambda r: (not r["india"], r["company"].lower()))


def render_email(new):
    lines = ["######## Recently funded (pre-seed to Series C): message the founders ########", ""]
    for r in new:
        r.setdefault("links", links(r["company"]))
        r.setdefault("sources", [""])
        amt = f"${r['amount_m']:g}M" if r.get("amount_m") else "amount n/a"
        rnd = ROUND_LABEL.get(r["round"], r["round"]) + (" (guess from amount)" if r.get("round_guessed") else "")
        tags = [t for t in ("India" if r["india"] else "", "on watch list" if r.get("tracked") else "",
                            "date not confirmed" if r.get("confirmed") is False and r.get("source") != "SEC Form D"
                            else "") if t]
        when = dt.date.fromisoformat(r["date"]).strftime("%d %b %Y")
        lines.append(f"== {r['company']} · {rnd} · {amt} · funded {when}{' · ' + ', '.join(tags) if tags else ''}")
        lines.append(f"  {r['headline']}")
        if r.get("founders"):
            lines.append(f"  Founders / officers: {', '.join(r['founders'])}")
        if r.get("board"):
            lines.append(f"  Possible job board ({r['board']['jobs']} open, check it's the same company): {r['board']['url']}")
        lines.append(f"  {r['sources'][0]}")
        lines.append(f"  Find founders: {r['links']['linkedin']}")
        lines.append("")
    return lines


if __name__ == "__main__":
    new = update(sys.argv[1] if len(sys.argv) > 1 else STATE)
    st = load_state(sys.argv[1] if len(sys.argv) > 1 else STATE)
    print(f"{len(st.get('rounds', {}))} rounds tracked, {len(new)} new", file=sys.stderr)
