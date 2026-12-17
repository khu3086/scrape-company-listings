"""LinkedIn "we're hiring" posts, found by keyword search through the Monid API.

Many startups (and their founders / engineers) announce openings in LinkedIn posts
before, or instead of, an ATS listing. This runs a handful of keyword searches over
public LinkedIn posts for each resume in RESUMES (Khushi: MLE / SWE; Abhinav:
security / embedded systems), keeps roles in India / remote that fit at least one
resume, drops recruiter and job-alert noise, and emails the posts not seen before,
grouped by resume.

    MONID_API_KEY=monid_live_... python hiring_posts.py            # gated: at most once per --gap-hours
    python hiring_posts.py --force --dry-run --show-dropped         # see what it would keep, no email/state

Endpoint: scrapecreators /linkedin/search-posts via Monid (~$0.00188 per call, 10
posts per page). Default: len(QUERIES) x --pages calls per run (13 x 2 = 26),
once a day (~$0.05/day). Monid is prepaid: when the wallet is empty, calls fail and this
script exits non-zero without touching state.

Files:
  hiring_posts_state.json  seen post ids + last_run (committed by CI for dedup)
  hiring_posts.json        kept posts from the last KEEP_DAYS days (for the board)
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time

import requests
import yaml

import scrape  # reuse the engineering / location rules, .env loader and Gmail sender

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_JSON = os.path.join(HERE, "hiring_posts_state.json")
POSTS_JSON = os.path.join(HERE, "hiring_posts.json")

API = "https://api.monid.ai/v1"
PROVIDER, ENDPOINT = "scrapecreators", "/linkedin/search-posts"

# One entry per resume. `queries` are the searches run for it (phrased the way people
# write hiring posts); `role` is matched against the top of each post (where the role
# title sits) to decide which resumes a post fits. A post found by one resume's query
# can fit another. Edit freely.
RESUMES = [
    {
        "key": "khushi-mle", "label": "Khushi — MLE resume",
        "queries": ["we're hiring ML engineer India", "hiring AI engineer Bengaluru",
                    "we're hiring LLM engineer", "hiring MLOps engineer India"],
        # ML / LLM / inference roles (TensorRT, Triton, RAG, Whisper fine-tuning, agents)
        "role": re.compile(
            r"\b(ml|machine learning|ai|genai|gen ?ai|llms?|mlops|deep learning|inference|"
            r"nlp|computer vision|applied scientist|data scientist|agentic)\b", re.I),
        "needs_eng": True,
    },
    {
        "key": "khushi-swe", "label": "Khushi — SWE resume",
        "queries": ["hiring founding engineer Bangalore", "hiring backend engineer startup Bangalore",
                    "we're hiring software engineer remote India"],
        # Backend / full-stack / platform / agents (FastAPI, Spring, OCI/K8s control plane)
        "role": re.compile(
            r"\b(software|backend|back[- ]end|full[- ]?stack|sde|swe|platform|founding|"
            r"forward[- ]deployed|ai engineer|agents?|cloud|microservices?|python|java|golang|go)\b",
            re.I),
        "needs_eng": True,
        "exclude": re.compile(
            r"\b(qa|sdet|test engineer|embedded|firmware|hardware|pcb|vlsi|mechanical|civil)\b", re.I),
    },
    {
        "key": "abhinav-security", "label": "Abhinav — Security engineer resume",
        "queries": ["we're hiring security engineer Bangalore", "hiring product security engineer India",
                    "hiring offensive security engineer India"],
        # Platform / product / network / offensive security, VAPT, reverse engineering
        "role": scrape.SECURITY_RE,
        "exclude": scrape.NOT_SECURITY_RE,
    },
    {
        "key": "abhinav-systems", "label": "Abhinav — Systems & embedded resume",
        "queries": ["hiring embedded Linux engineer Bangalore", "hiring firmware security engineer India",
                    "hiring systems software engineer Bangalore"],
        # Embedded Linux / Yocto / kernel / Secure Boot / OTA / edge devices
        "role": re.compile(
            r"\b(embedded|firmware|linux|kernel|yocto|bsp|device drivers?|systems? software|"
            r"platform security|secure boot|iot|edge devices?|ota)\b", re.I),
        "needs_eng": True,
    },
]
QUERIES = list(dict.fromkeys(q for r in RESUMES for q in r["queries"]))
DATE_WINDOW = "last-week"   # Google-indexed date filter; dedup handles the overlap
KEEP_DAYS = 30              # hiring_posts.json window
SEEN_TTL_DAYS = 60          # forget seen ids after this (posts older than the window anyway)

# --- filters ------------------------------------------------------------------

# The post has to actually announce an opening, not just mention hiring.
HIRING_RE = re.compile(
    r"(we(?:'|’)?re|we are|is|are|now|currently|actively) (?:#)?hiring|#hiring\b|"
    r"\bhiring (?:a|an|for|our|\d+)\b|join (?:our|the|my) team|open (?:roles?|positions?)|"
    r"(?:we(?:'|’)?re|we are) looking for (?:a|an)\b|looking to hire|job opening|"
    r"come build with us|apply (?:now|here|today)|"
    r"^\W*(?:now )?hiring\b|\bhiring\s*[:|!–-]",   # "🚀 Hiring: Embedded Engineer"
    re.I)

# Recruiters, job boards, alert accounts, training institutes.
NOISE_AUTHOR_RE = re.compile(
    r"job|careers?\b|recruit|staffing|placements?\b|consult|talent|\bhr\b|manpower|"
    r"freshers?\b|academy|institute|training|hiring|infosol|\bglobal\b|services?\b|"
    r"world solutions|fastorial|\bhunt\b",
    re.I)
NOISE_TEXT_RE = re.compile(
    r"\bjob alert\b|\bfreshers?\b|\b20(2[0-9]) batch\b|\bcourse\b|\bcertification\b|"
    r"\bbootcamp\b|\bregistration fee\b|\b(our|a) client\b|\bon behalf of\b|"
    r"\bpartnering with\b|\b\d+ (?:new )?(?:engineering |tech )?roles? (?:that )?opened\b|"
    r"\bnew roles in\b|\bimmediate joiners? only\b|"
    r"\b(?:for|by) (?:one of )?our (?:\w+ )?clients?\b|\bmandated\b|"
    r"\bsharing (?:\w+ )?roles\b|\bopenings worth\b|\bhiring list\b|"
    r"\bcompanies (?:that are )?(?:actively )?hiring\b",
    re.I)

# Staffing agencies, third-party recruiters and job-sharing accounts. An in-house post
# reads "we're hiring for my team"; these read like a requisition forwarded for a client.
AGENCY_RE = re.compile(
    r"\bnotice period\b|\bimmediate(?:ly)? (?:joiners?|joining|hiring|to \d+ days)\b|"
    r"\bserving (?:their |your )?notice\b|\bjoin immediately\b|"
    r"\bclient\s*:|\bclient (?:location|deployment|site|place|requirement)|\bc2h\b|\bcontract(?:ual)?(?: to hire| w2| duration| position| role|"
    r" opportunity| basis)\b|employment type:?\s*contract|#contract\b|\bw2\b|\b1099\b|"
    r"\bbudget\b|face[- ]to[- ]face interview|interview drive|\bwalk[- ]?in\b|"
    r"\bdear connections\b|\bhello connections\b|\bmega hiring\b|"
    r"\bcompany\s*:\s*\S|follow (?:\S+ ){0,3}for more|comment (?:below|\"?interested)|"
    r"apply link (?:is )?in (?:the )?(?:first )?comment|whatsapp (?:channel|group)|"
    r"download on (?:android|ios)|listing opportunities|\$\d+\s*[–-]\s*\$?\d+\s*/\s*h(?:ou)?r|"
    r"\bthey(?:'|’)?re looking for\b|\bthey are looking for\b|"
    r"\b(?:at|for|with) an? (?:leading|reputed|well[- ]known|fast[- ]growing|well[- ]funded|"
    r"product[- ]based|top|global|mnc|startup)\b|"
    r"\bhiring for an? (?:amazing|exciting|great)\b|"
    r"\binterested\? dm\b|\bshared by\b|"
    r"\b(?:aditi consulting|teksystems|randstad|adecco|quess|teamlease|xpheno|careernet|"
    r"collabera|allegis|kelly services|michael page|antal|ciel hr|people ?prime|"
    r"tech and grow)\b",
    re.I)

# Target: 1-5 years of experience. "N+ yrs" / "N-M years" / "YOE: N".
YEARS_RE = re.compile(
    r"\b(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*(\d{1,2})\s*\+?\s*)?(?:yrs?|years?|yoe)\b"
    r"|\byoe\s*[:\-]?\s*(\d{1,2})\b",
    re.I)
NEW_GRAD_RE = re.compile(
    r"\bintern(?:ship)?s?\b|\bgraduates? only\b|\b20\d\d (?:and 20\d\d )?(?:grads?|graduates|"
    r"pass[- ]?outs?|batch)\b|\bfreshers?\b|\bentry[- ]level\b", re.I)
SENIOR_TITLE_RE = re.compile(
    r"\b(engineering managers?|director|vp|vice president|head of|principal|staff engineer|"
    r"architect|cto|lead(?! generation))\b", re.I)
# Remote, but on another region's clock / hiring there only.
FOREIGN_EXTRA_RE = re.compile(
    r"\b(european|us hours|est|pst|cet|eu time ?zones?|(?:us|uk|eu)[- ]based candidates)\b", re.I)
MIN_YEARS_OK, MAX_YEARS_OK = 1, 5


# scrape.US_RE minus the bare word "us" (fine for a location field, but in post
# text it's "join us").
assert "|us|" in scrape.US_RE.pattern
US_PLACE_RE = re.compile(scrape.US_RE.pattern.replace("|us|", "|"), re.I)


def norm_text(t: str) -> str:
    return re.sub(r"\s+", " ", t or "").strip()


def years_range(text: str) -> tuple[int, int | None] | None:
    """(min, max) years asked for: the first "N+ yrs" / "N-M years" / "YOE: N" in
    the post (the requirement line usually comes before any "...for 2 years" story).
    max is None for "N+"."""
    for m in YEARS_RE.finditer(text):
        lo = int(m.group(1) or m.group(3))
        hi = int(m.group(2)) if m.group(2) else None
        if lo <= 20:   # "35 years of excellence" is the company, not the role
            return lo, hi
    return None


def years_reason(text: str) -> str | None:
    """Drop roles outside 1-5 yrs: asks more than 5 ("6+", "6-8"), is a senior band
    starting at 5 ("5-12"), or is for freshers / interns ("0-1 years")."""
    yr = years_range(text)
    if yr:
        lo, hi = yr
        if lo > MAX_YEARS_OK or (lo == MAX_YEARS_OK and hi is not None and hi >= 8):
            return f"needs {lo}+ yrs"
        if hi is not None and hi < MIN_YEARS_OK:
            return "fresher role"
    if NEW_GRAD_RE.search(text[:300]):
        return "intern / fresher role"
    return None


def location_ok(text: str) -> bool:
    """India mentioned, or remote with no foreign-only scoping."""
    if scrape.INDIA_RE.search(text):
        return not FOREIGN_EXTRA_RE.search(text)
    remote = re.search(r"\bremote\b", text, re.I) or scrape.HOME_BASED_RE.search(text)
    if not remote:
        return False
    if FOREIGN_EXTRA_RE.search(text) or US_PLACE_RE.search(text):
        return False
    return bool(scrape.GLOBAL_RE.search(text)) or not scrape.FOREIGN_RE.search(text)


def fits(head: str) -> list[str]:
    """Keys of the resumes whose role pattern matches the post's opening text."""
    out = []
    for r in RESUMES:
        if not r["role"].search(head):
            continue
        if r.get("needs_eng") and not (scrape.ENGINEERING_RE.search(head)
                                       or re.search(r"scientist", head, re.I)):
            continue
        if r.get("exclude") and r["exclude"].search(head):
            continue
        out.append(r["key"])
    return out


def classify(post: dict) -> tuple[str | None, list[str]]:
    """Return (drop reason or None to keep, keys of the resumes the post fits)."""
    text = norm_text(post.get("description"))
    author = (post.get("author") or {}).get("name") or ""
    if not HIRING_RE.search(text):
        return "not a hiring post", []
    if NOISE_AUTHOR_RE.search(author):
        return "recruiter / job-board author", []
    if NOISE_TEXT_RE.search(text):
        return "agency / alert / course text", []
    if AGENCY_RE.search(text):
        return "agency / staffing / job-share", []
    # The role title sits near the top; deeper down, "engineering" / "platform" show
    # up in every GTM or founder's-office post too.
    matched = fits(text[:250])
    if not matched:
        return "fits no resume", []
    if not location_ok(text):
        return "not India / remote", matched
    why = years_reason(text)
    if why:
        return why, matched
    # Leadership title near the hiring phrase (first 200 chars), not anywhere in the post.
    if SENIOR_TITLE_RE.search(text[:200]):
        return "leadership role", matched
    return None, matched


def known_company(post: dict, names: list[tuple[str, re.Pattern]]) -> str | None:
    """A tracked company is the one hiring: it's the author, or the post says
    "<Name> is hiring" / "hiring at <Name>" / "join <Name>". A bare mention
    ("experience with LangChain") doesn't count."""
    author = (post.get("author") or {}).get("name") or ""
    text = norm_text(post.get("description"))
    for name, pat in names:
        if pat.fullmatch(author.strip()):
            return name
        n = pat.pattern
        if re.search(n + r"(?:'s)? (?:is|are) (?:#)?hiring|\b(?:at|join|joining) " + n, text, re.I):
            return name
    return None


def load_company_names() -> list[tuple[str, re.Pattern]]:
    with open(os.path.join(HERE, "companies.yaml")) as f:
        doc = yaml.safe_load(f) or {}
    names = set(doc.get("companies") or {}) | set(doc.get("unresolved") or [])
    # Skip short names and ordinary words ("Catch", "Framework") that would tag
    # unrelated posts.
    generic = {"castle", "parrot", "replicate", "previse", "pronto", "framework",
               "signal", "subject", "linkedin"}
    out = []
    for n in sorted(names, key=len, reverse=True):
        if len(n) < 5 or n.lower() in generic:
            continue
        out.append((n, re.compile(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", re.I)))
    return out


# --- Monid --------------------------------------------------------------------

class MonidError(RuntimeError):
    pass


def search(key: str, query: str, cursor: str | None = None) -> dict:
    params = {"query": query, "date_posted": DATE_WINDOW}
    if cursor:
        params["cursor"] = cursor
    for attempt in range(3):
        try:
            r = requests.post(
                f"{API}/run",
                headers={"Authorization": f"Bearer {key}"},
                json={"provider": PROVIDER, "endpoint": ENDPOINT, "input": {"queryParams": params}},
                timeout=90,
            )
        except requests.RequestException as e:
            err = str(e)
        else:
            if r.status_code in (200, 202):
                res = r.json()
                if r.status_code == 202:   # async fallback: poll
                    res = poll(key, res["runId"])
                http = (res.get("providerResponse") or {}).get("httpStatus", 200)
                if res.get("status") == "COMPLETED" and http < 400:
                    return res
                err = f"run {res.get('status')} provider HTTP {http}"
            elif r.status_code in (401, 402, 403):
                # Bad key or empty wallet: retrying won't help.
                raise MonidError(f"HTTP {r.status_code}: {r.text[:200]}")
            else:
                err = f"HTTP {r.status_code}: {r.text[:200]}"
        time.sleep(5 * (attempt + 1))
    raise MonidError(f"{query!r}: {err}")


def poll(key: str, run_id: str, timeout: int = 120) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        res = requests.get(f"{API}/runs/{run_id}",
                           headers={"Authorization": f"Bearer {key}"}, timeout=30).json()
        if res.get("status") in ("COMPLETED", "FAILED"):
            return res
        time.sleep(4)
    raise MonidError(f"run {run_id} timed out")


def balance(key: str) -> float | None:
    try:
        r = requests.get(f"{API}/wallet/balance",
                         headers={"Authorization": f"Bearer {key}"}, timeout=20)
        return float(r.json()["balance"]["value"])
    except Exception:  # noqa: BLE001 - informational only
        return None


# --- state --------------------------------------------------------------------

def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def post_id(post: dict) -> str:
    return post.get("activityUrn") or post.get("url") or ""


def text_key(post: dict) -> str:
    """Same announcement reposted / cross-posted -> same key."""
    t = re.sub(r"[^a-z0-9]", "", norm_text(post.get("description")).lower())[:160]
    return hashlib.sha1(t.encode()).hexdigest()[:16]


def render_email(posts: list[dict]) -> str:
    """One section per resume; a post that fits several resumes is listed under the
    first and marked "also fits" the others."""
    labels = {r["key"]: r["label"] for r in RESUMES}
    lines = [f"{len(posts)} new LinkedIn hiring post(s), India / remote, grouped by resume.", ""]
    for r in RESUMES:
        section = [p for p in posts if p["for"] and p["for"][0] == r["key"]]
        if not section:
            continue
        lines += [f"=== {r['label']} ({len(section)}) ===", ""]
        for p in section:
            tag = f"  [tracked: {p['company']}]" if p.get("company") else ""
            also = [labels[k] for k in p["for"][1:]]
            lines += [
                f"* {p['author']} — {p['date']}{tag}",
                f"  {p['text'][:400]}{'…' if len(p['text']) > 400 else ''}",
                *([f"  also fits: {', '.join(also)}"] if also else []),
                f"  {p['url']}",
                "",
            ]
    lines.append("Found by keyword search (hiring_posts.py). Edit QUERIES there to change what's searched.")
    return "\n".join(lines)


# --- main ---------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--pages", type=int, default=2, help="result pages per query (10 posts each)")
    ap.add_argument("--gap-hours", type=float, default=20,
                    help="skip unless the last run was at least this long ago")
    ap.add_argument("--force", action="store_true", help="ignore --gap-hours")
    ap.add_argument("--dry-run", action="store_true", help="no email, no state/file writes")
    ap.add_argument("--no-email", action="store_true", help="update state but don't email")
    ap.add_argument("--show-dropped", action="store_true", help="print each dropped post and why")
    ap.add_argument("--save-raw", metavar="FILE", help="also write the fetched posts to FILE")
    ap.add_argument("--replay", metavar="FILE",
                    help="filter posts saved with --save-raw instead of calling Monid "
                         "(free; implies --dry-run --force)")
    args = ap.parse_args()

    if args.replay:
        args.dry_run = args.force = True
    scrape.load_dotenv()
    key = os.environ.get("MONID_API_KEY", "").strip()
    if not key and not args.replay:
        print("MONID_API_KEY not set; skipping hiring-posts search.", file=sys.stderr)
        return 0

    state = load_json(STATE_JSON, {})
    seen: dict[str, str] = state.get("seen", {})
    seen_text: dict[str, str] = state.get("seen_text", {})
    now = dt.datetime.now(dt.timezone.utc)
    if state.get("last_run") and not args.force:
        ago = now - dt.datetime.fromisoformat(state["last_run"])
        if ago < dt.timedelta(hours=args.gap_hours):
            print(f"hiring_posts: last run {ago.total_seconds() / 3600:.1f}h ago "
                  f"(< {args.gap_hours}h); skipping.", file=sys.stderr)
            return 0

    # Fetch. Any Monid failure aborts before state is touched, so the next run retries.
    raw: dict[str, dict] = {}
    cost = 0.0
    calls = 0
    try:
        for q in ([] if args.replay else QUERIES):
            cursor = None
            for _ in range(args.pages):
                res = search(key, q, cursor)
                calls += 1
                cost += ((res.get("billing") or {}).get("reportedCost") or {}).get("value", 0) / 1e6
                out = res.get("output") or {}
                for p in out.get("posts") or []:
                    raw.setdefault(post_id(p), p)
                cursor = out.get("cursor")
                if not cursor or not out.get("posts"):
                    break
    except MonidError as e:
        print(f"ERROR: Monid search failed after {calls} call(s): {e}", file=sys.stderr)
        return 1
    if args.replay:
        raw = load_json(args.replay, {})
    if args.save_raw:
        with open(args.save_raw, "w") as f:
            json.dump(raw, f)

    names = load_company_names()
    kept, drops = [], {}
    run_texts = set()
    for pid, p in raw.items():
        reason, matched = classify(p)
        tk = text_key(p)
        if reason is None and (tk in run_texts):
            reason = "duplicate text"
        if reason:
            drops[reason] = drops.get(reason, 0) + 1
            if args.show_dropped:
                print(f"  drop [{reason}] {(p.get('author') or {}).get('name')}: "
                      f"{norm_text(p.get('description'))[:120]}", file=sys.stderr)
            continue
        run_texts.add(tk)
        kept.append({
            "id": pid,
            "text_key": tk,
            "date": (p.get("datePublished") or "")[:10],
            "author": (p.get("author") or {}).get("name") or "?",
            "author_url": (p.get("author") or {}).get("url") or "",
            "text": norm_text(p.get("description")),
            "url": p.get("url") or "",
            "company": known_company(p, names),
            "for": matched,
        })

    new = [k for k in kept if k["id"] not in seen and k["text_key"] not in seen_text]
    new.sort(key=lambda k: k["date"], reverse=True)
    new.sort(key=lambda k: k["company"] is None)  # tracked companies first, then newest

    print(f"hiring_posts: {calls} calls (${cost:.4f}), {len(raw)} posts, kept {len(kept)}, "
          f"new {len(new)}; dropped {sum(drops.values())}: "
          + ", ".join(f"{r} {n}" for r, n in sorted(drops.items(), key=lambda x: -x[1])),
          file=sys.stderr)
    for k in new:
        tag = f" [tracked: {k['company']}]" if k["company"] else ""
        print(f"  NEW {k['date']} [{','.join(k['for'])}] {k['author']}{tag}: "
              f"{k['text'][:140]}\n      {k['url']}")

    if args.dry_run:
        bal = balance(key) if key else None
        if bal is not None:
            print(f"Monid balance: ${bal:.4f}", file=sys.stderr)
        return 0

    if new and not args.no_email:
        subject = f"[hiring posts] {len(new)} new LinkedIn hiring post(s)"
        if not scrape.send_email(subject, render_email(new)):
            return 1   # keep them unseen so the next run emails them

    today = now.date().isoformat()
    cutoff = (now - dt.timedelta(days=SEEN_TTL_DAYS)).date().isoformat()
    for k in kept:
        seen.setdefault(k["id"], today)
        seen_text.setdefault(k["text_key"], today)
    state = {
        "last_run": now.isoformat(timespec="seconds"),
        "seen": {i: d for i, d in seen.items() if d >= cutoff},
        "seen_text": {i: d for i, d in seen_text.items() if d >= cutoff},
    }
    with open(STATE_JSON, "w") as f:
        json.dump(state, f, indent=0, sort_keys=True)

    # Rolling file of recent kept posts, for the board.
    keep_cut = (now - dt.timedelta(days=KEEP_DAYS)).date().isoformat()
    prev = {p["id"]: p for p in load_json(POSTS_JSON, []) if p.get("date", "") >= keep_cut}
    for k in kept:
        prev.setdefault(k["id"], {**k, "first_seen": today})
    with open(POSTS_JSON, "w") as f:
        json.dump(sorted(prev.values(), key=lambda p: p["date"], reverse=True), f, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
