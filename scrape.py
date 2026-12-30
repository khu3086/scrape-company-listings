"""Fetch jobs from every resolved company, filter, dedupe, and email new ones.

Run:
    python scrape.py --dry-run         # print matches, no email, no state write
    python scrape.py                   # normal run: email only NEW listings
    python scrape.py --email-first-run # on a fresh state, email everything matching now

State (the set of job ids already seen) lives in state.json so reruns only
report genuinely new listings. Email is sent via Gmail SMTP using credentials
from the environment (see config.example.env).
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import smtplib
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.mime.text import MIMEText
from email.utils import formatdate

import requests
import yaml

import ats as ats_mod
import contracts
import funding

HERE = __file__.rsplit("/", 1)[0]
COMPANIES_YAML = f"{HERE}/companies.yaml"
STATE_JSON = f"{HERE}/state.json"
# The scraper runs every ~3 hours, but email goes out at most twice a day: new items
# wait in email_queue.json and are sent as one digest at the first run after each slot.
EMAIL_SLOTS = os.environ.get("EMAIL_SLOTS", "09:00,18:00")   # local time in EMAIL_TZ
EMAIL_TZ = os.environ.get("EMAIL_TZ", "Asia/Kolkata")

# --- filters ----------------------------------------------------------------
ENGINEERING_RE = re.compile(
    r"\b("
    r"engineer|engineering|developer|swe|sde|programmer|backend|back[- ]?end|"
    r"frontend|front[- ]?end|full[- ]?stack|machine learning|ml engineer|"
    r"infrastructure|infra|platform|software|devops|sre|systems|firmware|"
    r"data engineer|forward[- ]?deployed|robotics|compiler|kernel|architect|"
    r"member of technical staff|\bmts\b|technical staff"
    r")\b",
    re.I,
)

# YC writes India as the bare country code: "IN / Remote (IN)". Case-sensitive, and
# not after a comma, so "Indianapolis, IN" (Indiana) doesn't count.
INDIA_CODE_RE = re.compile(r"(^|\()IN(\)|\s*/|$)")
INDIA_RE = re.compile(
    r"\b("
    r"india|bangalore|bengaluru|mumbai|new delhi|delhi|hyderabad|pune|chennai|"
    r"gurgaon|gurugram|noida|kolkata|ahmedabad|gandhinagar|gift city|kochi|cochin|jaipur|indore"
    r")\b",
    re.I,
)

# "Remote - USA" / "Remote, UK" etc. are remote-within-a-foreign-geography and
# are NOT relevant to an India-based search. If a remote role names one of these
# (and does not also name India), we drop it.
FOREIGN_RE = re.compile(
    r"\b("
    r"usa|u\.s\.|\bus\b|united states|america|americas|canada|uk|u\.k\.|"
    r"united kingdom|england|ireland|scotland|netherlands|germany|france|spain|"
    r"portugal|poland|italy|sweden|norway|denmark|switzerland|austria|belgium|"
    r"europe|emea|israel|uae|dubai|abu dhabi|singapore|japan|china|korea|"
    r"australia|new zealand|brazil|mexico|argentina|colombia|latam|philippines|"
    r"indonesia|vietnam|thailand|malaysia|nigeria|kenya|egypt|turkey|"
    r"new york|san francisco|london|berlin|paris|toronto|seattle|austin|boston"
    r")\b",
    re.I,
)

# Regions that include India -> a remote role scoped to these is still relevant.
GLOBAL_RE = re.compile(
    r"\b(global|anywhere|worldwide|world wide|fully remote|apac|asia[- ]?pacific|asia)\b",
    re.I,
)


HOME_BASED_RE = re.compile(r"\bhome[- ]based\b|\bwork from home\b|\bwfh\b", re.I)
REMOTE_FILLER_RE = re.compile(
    r"\b(and|or|office|offices|based|hybrid|flexible|first|friendly|optional|ok|"
    r"possible|eligible)\b", re.I)


def is_engineering(title):
    return bool(ENGINEERING_RE.search(title or ""))


PRODUCT_RE = re.compile(
    r"\b(product manager|product management|product owner|product lead|head of product|"
    r"director,? (of )?product|vp,? (of )?product|\bapm\b|product strategist)\b", re.I)
NOT_PRODUCT_RE = re.compile(r"product (marketing|design|analyst|support|specialist)", re.I)
SCIENCE_RE = re.compile(r"\b(scientists?|deployment strategist)\b", re.I)
# Cybersecurity and related fields, including non-"engineer" titles (analyst, pentester,
# SOC, GRC, threat intel, ...). Kept broad: the scrape is shared and each board ranks by its
# own profile.
SECURITY_RE = re.compile(
    r"\b("
    r"cyber ?security|cyber|infosec|information security|it security|security engineer\w*|"
    r"security (analyst|architect|researcher|consultant|specialist|operations|engineering|"
    r"software engineer|developer|lead|manager|director|officer|auditor|assessor|tester|"
    r"administrator|champion|automation|compliance|assurance|risk)|"
    r"(application|product|cloud|network|platform|infrastructure|data|endpoint|mobile|web|"
    r"offensive|defensive|ai|llm|identity|enterprise|ot|ics|iot|hardware) security|"
    r"appsec|prodsec|devsecops|secops|siem|soar|edr|xdr|vapt|"
    r"penetration test\w*|pen ?test\w*|ethical hack\w*|bug bounty|"
    r"red team\w*|blue team\w*|purple team\w*|"
    r"threat (intel\w*|hunt\w*|research\w*|detection|analyst|model\w*)|"
    r"detection (engineer\w*|and response|& response)|incident respon\w*|dfir|"
    r"digital forensics?|forensic analyst|malware|reverse engineer\w*|"
    r"vulnerability (research\w*|analyst|management|engineer\w*)|exploit\w*|"
    r"identity (and|&) access|iam (engineer|analyst|architect)|zero trust|"
    r"grc|governance,? risk|cryptograph\w*|ciso|head of security"
    r")\b",
    re.I,
)
# Physical security and security-company sales/marketing jobs aren't tech roles.
NOT_SECURITY_RE = re.compile(
    r"\b(security (guard|supervisor|patrol)|loss prevention|armed|unarmed|"
    r"sales|account (executive|manager)|business development|marketing|recruit\w*)\b", re.I)


# "SOC" is a security operations center or a chip (system-on-chip). It's read as a chip when
# the title has chip-design wording, or is spelled "SoC" and isn't an analyst / operations job.
SOC_RE = re.compile(r"\bsoc\b", re.I)
CHIP_RE = re.compile(
    r"\b(design|designer|verification|validation|rtl|dft|dv|silicon|physical|asic|fpga|gpu|cpu|ip|"
    r"chips?|hsio|pcie|micro-?architect\w*|architect|architecture|integration|firmware|emulation|"
    r"prototyping|power|performance|modeling|modelling|debug|bring-?up|layout|timing|synthesis|"
    r"embedded|hardware|kernel|bsp)\b", re.I)
SOC_OPS_RE = re.compile(r"\b(analysts?|operations?|operators?|incident|threat|siem|l[123]|tier)\b", re.I)
# Security work inside a plain engineering title ("Engineering Manager - Ubuntu Security",
# "Software Engineer - IAM"): only used when the title is an engineering one.
SECURITY_ENG_RE = re.compile(r"\b(security|iam|threats?)\b", re.I)
# Security titles with no "engineer" in them, added 2026-12-28 (see newly_tracked_title).
SECURITY_MORE_RE = re.compile(
    r"\b("
    r"security (research\w*|incident|program|technical program|deployment|technology consultant|"
    r"and compliance|& compliance|hire)|"
    r"(program|project) manager\b.{0,30}\bsecurity|"
    r"insider (risk|threat)|incident handler|"
    r"threat (prevention|exposure|investigat\w*)|threat-informed"
    r")\b",
    re.I,
)
# "Security" that isn't cybersecurity, or isn't technical work.
OTHER_SECURITY_RE = re.compile(
    r"\b(physical security|data ?center security|national security|social security|corporate security|"
    r"global security|security and safety|safety and security|global safety|security clearance|"
    r"security subsystem|technician|violent|legal|counsel|policy|fraud|cbrn\w*|"
    r"presales|pre-sales|pmo)\b", re.I)


def is_security_soc(title):
    """The title's "SOC" means security operations center (or SOC 2), not system-on-chip."""
    if not SOC_RE.search(title):
        return False
    if SOC_OPS_RE.search(title):
        return True
    return not CHIP_RE.search(title) and "SoC" not in title


def newly_tracked_title(title):
    """A title tracked only because of SECURITY_MORE_RE. Each board's existing ones are
    recorded silently once (see main), so widening the filter doesn't email old listings."""
    t = title or ""
    return (_known_role(t) is None and bool(SECURITY_MORE_RE.search(t))
            and not NOT_SECURITY_RE.search(t) and not OTHER_SECURITY_RE.search(t))


def role_type(title):
    """"product" | "science" | "security" | "engineering" | None (not a role we track)."""
    return _known_role(title) or ("security" if newly_tracked_title(title) else None)


def _known_role(title):
    t = title or ""
    if PRODUCT_RE.search(t) and not NOT_PRODUCT_RE.search(t):
        return "product"
    if SCIENCE_RE.search(t):
        return "science"
    eng = bool(ENGINEERING_RE.search(t))
    if not NOT_SECURITY_RE.search(t):
        if SECURITY_RE.search(t) or is_security_soc(t):
            return "security"
        if eng and SECURITY_ENG_RE.search(t) and not OTHER_SECURITY_RE.search(t):
            return "security"
    if eng:
        return "engineering"
    return None


def is_india_or_remote(job):
    """Keep India-located roles, plus genuinely-open remote roles.

    A remote role tied to a specific foreign geography ("Remote - USA") is
    excluded, since it isn't open to an India-based applicant.
    """
    loc = (job.get("location") or "").strip()
    low = loc.lower()

    if INDIA_RE.search(low) or INDIA_CODE_RE.search(loc):
        return True

    # "Home based - Worldwide" (Canonical) / "work from home" mean remote too.
    remote = bool(job.get("remote")) or "remote" in low or bool(HOME_BASED_RE.search(low))
    if not remote:
        return False

    # Remote with no location, or explicitly global/anywhere -> keep.
    if not loc or GLOBAL_RE.search(low):
        return True
    # Remote, but the only text is "remote" (no country) -> keep. Qualifiers that name
    # no place ("Remote and/or Office based", "Remote-first", "Hybrid / Remote") don't
    # scope it to a country; a named city or country is left over and still drops it.
    rest = REMOTE_FILLER_RE.sub("", HOME_BASED_RE.sub("", low.replace("remote", "")))
    if not re.sub(r"[^a-z]", "", rest):
        return True
    # Remote, but scoped to a specific (non-India) location -> drop. This covers
    # named foreign geographies ("Remote - USA") and city offices flagged
    # remote-eligible ("SF Office"). India and global/APAC were handled above.
    return False


# US-located roles, kept only for companies under `h1b_sponsors:` in companies.yaml.
US_RE = re.compile(
    r"\b("
    r"united states|usa|u\.s\.a?\.?|us|bay area|san francisco|sf|new york|nyc|"
    r"seattle|bellevue|redmond|kirkland|sunnyvale|mountain view|palo alto|"
    r"menlo park|san jose|santa clara|cupertino|redwood city|san mateo|"
    r"foster city|south san francisco|san diego|los angeles|austin|dallas|"
    r"houston|boston|chicago|denver|boulder|atlanta|miami|pittsburgh|"
    r"portland|raleigh|durham|salt lake city|phoenix|ann arbor|detroit|"
    r"washington,? d\.?c\.?|"
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|"
    r"delaware|florida|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|"
    r"louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|"
    r"missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|"
    r"north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|"
    r"rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|"
    r"virginia|wisconsin|wyoming"
    r")\b",
    re.I,
)
# "Seattle, WA" / "Austin, TX": a two-letter state code after a comma (case-sensitive).
US_STATE_CODE_RE = re.compile(
    r",\s*(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|"
    r"MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|"
    r"WV|WI|WY|DC)\b"
)


def is_us(job):
    loc = job.get("location") or ""
    return bool(US_RE.search(loc) or US_STATE_CODE_RE.search(loc))


# US startup hubs: roles here are emailed for the startups selected by `us_hubs:`
# in companies.yaml, whether or not the company has an H-1B filing history.
US_HUB_RE = re.compile(
    r"san francisco|\bsf\b|bay area|silicon valley|palo alto|mountain view|menlo park|redwood city|"
    r"san mateo|san jose|sunnyvale|santa clara|cupertino|berkeley|oakland|los angeles|santa monica|"
    r"el segundo|san diego|irvine|california|, ?ca\b|new york|\bnyc\b|brooklyn|manhattan|, ?ny\b",
    re.I)


# Europe roles (UK + EU + EFTA) get their own board section and email section. The flag is still called "london" (the section started as London only) so
# first-seen dates and seen-state carry over.
# Not London, Ontario / New London, CT; US towns named after European cities
# ("Paris, TX", "Cambridge, MA", "Dublin, CA/OH") are excluded by the state suffix.
LONDON_RE = re.compile(r"(?<!new )\blondon\b(?!,?\s*(on\b|ontario|canada|ky\b|kentucky|oh\b|ohio))", re.I)
EUROPE_RE = re.compile(
    r"\b(united kingdom|\buk\b|u\.k\.|england|scotland|wales|ireland|europe|\beu\b|emea|"
    r"germany|deutschland|france|netherlands|holland|switzerland|spain|portugal|italy|austria|belgium|"
    r"sweden|denmark|norway|finland|poland|czechia|czech republic|estonia|lithuania|latvia|romania|"
    r"hungary|greece|croatia|bulgaria|serbia|slovakia|slovenia|luxembourg|iceland|cyprus|malta|"
    r"cambridge|oxford|edinburgh|manchester|bristol|glasgow|belfast|leeds|"
    r"dublin|cork|galway|berlin|munich|münchen|hamburg|frankfurt|cologne|köln|stuttgart|heidelberg|"
    r"tübingen|tubingen|darmstadt|karlsruhe|dresden|leipzig|paris|lyon|grenoble|toulouse|"
    r"amsterdam|rotterdam|eindhoven|delft|utrecht|the hague|zurich|zürich|geneva|genève|lausanne|"
    r"basel|bern|zug|madrid|barcelona|valencia|lisbon|lisboa|porto|milan|milano|rome|turin|torino|"
    r"vienna|wien|brussels|leuven|antwerp|stockholm|gothenburg|malmö|malmo|copenhagen|aarhus|oslo|"
    r"helsinki|espoo|warsaw|kraków|krakow|wrocław|wroclaw|gdańsk|gdansk|prague|brno|tallinn|vilnius|"
    r"riga|bucharest|cluj|budapest|athens|zagreb|sofia|belgrade|bratislava|ljubljana|reykjavik)\b"
    r"(?!,?\s*(ma|massachusetts|tx|texas|ca|california|oh|ohio|ky|ga|ontario|on|nh|me|ny)\b)",
    re.I)


# Roles whose board-given posting date is more than ~6 months old are dropped everywhere
# (email, board). Boards without a posting date can't be aged, so those stay; a year before
# 2000 (e.g. 1970 from a bad timestamp) counts as no date.
MAX_AGE_DAYS = 183


def too_old(job):
    p = str(job.get("posted") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", p) or p < "2000":
        return False
    return p < (dt.date.today() - dt.timedelta(days=MAX_AGE_DAYS)).isoformat()


def is_london(job):
    """Europe (incl. London). Name kept for the board's stable "london" section key."""
    loc = job.get("location") or ""
    return bool(LONDON_RE.search(loc) or EUROPE_RE.search(loc))


def is_us_hub(job):
    return bool(US_HUB_RE.search(job.get("location") or ""))


def is_us_startup_role(job, nationwide=True):
    """A US role at a startup. Late-stage companies (nationwide=False) count only in SF/CA/NYC:
    the user wants US-wide roles from smaller-stage companies."""
    return is_us_hub(job) or (nationwide and is_us(job))


def load_hub_email_backlog():
    """Startups whose CURRENT US roles should be emailed once, not seeded."""
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    return set((doc.get("us_hubs") or {}).get("email_backlog") or [])


def load_us_hub_companies(registry):
    """Companies whose US roles are emailed (us_hubs: in companies.yaml)."""
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    cfg = doc.get("us_hubs") or {}
    stages = set(cfg.get("stages") or [])
    exclude = set(cfg.get("exclude") or [])
    tagged = load_stages()
    return {c for c in registry if tagged.get(c, "other") in stages and c not in exclude}


# --- state ------------------------------------------------------------------
def _read_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def load_state(path):
    return set(_read_state(path).get("seen", []))


# Bump when a change makes many previously-hidden US roles visible at once (e.g.
# better location parsing), so every sponsor's backlog is re-absorbed silently.
US_SEED_VERSION = 2


def load_us_seeded(path):
    """H-1B sponsors whose existing US listings have already been absorbed into state."""
    data = _read_state(path)
    if data.get("us_seed_version", 1) != US_SEED_VERSION:
        return set()
    return set(data.get("us_seeded", []))


def load_hub_seeded(path):
    """Startups whose existing US roles have already been absorbed into state."""
    return set(_read_state(path).get("hub_seeded", []))


# Role types whose existing listings have been absorbed into state. Product and
# science roles were added 2026-11 (security later that month); their backlog is
# recorded silently once.
ROLE_TYPES = ("engineering", "science", "product", "security")


def load_role_seeded(path):
    data = _read_state(path)
    return set(data.get("role_seeded", ["engineering"] if data else []))


def load_company_seeded(path, seen):
    """Companies whose existing listings have already been absorbed into state. Older state
    files have no list, so any company that already has a job id in `seen` counts."""
    data = _read_state(path)
    if "company_seeded" in data:
        return set(data["company_seeded"])
    return {k.split(":", 1)[0] for k in seen if not k.startswith("contract:")}


def load_contract_seeded(path):
    """Contract platforms whose existing listings have already been absorbed into state."""
    data = _read_state(path)
    contracts.MICRO1_TITLES.update(data.get("micro1_titles", {}))
    return set(data.get("contract_seeded", []))


def save_state(seen, path, us_seeded=(), lab_watch=None, hub_seeded=None, contract_seeded=None,
               role_seeded=ROLE_TYPES, company_seeded=None, europe_seeded=False,
               us_wide_seeded=(), title_seeded=(), mac_seeded=()):
    # last_run: the workflow's hourly gate reads it to keep real scrapes ~3 hours apart.
    data = {"last_run": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "seen": sorted(seen), "us_seeded": sorted(us_seeded),
            "us_seed_version": US_SEED_VERSION, "role_seeded": sorted(role_seeded)}
    if hub_seeded is not None:
        data["hub_seeded"] = sorted(hub_seeded)
    if europe_seeded:
        data["europe_seeded"] = True
    if us_wide_seeded:
        data["us_wide_seeded"] = sorted(us_wide_seeded)
    if title_seeded:
        data["title_seeded"] = sorted(title_seeded)
    if mac_seeded:
        data["mac_seeded"] = sorted(mac_seeded)
    if contract_seeded is not None:
        data["contract_seeded"] = sorted(contract_seeded)
    if company_seeded is not None:
        data["company_seeded"] = sorted(company_seeded)
    if contracts.MICRO1_TITLES:
        data["micro1_titles"] = dict(sorted(contracts.MICRO1_TITLES.items()))
    if ats_mod.WELLFOUND_COMPANIES:
        data["wellfound_companies"] = dict(sorted(ats_mod.WELLFOUND_COMPANIES.items()))
    if lab_watch is not None:
        data["lab_watch"] = lab_watch
    with open(path, "w") as f:
        json.dump(data, f, indent=0)


def job_key(company, job):
    return f"{company}:{job['id']}"


def contract_key(job):
    # Prefixed so a platform's contract ids never collide with its full-time ATS board.
    return f"contract:{job['company']}:{job['id']}"


# --- fetch ------------------------------------------------------------------
def load_registry():
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    return doc.get("companies", {}) or {}


def load_unresolved():
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    return doc.get("unresolved", []) or []


def load_linkedin_ids():
    """Optional map of company name -> LinkedIn numeric company id (f_C facet).

    Companies with a known id are queried entity-scoped (reliable); the rest fall
    back to name keyword search.
    """
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    return doc.get("linkedin_ids", {}) or {}


LINKEDIN_CURSOR = f"{HERE}/state.linkedin.cursor"


def _read_cursor():
    try:
        with open(LINKEDIN_CURSOR) as f:
            return int(f.read().strip() or 0)
    except (FileNotFoundError, ValueError):
        return 0


def gather_linkedin(companies, location="India", ids=None, rotate=False):
    """Best-effort LinkedIn pass for companies with no scrapable ATS.

    Sequential + rate-limited; stops early if LinkedIn rate-limits us. Local use
    only (LinkedIn blocks datacenter IPs and this is against their ToS).

    LinkedIn usually cuts a run off partway, so with rotate=True each run starts
    where the previous one stopped (cursor in state.linkedin.cursor) and every
    company gets covered across runs instead of only the first few dozen.
    """
    start = _read_cursor() % len(companies) if rotate and companies else 0
    companies = companies[start:] + companies[:start]
    processed = len(companies)
    import linkedin  # local import so a missing residential setup never breaks ATS runs
    ids = ids or {}
    sess = requests.Session()
    matches = []
    for i, company in enumerate(companies, 1):
        try:
            jobs = linkedin.search_company(company, location=location, pages=1,
                                           session=sess, company_id=ids.get(company))
        except linkedin.LinkedInBlocked as e:
            print(f"  LinkedIn rate-limited after {i-1} companies ({e}); stopping LinkedIn pass.",
                  file=sys.stderr)
            processed = i - 1
            break
        except Exception as e:  # noqa: BLE001
            print(f"  ! LinkedIn {company}: {e}", file=sys.stderr)
            continue
        for j in jobs:
            role = role_type(j["title"])
            if role and is_india_or_remote(j):
                j["role"] = role
                matches.append(j)
    if rotate and companies:
        with open(LINKEDIN_CURSOR, "w") as f:
            f.write(str((start + processed) % len(companies)))
    print(f"LinkedIn pass: {len(matches)} matches from {processed}/{len(companies)} unresolved "
          f"companies (started at #{start}).", file=sys.stderr)
    return matches


REPO = os.path.dirname(os.path.abspath(__file__))
LINKEDIN_LOCAL = f"{REPO}/linkedin_jobs.local.json"   # gitignored running cache on the Mac
LINKEDIN_PUBLISHED = "linkedin_jobs.json"              # repo path the hosted board reads
LINKEDIN_KEEP_DAYS = 30


def publish_linkedin(found, local_contracts=None):
    """Push the LinkedIn roles (and contract roles from Mac-only platforms like micro1) to the
    repo so the hosted board (built in CI) can show them.

    local_contracts replaces the published contract list (each platform returns its full
    current list); None keeps the last one, e.g. when the platform failed this run.

    Each run only reaches part of the company list, so roles accumulate in a local cache
    and drop out LINKEDIN_KEEP_DAYS after they were last seen. The commit is built with
    git plumbing on top of origin/main (a temporary index, no checkout), so it never
    touches the working tree, the local branch, or anyone's uncommitted changes.
    """
    today = dt.date.today()
    try:
        with open(LINKEDIN_LOCAL) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    contracts_now = cache.pop("_contracts", [])
    if local_contracts is not None:
        contracts_now = local_contracts
    for j in found:
        cache[j["url"]] = {**{k: j.get(k) for k in ("id", "company", "title", "location", "remote", "url", "role")},
                           "last_seen": today.isoformat()}
    cutoff = (today - dt.timedelta(days=LINKEDIN_KEEP_DAYS)).isoformat()
    cache = {u: j for u, j in cache.items() if j.get("last_seen", "") >= cutoff}
    with open(LINKEDIN_LOCAL, "w") as f:
        json.dump({**cache, "_contracts": contracts_now}, f, indent=0)
    body = json.dumps({"jobs": sorted(cache.values(), key=lambda j: (j["company"].lower(), j["title"])),
                       "contracts": sorted(contracts_now, key=lambda j: (j["company"].lower(), j["title"]))},
                      indent=0) + "\n"

    _push_to_main(LINKEDIN_PUBLISHED, body, f"{len(cache)} LinkedIn roles and {len(contracts_now)} Mac-only contract roles",
                  f"Update LinkedIn roles ({len(cache)}) and Mac-only contracts ({len(contracts_now)}) [skip ci]")


def _push_to_main(path, body, what, message):
    """Commit one file to origin/main without touching the working tree (see publish_linkedin)."""
    def git(*a, **kw):
        return subprocess.run(["git", "-C", REPO, *a], check=True, capture_output=True, text=True, **kw).stdout.strip()

    idx = f"{git('rev-parse', '--absolute-git-dir')}/publish.index"
    try:
        for attempt in range(3):
            git("fetch", "-q", "origin", "main")
            try:
                current = git("show", f"origin/main:{path}")
            except subprocess.CalledProcessError:
                current = None
            if current is not None and current.strip() == body.strip():
                print(f"{path} unchanged; nothing to push.", file=sys.stderr)
                return
            blob = git("hash-object", "-w", "--stdin", input=body)
            env = {**os.environ, "GIT_INDEX_FILE": idx}
            subprocess.run(["git", "-C", REPO, "read-tree", "origin/main"], check=True, env=env)
            subprocess.run(["git", "-C", REPO, "update-index", "--add", "--cacheinfo",
                            f"100644,{blob},{path}"], check=True, env=env)
            tree = subprocess.run(["git", "-C", REPO, "write-tree"], check=True, env=env,
                                  capture_output=True, text=True).stdout.strip()
            commit = git("commit-tree", tree, "-p", "origin/main",
                         "-m", message)
            if subprocess.run(["git", "-C", REPO, "push", "-q", "origin", f"{commit}:refs/heads/main"],
                              capture_output=True).returncode == 0:
                print(f"Pushed {what} to the hosted board.", file=sys.stderr)
                return
            time.sleep(5 * (attempt + 1))
        print(f"! Could not push {path} (will retry next run).", file=sys.stderr)
    except (subprocess.CalledProcessError, OSError) as e:
        print(f"! Publishing {path} failed: {e}", file=sys.stderr)
    finally:
        if os.path.exists(idx):
            os.remove(idx)


# Workday refuses GitHub's servers (Cloudflare challenge on every request, however slow), so the
# Mac reads those boards and pushes their matching roles here for the cloud run to use.
WORKDAY_PUBLISHED = "workday_jobs.json"
WORKDAY_KEEP_DAYS = 14   # if the Mac hasn't refreshed a board for this long, stop showing its roles


def publish_workday(sponsors, hubs, registry):
    """Read every Workday board from the Mac and push the matching roles. A board that fails
    keeps the roles from its last good read."""
    boards = {c: cfg for c, cfg in registry.items() if cfg.get("ats") == "workday"}
    found = gather_matches(boards, workers=6, h1b_sponsors=sponsors, hub_companies=hubs)
    subprocess.run(["git", "-C", REPO, "fetch", "-q", "origin", "main"], capture_output=True)
    old = subprocess.run(["git", "-C", REPO, "show", f"origin/main:{WORKDAY_PUBLISHED}"],
                         capture_output=True, text=True)
    old = json.loads(old.stdout) if old.returncode == 0 else {}
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {}
    for c in sorted(boards, key=str.lower):
        if c in FAILED:
            if c in old:
                out[c] = old[c]
            continue
        jobs = [j for j in found if j["company"] == c and not too_old(j)]
        out[c] = {"fetched": now, "answered": c in ANSWERED, "jobs": sorted(jobs, key=lambda j: str(j["id"]))}
    n = sum(len(b["jobs"]) for b in out.values())
    print(f"Workday: read {len(boards) - len(FAILED & set(boards))} of {len(boards)} boards, {n} matching roles.",
          file=sys.stderr)
    _push_to_main(WORKDAY_PUBLISHED, json.dumps(out, indent=0) + "\n", f"{n} Workday roles",
                  f"Update Workday roles from the Mac ({n}) [skip ci]")


def load_workday(registry):
    """{company: board} from the Mac's last push, for the Workday boards still tracked."""
    try:
        with open(f"{REPO}/{WORKDAY_PUBLISHED}") as f:
            boards = json.load(f)
    except (OSError, ValueError):
        return {}
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=WORKDAY_KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {c: b for c, b in boards.items()
            if (registry.get(c) or {}).get("ats") == "workday" and b["fetched"] >= cutoff}


def fetch_company(company, cfg):
    jobs = ats_mod.fetch(cfg)
    for j in jobs:
        j["company"] = company
    return jobs


def load_h1b_sponsors():
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    return set(doc.get("h1b_sponsors", []) or [])


# Email section order and headings for the `stages:` tags in companies.yaml.
STAGE_ORDER = [
    ("research", "Research labs"),
    ("public", "Big tech / public & established"),
    ("late", "Late-stage startups (Series D+)"),
    ("series_c", "Series C"),
    ("series_b", "Series B"),
    ("series_a", "Series A"),
    ("seed", "Seed"),
    ("pre_seed", "Pre-seed"),
    ("other", "Other (acquired / non-profit / stage unknown)"),
]


def load_stages():
    """{company: stage key}; untagged companies fall under "other"."""
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    out = {}
    for stage, names in (doc.get("stages") or {}).items():
        for n in names or []:
            out[n] = stage
    return out


# Boards that returned any job at all in this run. A failed fetch looks like an empty board, so
# only these may be marked as seeded (else the backlog is emailed once the board recovers).
ANSWERED = set()
FAILED = set()  # boards whose fetch raised


def gather_matches(registry, workers=12, h1b_sponsors=(), hub_companies=()):
    matches = []
    late = {c for c, stage in load_stages().items() if stage == "late"}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch_company, c, cfg): c for c, cfg in registry.items()}
        for fut in as_completed(futs):
            company = futs[fut]
            try:
                jobs = fut.result()
            except Exception as e:  # noqa: BLE001 - never let one board kill the run
                print(f"  ! {company}: {e}", file=sys.stderr)
                FAILED.add(company)
                continue
            if jobs:
                ANSWERED.add(company)
            anywhere = bool(registry[company].get("any_location"))
            # Optional per-company title regex, narrowing broad boards (e.g. CERN's
            # civil/mechanical roles) to software-adjacent ones.
            only = registry[company].get("title_filter")
            only = re.compile(only, re.I) if only else None
            # Optional per-company regex of extra titles to keep even if they don't
            # look like engineering (e.g. "Research Scientist" at academic labs).
            extra = registry[company].get("include_titles")
            extra = re.compile(extra, re.I) if extra else None
            for j in jobs:
                if not j.get("id"):
                    continue
                role = role_type(j["title"])
                if not role and extra and extra.search(j["title"]):
                    role = "science"
                if not role:
                    continue
                j["role"] = role
                if only and not only.search(j["title"]):
                    continue
                if is_india_or_remote(j):
                    matches.append(j)
                elif is_london(j):
                    j["london"] = True  # Europe
                    matches.append(j)
                elif anywhere:
                    # e.g. CERN: roles abroad that Indian nationals are eligible for
                    j["abroad"] = True
                    matches.append(j)
                elif company in h1b_sponsors and is_us(j):
                    j["us_h1b"] = True
                    matches.append(j)
                elif company in hub_companies and is_us_startup_role(j, company not in late):
                    j["us_hub"] = True
                    matches.append(j)
    return matches


YC_BOARD = "(YC jobs board)"


def gather_yc_board(registry):
    """Roles from YC's public jobs board at YC companies not already tracked directly.
    India / remote roles match like any board; US roles go in the startups section,
    except those YC marks "US citizen/visa only" (no sponsorship)."""
    tracked = {c.lower() for c in registry}
    out = []
    for j in ats_mod.yc_board():
        if j["company"].lower() in tracked:
            continue
        role = role_type(j["title"])
        if not role:
            continue
        j["role"], j["yc_board"] = role, True
        if is_india_or_remote(j):
            out.append(j)
        elif is_london(j):
            j["london"] = True
            out.append(j)
        elif is_us_startup_role(j) and "citizen" not in j.get("visa", "").lower():
            j["us_hub"] = True
            out.append(j)
    return out


WELLFOUND_BOARD = "(Wellfound)"
WELLFOUND_MAX_AGE_DAYS = 45  # Wellfound keeps years-old listings live; only recent ones count


def load_wellfound_cache(path):
    """Startups' full Wellfound jobs pages fetched on earlier runs (see ats.WELLFOUND_COMPANIES)."""
    ats_mod.WELLFOUND_COMPANIES.update(_read_state(path).get("wellfound_companies", {}))


WELLFOUND_EMAIL_DAYS = 10  # older unseen Wellfound roles (newly surfaced) are recorded silently


def gather_wellfound_board(registry, exclude=()):
    """Roles from Wellfound's public role pages at startups not tracked directly (nor in
    `exclude`, e.g. the YC board's companies), posted in the last WELLFOUND_MAX_AGE_DAYS.
    India / open-remote roles match as usual; US roles go in the startups section
    unless the company has 1,000+ people or the description rules out sponsorship (US citizen, clearance, no sponsorship).
    Returns (jobs, complete); complete is False if Cloudflare blocked the pass partway."""
    skip = {c.lower() for c in registry} | {c.lower() for c in exclude}
    cutoff = (dt.datetime.now(dt.timezone.utc)
              - dt.timedelta(days=WELLFOUND_MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    jobs, complete = ats_mod.wellfound_board()
    out = []
    for j in jobs:
        if j["company"].lower() in skip or (j.get("posted") or "")[:10] < cutoff:
            continue
        role = role_type(j["title"])
        if not role:
            continue
        j["role"], j["wellfound"] = role, True
        if is_india_or_remote(j):
            out.append(j)
        elif is_us_startup_role(j) and not j.get("no_sponsor") and not j.get("big_company"):
            j["us_hub"] = True
            out.append(j)
    return out, complete


# --- email ------------------------------------------------------------------
EMAIL_TITLE = "Khushi's Awesome Job Scraper"


def load_academic():
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    return set(doc.get("academic", []) or [])


def render_email(new_jobs, lab_updates=(), contract_jobs=(), funded=()):
    stages = load_stages()
    academic_names = load_academic()
    academic = [j for j in new_jobs if j["company"] in academic_names]
    rest = [j for j in new_jobs if j["company"] not in academic_names]
    india = [j for j in rest if not (j.get("us_h1b") or j.get("us_hub") or j.get("abroad") or j.get("london"))]
    europe = [j for j in rest if j.get("london")]
    us = [j for j in rest if j.get("us_h1b")]
    hub = [j for j in rest if j.get("us_hub")]
    abroad = [j for j in rest if j.get("abroad")]
    lines = [EMAIL_TITLE, "=" * len(EMAIL_TITLE), ""]
    if contract_jobs:
        lines += ["######## Contract openings (AI training platforms) ########", "",
                  f"{len(contract_jobs)} new software / ML / data / AI contract(s):", ""]
        lines += _render_section(contract_jobs)
    if academic or lab_updates:
        heading = "Academic & research institutions"
        lines += [f"######## {heading} ########", ""]
        if academic:
            lines += [f"{len(academic)} new listing(s):", ""]
            lines += _render_section(academic)
        if lab_updates:
            lines += [f"Lab / professor page hiring updates ({len(lab_updates)}):", ""]
            for u in lab_updates:
                lines.append(f"== {u['name']} ==")
                lines.append(f"  {u['url']}")
                lines += [f"  + {t}" for t in u["added"]] or ["  (hiring text changed or was removed)"]
                lines.append("")
    if india:
        lines += [f"{len(india)} new listing(s) (India + Remote):", ""]
        lines += _render_by_stage(india, stages)
    if us:
        lines += [f"{len(us)} new US engineering listing(s) at H-1B sponsors:", ""]
        lines += _render_by_stage(us, stages)
    if hub:
        lines += [f"{len(hub)} new US startup listing(s) "
                  f"(no H-1B history; check sponsorship):", ""]
        lines += _render_by_stage(hub, stages)
    if europe:
        lines += [f"{len(europe)} new listing(s) in Europe (UK + EU; check visa sponsorship):", ""]
        lines += _render_by_stage(europe, stages)
    if abroad:
        lines += [f"{len(abroad)} new listing(s) abroad (visa-sponsoring / open to Indian nationals):", ""]
        lines += _render_section(abroad)
    if funded:
        try:
            lines += funding.render_email(funded)
        except Exception as e:  # noqa: BLE001 - a funding bug must never block the job alerts
            print(f"Funding section skipped: {e}", file=sys.stderr)
    return "\n".join(lines)


# --- academic lab watch -----------------------------------------------------
# Labs without a job board: watch the lab page / professor's homepage for
# hiring-related sentences and report when they change.
HIRING_RE = re.compile(
    r"hiring|recruit|openings?|open positions?|vacanc|postdoc|post-doc|research (?:engineer|assistant|"
    r"scientist|fellow|intern)|internships?|prospective (?:students|postdocs)|join (?:us|our|the) "
    r"(?:lab|group|team)|looking for|we are seeking|apply", re.I)


def load_lab_watch():
    with open(COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    return doc.get("lab_watch", {}) or {}


def _hiring_lines(url):
    r = requests.get(url, timeout=20, headers={"User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")})
    r.raise_for_status()
    body = re.sub(r"<(script|style)\b.*?</\1>", " ", r.text, flags=re.S | re.I)
    # Inline tags (links, emphasis) sit inside sentences; only block tags break lines.
    body = re.sub(r"</?(?:a|strong|em|b|i|span|code|abbr|small|sup|sub)\b[^>]*>", "", body, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "\n", body))
    out = []
    for block in text.split("\n"):
        for sent in re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", block).strip()):
            if 15 <= len(sent) <= 300 and HIRING_RE.search(sent) and sent not in out:
                out.append(sent)
    return out


def check_labs(labs, prev):
    """Return (updates, new_state). First sighting of a page is stored silently."""
    updates, state = [], {}
    for name, cfg in labs.items():
        urls = cfg.get("urls") or [cfg["url"]]
        for url in urls:
            key = f"{name}|{url}"
            try:
                lines = _hiring_lines(url)
            except Exception as e:  # noqa: BLE001
                print(f"  ! lab {name} {url}: {e}", file=sys.stderr)
                if key in prev:
                    state[key] = prev[key]
                continue
            state[key] = lines
            if key in prev and lines != prev[key]:
                added = [l for l in lines if l not in prev[key]]
                updates.append({"name": name, "url": url, "added": added})
    return updates, state


def _render_by_stage(jobs, stages):
    known = {key for key, _ in STAGE_ORDER}
    by_stage = {}
    for j in jobs:
        stage = stages.get(j["company"], "other")
        by_stage.setdefault(stage if stage in known else "other", []).append(j)

    lines = []
    for key, heading in STAGE_ORDER:
        if key in by_stage:
            group = by_stage[key]
            lines += [f"######## {heading} ({len(group)}) ########", ""]
            if key == "other":
                untagged = sorted({j["company"] for j in group if j["company"] not in stages}, key=str.lower)
                if untagged:
                    lines += [f"(no stage tag yet in companies.yaml: {', '.join(untagged)})", ""]
            lines += _render_section(group)
    return lines


def _render_section(jobs):
    by_company = {}
    for j in jobs:
        by_company.setdefault(j["company"], []).append(j)

    lines = []
    for company in sorted(by_company, key=str.lower):
        lines.append(f"== {company} ==")
        for j in sorted(by_company[company], key=lambda x: x["title"].lower()):
            loc = j["location"] or ("Remote" if j["remote"] else "—")
            pay = f"  {j['pay']}" if j.get("pay") else ""
            tag = {"product": "[PM] ", "science": "[Science] ", "security": "[Security] "}.get(j.get("role"), "")
            lines.append(f"  • {tag}{j['title']}  [{loc}]{pay}")
            lines.append(f"    {j['url']}")
        lines.append("")
    return lines


def load_dotenv(path=None):
    """Load KEY=VALUE pairs from .env into the environment (without overriding
    vars already set, e.g. GitHub Actions secrets). Robust to spaces/quotes in
    values, so a Gmail App Password pasted with spaces still works.
    """
    path = path or f"{HERE}/.env"
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key:
                    os.environ.setdefault(key, val)
    except FileNotFoundError:
        pass


def queue_path(state_path):
    """email_queue.json beside state.json; other state files get their own queue
    (state.linkedin.json -> email_queue.linkedin.json), so the local LinkedIn run never
    touches the queue the CI scraper commits."""
    base = os.path.basename(state_path)
    suffix = base[len("state"):] if base.startswith("state") else "." + base
    return os.path.join(os.path.dirname(os.path.abspath(state_path)), "email_queue" + suffix)


RECENT_DAYS = 7  # how long emailed jobs are remembered, so the board can always show them


def remember_emailed(q, now):
    """Everything emailed in the last RECENT_DAYS, including the digest just sent from `q`:
    {key: {**job, "emailed": when}}. board.py tags the latest digest as New and keeps these
    roles listed even if a later scan doesn't return them."""
    cutoff = (now - dt.timedelta(days=RECENT_DAYS)).isoformat()
    out = {k: j for k, j in (q.get("recent") or {}).items() if j.get("emailed", "") >= cutoff}
    out.update({k: {**j, "emailed": now.isoformat()} for k, j in q["jobs"].items()})
    out.update({k: {**j, "contract": True, "emailed": now.isoformat()} for k, j in q["contracts"].items()})
    return out


def load_queue(path):
    q = {"jobs": {}, "contracts": {}, "labs": {}, "funded": {}, "recent": {}, "last_sent": ""}
    try:
        with open(path) as f:
            q.update(json.load(f))
    except (OSError, ValueError):
        pass
    return q


def save_queue(q, path):
    with open(path, "w") as f:
        json.dump(q, f, indent=0)


def last_slot(now):
    """Most recent email slot at or before `now` (aware datetime), in UTC."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(EMAIL_TZ)
    local = now.astimezone(tz)
    slots = []
    for day in (local.date() - dt.timedelta(days=1), local.date()):
        for s in EMAIL_SLOTS.split(","):
            h, m = (int(x) for x in s.strip().split(":"))
            slots.append(dt.datetime(day.year, day.month, day.day, h, m, tzinfo=tz))
    return max(t for t in slots if t <= local).astimezone(dt.timezone.utc)


def email_due(q, now):
    if not q.get("last_sent"):
        return True
    return dt.datetime.fromisoformat(q["last_sent"]) < last_slot(now)


def send_email(subject, body):
    sender = os.environ.get("SENDER_GMAIL")
    # App passwords never contain spaces; strip them so a pasted "abcd efgh ..."
    # value still authenticates.
    password = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "")
    # RECIPIENT may list several addresses, comma-separated.
    recipients = [r.strip() for r in os.environ.get("RECIPIENT", "khushi.nigamwork@gmail.com").split(",")
                  if r.strip()]
    if not sender or not password:
        print("ERROR: SENDER_GMAIL / GMAIL_APP_PASSWORD not set; cannot send email.", file=sys.stderr)
        return False

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=True)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(sender, password)
        server.sendmail(sender, recipients, msg.as_string())
    # No addresses here: the repo is public, and so are its Actions logs.
    print(f"Emailed {len(recipients)} recipient(s): {subject}", file=sys.stderr)
    return True


# --- main -------------------------------------------------------------------
def main():
    load_dotenv()  # pick up .env for local runs (no-op when vars already set, e.g. CI)
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print matches, no email, no state write")
    ap.add_argument("--email-first-run", action="store_true",
                    help="if state is empty, email everything currently matching (not just deltas)")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--contract-platforms", metavar="NAMES",
                    help="comma-separated contract platforms to fetch even with --no-ats "
                         "(e.g. micro1, which blocks GitHub's servers and so runs from the Mac)")
    ap.add_argument("--email-now", action="store_true",
                    help="send the queued digest now instead of waiting for the next email slot")
    ap.add_argument("--linkedin", action="store_true",
                    help="ALSO scrape LinkedIn for unresolved companies (LOCAL ONLY; against LinkedIn ToS)")
    ap.add_argument("--workday", action="store_true",
                    help="read the Workday boards and push their roles for the cloud run "
                         "(LOCAL ONLY: Workday blocks GitHub's servers)")
    ap.add_argument("--linkedin-location", default="India",
                    help="LinkedIn location filter for the --linkedin pass (default: India)")
    ap.add_argument("--no-ats", action="store_true",
                    help="skip the ATS pass (e.g. LinkedIn-only local runs while the cloud cron handles ATS)")
    ap.add_argument("--state", default=STATE_JSON,
                    help="path to the dedup state file (use a separate file for local LinkedIn runs)")
    ap.add_argument("--dump-matches", metavar="PATH",
                    help="also write every current match to PATH (input for board.py --jobs)")
    args = ap.parse_args()

    matches = []
    sponsors = set()
    hubs = set()
    from_mac = {}
    if args.workday and not args.dry_run:
        registry = load_registry()
        try:
            publish_workday(load_h1b_sponsors(), load_us_hub_companies(registry), registry)
        except Exception as e:  # noqa: BLE001 - never let this stop the LinkedIn pass
            print(f"! Workday pass failed: {e}", file=sys.stderr)
    if not args.no_ats:
        registry = load_registry()
        print(f"Scanning {len(registry)} companies...", file=sys.stderr)
        sponsors = load_h1b_sponsors()
        staged = load_stages()
        untagged = sorted((c for c in registry if c not in staged), key=str.lower)
        if untagged:
            print(f"Note: {len(untagged)} companies have no stage tag (grouped under Other): "
                  f"{', '.join(untagged)}", file=sys.stderr)
        hubs = load_us_hub_companies(registry)
        if os.environ.get("GITHUB_ACTIONS"):
            from_mac = load_workday(registry)
        matches = gather_matches({c: cfg for c, cfg in registry.items() if c not in from_mac},
                                 workers=args.workers, h1b_sponsors=sponsors, hub_companies=hubs)
        if from_mac:
            matches += [j for b in from_mac.values() for j in b["jobs"]]
            ANSWERED.update(c for c, b in from_mac.items() if b["answered"])
            print(f"Workday: {sum(len(b['jobs']) for b in from_mac.values())} roles at {len(from_mac)} boards "
                  f"read by the Mac (oldest read {min(b['fetched'] for b in from_mac.values())}).", file=sys.stderr)
        yc = gather_yc_board(registry)
        print(f"YC jobs board: {len(yc)} matching roles at YC companies not tracked directly.",
              file=sys.stderr)
        matches += yc
        load_wellfound_cache(args.state)
        wf, wf_complete = gather_wellfound_board(registry, exclude={j["company"] for j in yc})
        print(f"Wellfound: {len(wf)} matching India / remote roles at startups not tracked directly"
              + ("." if wf_complete else " (blocked by Cloudflare partway; partial)."), file=sys.stderr)
        matches += wf
        n_us = sum(1 for j in matches if j.get("us_h1b"))
        n_hub = sum(1 for j in matches if j.get("us_hub"))
        n_abroad = sum(1 for j in matches if j.get("abroad"))
        print(f"Matched {len(matches) - n_us - n_hub - n_abroad} engineering roles via ATS "
              f"(India + Remote), plus {n_us} US roles at {len(sponsors)} H-1B sponsors, "
              f"{n_hub} US roles at {len(hubs)} startups and {n_abroad} abroad "
              f"(any_location boards).", file=sys.stderr)

    li_found = None
    if args.linkedin:
        unresolved = load_unresolved()
        ids = load_linkedin_ids()
        print(f"LinkedIn pass over {len(unresolved)} unresolved companies "
              f"({len(ids)} with pinned company ids, rate-limited)...", file=sys.stderr)
        li_found = gather_linkedin(unresolved, location=args.linkedin_location, ids=ids,
                                   rotate=not args.dry_run)
        matches.extend(li_found)
        print(f"Total matched: {len(matches)}.", file=sys.stderr)

    stale = sum(1 for j in matches if too_old(j))
    if stale:
        matches = [j for j in matches if not too_old(j)]
        print(f"Dropped {stale} roles posted more than {MAX_AGE_DAYS} days ago.", file=sys.stderr)

    seen = load_state(args.state)
    company_seeded = load_company_seeded(args.state, seen)  # before any backlog is added below
    fresh_state = len(seen) == 0
    # The first time a sponsor's US roles are scanned, absorb its existing backlog
    # silently (thousands of roles across big boards) and only email new postings after.
    us_seeded = load_us_seeded(args.state)
    unseeded = sponsors - us_seeded
    if unseeded and not fresh_state:
        backlog = [j for j in matches if j.get("us_h1b") and j["company"] in unseeded]
        seen.update(job_key(j["company"], j) for j in backlog)
        print(f"Seeding {len(backlog)} existing US roles for {len(unseeded)} newly listed "
              f"H-1B sponsor(s) without emailing.", file=sys.stderr)
    us_seeded |= sponsors
    # Same for startups newly in us_hubs scope: absorb current US roles silently.
    hub_seeded = load_hub_seeded(args.state)
    hub_new = hubs - hub_seeded - load_hub_email_backlog()
    if hub_new and not fresh_state:
        backlog = [j for j in matches if j.get("us_hub") and j["company"] in hub_new]
        seen.update(job_key(j["company"], j) for j in backlog)
        print(f"Seeding {len(backlog)} existing US roles for {len(hub_new)} startup(s) "
              f"without emailing.", file=sys.stderr)
    hub_seeded |= hubs & ANSWERED
    # Startup roles were SF/CA/NYC only until 2026-12. The first time each source answers since,
    # its other US roles already open are recorded silently, so only new postings get emailed.
    us_wide_seeded = set(_read_state(args.state).get("us_wide_seeded") or [])
    title_seeded = set(_read_state(args.state).get("title_seeded") or [])
    # Workday boards mostly failed in the cloud until 2026-12-28. The first time the Mac supplies
    # one, its open roles are recorded silently instead of being emailed all at once.
    mac_seeded = set(_read_state(args.state).get("mac_seeded") or [])
    backlog = [j for c, b in from_mac.items() if c not in mac_seeded for j in b["jobs"]]
    if backlog and not fresh_state:
        new = {job_key(j["company"], j) for j in backlog} - seen
        seen.update(new)
        print(f"Seeding {len(new)} open Workday roles the cloud run had missed, without emailing.", file=sys.stderr)
    mac_seeded |= {c for c, b in from_mac.items() if b["answered"]}
    if not args.no_ats:
        def us_source(j):
            return YC_BOARD if j.get("yc_board") else WELLFOUND_BOARD if j.get("wellfound") else j["company"]
        # Security titles added to the filter 2026-12-28: likewise, once per source.
        backlog = [j for j in matches if us_source(j) not in title_seeded and newly_tracked_title(j["title"])]
        if backlog and not fresh_state:
            seen.update(job_key(j["company"], j) for j in backlog)
            print(f"Seeding {len(backlog)} existing roles with newly tracked security titles without emailing.",
                  file=sys.stderr)
        title_seeded |= set(registry) & ANSWERED
        if yc:
            title_seeded.add(YC_BOARD)
        if wf and wf_complete:
            title_seeded.add(WELLFOUND_BOARD)
        backlog = [j for j in matches if j.get("us_hub") and not is_us_hub(j)
                   and us_source(j) not in us_wide_seeded]
        if backlog and not fresh_state:
            seen.update(job_key(j["company"], j) for j in backlog)
            print(f"Seeding {len(backlog)} existing startup roles elsewhere in the US without emailing.",
                  file=sys.stderr)
        us_wide_seeded |= hubs & ANSWERED
        if yc:
            us_wide_seeded.add(YC_BOARD)
        if wf and wf_complete:
            us_wide_seeded.add(WELLFOUND_BOARD)
    # Role types newly tracked (e.g. product management): absorb their backlog silently.
    role_new = set(ROLE_TYPES) - load_role_seeded(args.state)
    if role_new and not fresh_state and not args.no_ats:
        backlog = [j for j in matches if j.get("role") in role_new]
        seen.update(job_key(j["company"], j) for j in backlog)
        print(f"Seeding {len(backlog)} existing {'/'.join(sorted(role_new))} roles without emailing.",
              file=sys.stderr)
    # Europe roles were board-only until 2026-12 (London only before that). The first run that
    # emails them records the roles already open silently, so only new postings get emailed.
    europe_seeded = bool(_read_state(args.state).get("europe_seeded"))
    if not europe_seeded and not fresh_state and not args.no_ats:
        backlog = [j for j in matches if j.get("london")]
        seen.update(job_key(j["company"], j) for j in backlog)
        print(f"Seeding {len(backlog)} existing Europe roles without emailing.", file=sys.stderr)
    europe_seeded = europe_seeded or not args.no_ats
    # Companies newly added to companies.yaml: absorb their current roles silently too,
    # so adding a big board (Amazon, Oracle, ...) doesn't email hundreds of old listings.
    if not args.no_ats:
        company_new = set(registry) - company_seeded
        if company_new and not fresh_state:
            backlog = [j for j in matches if j["company"] in company_new]
            seen.update(job_key(j["company"], j) for j in backlog)
            print(f"Seeding {len(backlog)} existing roles for {len(company_new)} newly added "
                  f"company board(s) without emailing.", file=sys.stderr)
        # Only once a board actually returned roles: a flaky board (Apple) that comes back empty
        # on its first scan would otherwise have its whole backlog emailed on the next run.
        # Any role counts, not just matching ones: otherwise the first matching role at a company
        # with none so far would itself be recorded silently instead of emailed.
        company_seeded |= set(registry) & ANSWERED
        # The YC board counts as one source: its current roles are recorded silently once.
        if YC_BOARD not in company_seeded and not fresh_state:
            backlog = [j for j in matches if j.get("yc_board")]
            seen.update(job_key(j["company"], j) for j in backlog)
            print(f"Seeding {len(backlog)} existing YC jobs-board roles without emailing.", file=sys.stderr)
        if any(j.get("yc_board") for j in matches):
            company_seeded.add(YC_BOARD)
        # Wellfound likewise: recorded silently the first time it returns any roles.
        # Wellfound likewise, but only after a complete (unblocked) pass, so a partial first
        # scan can't leave part of the backlog to be emailed as "new" later.
        wf_jobs = [j for j in matches if j.get("wellfound")]
        if WELLFOUND_BOARD not in company_seeded and not fresh_state:
            seen.update(job_key(j["company"], j) for j in wf_jobs)
            print(f"Seeding {len(wf_jobs)} existing Wellfound roles without emailing.", file=sys.stderr)
        if wf_jobs and wf_complete:
            company_seeded.add(WELLFOUND_BOARD)
        # Wellfound gives real posting dates: a role first seen now but posted weeks ago
        # (surfaced by a startup's full jobs page) isn't new, so it's recorded silently.
        old = (dt.datetime.now(dt.timezone.utc)
               - dt.timedelta(days=WELLFOUND_EMAIL_DAYS)).strftime("%Y-%m-%d")
        seen.update(job_key(j["company"], j) for j in wf_jobs if (j.get("posted") or "")[:10] < old)
    new_jobs = [j for j in matches if job_key(j["company"], j) not in seen]

    # Contract platforms (Mercor, micro1, ...): absorb each one's current listings
    # silently the first time it answers, then email only new postings.
    contract_jobs, contract_seeded = [], load_contract_seeded(args.state)
    only = [p.strip() for p in (args.contract_platforms or "").split(",") if p.strip()]
    if not args.no_ats or only:
        contract_jobs, answered, _failed = contracts.gather(only or None)
        new_platforms = set(answered) - contract_seeded
        if new_platforms and not fresh_state:
            backlog = [j for j in contract_jobs if j["company"] in new_platforms]
            seen.update(contract_key(j) for j in backlog)
            print(f"Seeding {len(backlog)} existing contract openings for {len(new_platforms)} newly "
                  f"tracked platform(s) without emailing.", file=sys.stderr)
        contract_seeded |= set(answered)
    contract_jobs = [j for j in contract_jobs if not too_old(j)]
    new_contracts = [j for j in contract_jobs if contract_key(j) not in seen]
    # The Mac run's finds (LinkedIn, micro1) never reach CI's board on their own: push them.
    if (li_found is not None or only) and not args.dry_run:
        local = [j for j in contract_jobs if j["company"] in set(answered) & contracts.LOCAL_ONLY] if only else []
        publish_linkedin(li_found or [], local if only and set(only) <= set(answered) else None)
    if args.dump_matches:
        # board.py builds the hosted board from this file; contract=True puts them in their own section.
        with open(args.dump_matches, "w") as f:
            json.dump(matches + [{**j, "contract": True} for j in contract_jobs], f)

    # Recently funded startups (pre-seed to Series C), for messaging founders.
    # Updates funding.json; returns rounds new since the last run.
    new_funded = []
    if not args.no_ats and not args.dry_run:
        try:
            new_funded = funding.update()
            print(f"Funding: {len(new_funded)} new round(s).", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - never let this break the job alerts
            print(f"Funding step failed: {e}", file=sys.stderr)

    lab_updates, lab_state = [], None
    if not args.no_ats:
        labs = load_lab_watch()
        if labs:
            lab_updates, lab_state = check_labs(labs, _read_state(args.state).get("lab_watch", {}))
            print(f"Watched {len(labs)} academic lab page set(s); {len(lab_updates)} changed.", file=sys.stderr)

    if args.dry_run:
        print(render_email(new_jobs or matches, lab_updates, new_contracts or contract_jobs))
        if lab_state:
            for k, v in lab_state.items():
                print(f"[lab] {k}: {len(v)} hiring line(s)", *(f"\n    - {l}" for l in v[:5]), file=sys.stderr)
        print(f"\n[dry-run] {len(new_jobs)} new / {len(matches)} total matching, {len(new_contracts)} new / "
              f"{len(contract_jobs)} contract openings. No email, no state change.", file=sys.stderr)
        return

    # Queue what's new; email the queue as one digest at most twice a day (EMAIL_SLOTS).
    qpath = queue_path(args.state)
    queue = load_queue(qpath)
    if fresh_state and not args.email_first_run:
        # First ever run: seed state silently, don't blast every existing listing.
        print("First run: seeding state without emailing (use --email-first-run to email current snapshot).", file=sys.stderr)
    else:
        queue["jobs"].update({job_key(j["company"], j): j for j in new_jobs})
        queue["contracts"].update({contract_key(j): j for j in new_contracts})
        queue["labs"].update({f"{u['name']}|{u['url']}": u for u in lab_updates})
        queue["funded"].update({f"{r['company']}|{r.get('round', '')}|{r.get('date', '')}": r for r in new_funded})
    q_jobs, q_contracts = list(queue["jobs"].values()), list(queue["contracts"].values())
    q_labs, q_funded = list(queue["labs"].values()), list(queue["funded"].values())
    now = dt.datetime.now(dt.timezone.utc)
    email_failed = False
    if not (q_jobs or q_contracts or q_labs or q_funded):
        print("No email (nothing new queued).", file=sys.stderr)
    elif not (args.email_now or args.email_first_run or email_due(queue, now)):
        print(f"Queued for the next digest ({EMAIL_SLOTS} {EMAIL_TZ}): {len(q_jobs)} listing(s), "
              f"{len(q_contracts)} contract(s), {len(q_labs)} lab update(s), {len(q_funded)} funded.", file=sys.stderr)
    else:
        parts = [f"{len(q_jobs)} new listing(s)"] if q_jobs or not (q_contracts or q_funded) else []
        if q_contracts:
            parts.append(f"{len(q_contracts)} contract opening(s)")
        if q_labs:
            parts.append(f"{len(q_labs)} lab hiring update(s)")
        if q_funded:
            parts.append(f"{len(q_funded)} newly funded startup(s)")
        subject = f"{EMAIL_TITLE}: {', '.join(parts)}"
        try:
            ok = send_email(subject, render_email(q_jobs, q_labs, q_contracts, q_funded))
        except Exception as e:  # noqa: BLE001
            print(f"ERROR sending email: {re.sub(r'[^ <>:{(]+@[^ <>:})]+', '<address>', str(e))}", file=sys.stderr)
            ok = False
        if ok:
            queue = {"jobs": {}, "contracts": {}, "labs": {}, "funded": {},
                     "recent": remember_emailed(queue, now), "last_sent": now.isoformat()}
        else:
            # Keep the queue so the digest is retried on the next run.
            print("Email failed; the digest stays queued for the next run.", file=sys.stderr)
            email_failed = True
    save_queue(queue, qpath)

    # Update state with everything currently matching.
    for j in matches:
        seen.add(job_key(j["company"], j))
    seen.update(contract_key(j) for j in contract_jobs)
    if lab_state is None and not args.no_ats:
        lab_state = _read_state(args.state).get("lab_watch")
    save_state(seen, args.state, us_seeded, lab_state,
               hub_seeded if not args.no_ats else load_hub_seeded(args.state), contract_seeded,
               company_seeded=company_seeded, europe_seeded=europe_seeded,
               us_wide_seeded=us_wide_seeded, title_seeded=title_seeded, mac_seeded=mac_seeded)
    print(f"State now tracks {len(seen)} job ids.", file=sys.stderr)
    if email_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
