#!/usr/bin/env python3
"""Personal job board: every opening the watcher currently tracks, ranked
against profile.yaml, with Apply links and an application tracker.

    python board.py              # scan all boards (~8 min), build, serve, open browser
    python board.py --no-scan    # re-rank the last scan (after editing profile.yaml)
    python board.py --no-serve   # just write board.html

Served at http://localhost:8765. Statuses (saved / applied / interviewing / ...)
are written to applications.json, so they survive rebuilds. Opened directly as a
file, the page falls back to the browser's localStorage.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

import contracts
import scrape

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE = f"{HERE}/profile.yaml"
JOBS_CACHE = f"{HERE}/board_jobs.json"
SEEN = f"{HERE}/board_seen.json"
APPS = f"{HERE}/applications.json"
OUT = f"{HERE}/board.html"
INTERVIEW = f"{HERE}/interview.json"
WATCH = f"{HERE}/watchlist.json"
LINKEDIN_JOBS = f"{HERE}/linkedin_jobs.json"  # roles the Mac-only LinkedIn run found (pushed by scrape.py)
COMPANIES = f"{HERE}/companies.json"  # every tracked company: what they do, stage, last round, founders ("Companies" tab)
NOJOB = f"{HERE}/nojob.json"   # companies with no scrapeable job board: LinkedIn page + stage ("No job board" tab)   # hand-picked startups (LinkedIn page + total raised) shown in the Recently funded tab   # interview question bank shown in the "Interview prep" tab
PORT = 8765
BLR_RE = re.compile(r"bengaluru|bangalore", re.I)


def scan():
    reg = scrape.load_registry()
    print(f"Scanning {len(reg)} companies (takes several minutes)...", file=sys.stderr)
    jobs = scrape.gather_matches(reg, h1b_sponsors=scrape.load_h1b_sponsors(),
                                 hub_companies=scrape.load_us_hub_companies(reg))
    yc = scrape.gather_yc_board(reg)
    scrape.load_wellfound_cache(scrape.STATE_JSON)  # read-only: board.py doesn't save state
    wf, _ = scrape.gather_wellfound_board(reg, exclude={j["company"] for j in yc})
    jobs += yc + wf
    contract_jobs, _, _ = contracts.gather()
    jobs += [{**j, "contract": True} for j in contract_jobs]
    with open(JOBS_CACHE, "w") as f:
        json.dump(jobs, f)
    return jobs


class _RoleRule:
    """Matches titles of one role type; has .search() like a compiled regex."""
    def __init__(self, role):
        self.role = role

    def search(self, title):
        return scrape.role_type(title) == self.role


def _rules(profile, section):
    """[(label, weight, matcher)]. A rule has a title regex (`re`) or a role type (`role`,
    e.g. security), which reuses the scraper's own test so the two can't drift apart."""
    return [(r["label"], int(r["weight"]), _RoleRule(r["role"]) if "role" in r else re.compile(r["re"], re.I))
            for r in profile.get(section) or []]


def score(title, region, locations, profile, rules, focus=False, sector=""):
    """Profile fit from the job title, 0-100.

    Core skills and general skills each stack with diminishing returns (the strongest
    match counts in full, every further match counts stack_factor of its weight) and
    are capped at core_cap / general_cap. Then a company boost (focus_boost for
    focus_companies / research labs, or sector_boost for the company's sector in
    companies.json; the larger one, only for roles that matched a skill), seniority and
    off-profile adjustments, and the location bonus. Clamped to 0-100."""
    hits = {"skills": [], "general_skills": []}
    adj, why, warn = 0, [], []
    for section, items in rules.items():
        for label, w, rx in items:
            if not rx.search(title):
                continue
            if section in hits:
                hits[section].append(w)
                why.append(label)
            else:
                adj += w
                if w < 0:
                    warn.append(label)
    k = float(profile.get("stack_factor", 1.0))

    def stacked(ws):
        ws = sorted(ws, reverse=True)
        return round(ws[0] + k * sum(ws[1:])) if ws else 0

    core, general = stacked(hits["skills"]), stacked(hits["general_skills"])
    if "general_skills" in rules:
        pts = min(core, int(profile.get("core_cap", 55))) + min(general, int(profile.get("general_cap", 30)))
    else:
        pts = min(core, int(profile.get("skill_cap", 100)))
    # Engineering / science roles at companies in the profile's field.
    if (core or general) and not any(w in warn for w in ("Non-eng / support", "Hardware")):
        boost, reason = 0, ""
        if focus:
            boost, reason = int(profile.get("focus_boost", 0)), "Company in your field"
        sb = int((profile.get("sector_boost") or {}).get(sector, 0))
        if sb > boost:
            boost, reason = sb, f"Company sector: {sector}"
        if boost:
            pts += boost
            why.append(reason)
    pts += adj
    bonus = profile.get("location_bonus") or {}
    pts += int(bonus.get(region, 0))
    if region == "india" and any(BLR_RE.search(l) for l in locations):
        pts += int(bonus.get("bengaluru", 0))
    return max(0, min(100, pts)), why, warn


FDE_RE = re.compile(r"forward[- ]?deployed|deployment (engineer|strategist)|\bfde\b", re.I)


def kind_of(j):
    """engineering | fde | science | security | product (board filter)."""
    # From the title first: LinkedIn roles are saved with the label they had when found.
    role = scrape.role_type(j["title"]) or j.get("role") or "engineering"
    return "fde" if FDE_RE.search(j["title"]) else role


def funded_rows(profile, path=None):
    """Recently funded startups from funding.json, each tagged with the areas of the
    profile it fits (profile.yaml `funding_fit`). Only the board uses the fit; the
    email lists every round."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "funding.json")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        state = json.load(f) or {}
    rounds, rejected = state.get("rounds", {}), state.get("rejected", {})
    areas = [(a["label"], re.compile(a["re"], re.I)) for a in profile.get("funding_fit") or []]
    out = []
    for key, r in rounds.items():
        if f"{key}|{r['round']}" in rejected:  # re-dated old news etc. (funding.py)
            continue
        text = f"{r['company']} {r.get('headline', '')}"
        fit = [label for label, rx in areas if rx.search(text)]
        out.append({**r, "key": "fund|" + key, "fit": fit})
    out.sort(key=lambda r: (r["date"], r["first_seen"]), reverse=True)
    # Hand-picked startups the funding news feed never picked up (watchlist.json).
    try:
        with open(WATCH) as f:
            watch = json.load(f).get("companies", [])
    except (OSError, ValueError):
        watch = []
    have = {re.sub(r"[^a-z0-9]", "", r["company"].lower()) for r in out}
    for w in watch:
        k = re.sub(r"[^a-z0-9]", "", w["company"].lower())
        if k in have:
            continue
        q = urllib.parse.quote(w["company"])
        text = f"{w['company']} {w.get('focus', '')}"
        out.append({"company": w["company"], "key": "watch|" + k, "watch": True, "round": "watch",
                    "category": w.get("category", ""), "amount_m": w.get("total_m"),
                    "total_text": w.get("total_text", ""), "latest": w.get("latest", ""),
                    "headline": w.get("focus", ""), "date": "", "first_seen": "", "india": bool(w.get("india")),
                    "founders": [], "sources": [w["source"]] if w.get("source") else [],
                    "links": {"company_linkedin": w.get("linkedin") or "",
                              "linkedin": f"https://www.linkedin.com/search/results/people/?keywords={q}%20founder",
                              "x": f"https://x.com/search?q={q}%20founder&f=user",
                              "web": w.get("website") or f"https://www.google.com/search?q={q}"},
                    "fit": [label for label, rx in areas if rx.search(text)]})
    return out


# Contract platforms rewrite pay text in titles ("... ($80/hr)" -> "... ($80/hr, top
# experts earn $1,600+/week)"), which made a renamed listing look new. First-seen
# dates are also looked up under the title with pay text and the Ethos prefix removed.
_PAY_RE = re.compile(r"\s*\([^)]*(\$|/hr|/week|per hour)[^)]*\)", re.I)


def _stable_key(key):
    k = _PAY_RE.sub("", key)
    k = re.sub(r"\|expert opportunity\s*-\s*", "|", k)
    return re.sub(r"\s+", " ", k).strip()


_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def _last_event(text):
    """Latest 'Mon YYYY' (-> 'YYYY-MM') or bare year (-> 'YYYY') in a stage description, else ''."""
    found = [f"{y}-{_MONTHS.index(m[:3].lower()) + 1:02d}"
             for m, y in re.findall(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(20\d\d)\b", text or "", re.I)]
    if found:
        return max(found)
    years = re.findall(r"\b(20[0-3]\d)\b", text or "")
    return max(years) if years else ""


def emailed_jobs(path=None):
    """(keys in the latest email or waiting for the next one, {key: job} emailed in the last
    week or waiting), from the queue scrape.py keeps."""
    q = scrape.load_queue(path or scrape.queue_path(scrape.STATE_JSON))
    waiting = {**q["jobs"], **{k: {**j, "contract": True} for k, j in q["contracts"].items()}}
    recent = q.get("recent") or {}
    fresh = set(waiting) | {k for k, j in recent.items() if j.get("emailed") == q["last_sent"]}
    return fresh, {**recent, **waiting}


def build(jobs, out=OUT, seen_path=SEEN, funding_path=None, queue_path=None):
    with open(PROFILE) as f:
        profile = yaml.safe_load(f)
    rules = {s: _rules(profile, s) for s in ("skills", "general_skills", "seniority", "off_profile")
             if profile.get(s)}
    focus = {c.lower() for c in profile.get("focus_companies") or []}
    focus |= {c.lower() for c, st in scrape.load_stages().items() if st == "research"}
    stages = scrape.load_stages()
    academic = set(scrape.load_academic())
    try:  # researched sector per company (companies.json) for profile.yaml sector_boost
        with open(COMPANIES) as f:
            sectors = {c["name"].lower(): c.get("sector") or "" for c in json.load(f)}
    except (OSError, ValueError, KeyError, TypeError):
        sectors = {}

    # LinkedIn is scraped only from the Mac (scrape.py --linkedin), which pushes what it finds to
    # linkedin_jobs.json; fold those roles in unless the same posting is already here.
    try:
        with open(LINKEDIN_JOBS) as f:
            pub = json.load(f)
    except (OSError, ValueError):
        pub = {}
    jobs = [j for j in jobs if not scrape.too_old(j)]  # posted 6+ months ago (also catches older LinkedIn / cached files)
    have = {j.get("url") for j in jobs}
    jobs = (list(jobs) + [{**j, "via": "LinkedIn"} for j in pub.get("jobs", []) if j.get("url") not in have]
            + [{**j, "contract": True} for j in pub.get("contracts", []) if j.get("url") not in have])

    # Emailed roles stay on the board for a week even if this scan didn't return them: the
    # posting may have closed, or its board may only have failed (Wellfound often blocks partway).
    fresh, emailed = emailed_jobs(queue_path)
    have = {j.get("url") for j in jobs}
    ids = {scrape.contract_key(j) if j.get("contract") else scrape.job_key(j["company"], j) for j in jobs}
    tracked = scrape.load_registry()  # a company dropped since the email stays dropped
    jobs += [{**j, "gone": True} for k, j in emailed.items()
             if k not in ids and j.get("url") not in have and not scrape.too_old(j)
             and (j["company"] in tracked or j.get("contract") or j.get("yc_board") or j.get("wellfound"))]

    groups = {}
    for j in jobs:
        c = j["company"]
        region = ("contract" if j.get("contract") else "academic" if c in academic else
                  "us_h1b" if j.get("us_h1b") else "us_hub" if j.get("us_hub") else
                  "london" if j.get("london") else "abroad" if j.get("abroad") else "india")
        key = f"{c}|{j['title'].strip().lower()}|{region}"
        g = groups.setdefault(key, {"key": key, "company": c, "title": j["title"].strip(),
                                    "region": region,
                                    "stage": "contract" if j.get("contract") else stages.get(c, "other"),
                                    "url": j["url"], "pay": j.get("pay", ""), "locations": [], "ids": []})
        if j.get("via"):
            g["via"] = j["via"]
        g.setdefault("kind", kind_of(j))
        # A title posted in several places: keep the most recent posting date.
        if (j.get("posted") or "") > g.get("posted", ""):
            g["posted"] = j["posted"]
        loc = (j.get("location") or "").strip() or ("Remote" if j.get("remote") else "")
        if loc and loc not in g["locations"]:
            g["locations"].append(loc)
        id_ = scrape.contract_key(j) if j.get("contract") else scrape.job_key(c, j)
        g["ids"].append(id_)
        if id_ in fresh:
            g["fresh"] = True
        if j.get("gone") and j.get("emailed"):  # found by the day it was emailed, not today
            g["_emailed"] = min(j["emailed"][:10], g.get("_emailed") or "9")
        g["gone"] = g.get("gone", True) and bool(j.get("gone"))

    today = dt.date.today().isoformat()
    seen = {}
    if os.path.exists(seen_path):
        with open(seen_path) as f:
            seen = json.load(f)
    first_build = seen.get("_first_build") or today
    known = seen.get("jobs", {})
    by_stable = dict(seen.get("stable", {}))  # earliest date per pay-stripped title, kept across renames
    for k, v in known.items():
        sk = _stable_key(k)
        by_stable[sk] = min(v, by_stable.get(sk, v))
    for key, g in groups.items():
        if not g["gone"]:
            del g["gone"]
        g["first_seen"] = min(d for d in (known.get(key), by_stable.get(_stable_key(key)),
                                          g.pop("_emailed", None), today) if d)
        known[key] = g["first_seen"]
        g["score"], g["why"], g["warn"] = score(g["title"], g["region"], g["locations"],
                                                profile, rules, g["company"].lower() in focus,
                                                sectors.get(g["company"].lower(), ""))
    with open(seen_path, "w") as f:
        stable = {}
        for k in groups:
            sk = _stable_key(k)
            stable[sk] = min(known[k], by_stable.get(sk, known[k]))
        json.dump({"_first_build": first_build, "jobs": {k: known[k] for k in groups}, "stable": stable}, f)

    rows = sorted(groups.values(), key=lambda g: (-g["score"], g["company"].lower()))
    meta = {"name": profile.get("name", ""), "summary": profile.get("summary", ""),
            "built": dt.datetime.now().strftime("%d %b %Y, %H:%M"),
            "first_build": first_build, "today": today}
    funded = funded_rows(profile, funding_path)
    try:
        with open(INTERVIEW) as f:
            interview = json.load(f)
    except (OSError, ValueError):
        interview = {}
    try:
        with open(NOJOB) as f:
            nojob = json.load(f).get("companies", [])
    except (OSError, ValueError):
        nojob = []
    areas = [(a["label"], re.compile(a["re"], re.I)) for a in profile.get("funding_fit") or []]
    for c in nojob:
        text = " ".join(str(c.get(k) or "") for k in ("company", "focus", "category"))
        c["fit"] = [label for label, rx in areas if rx.search(text)]
        c["funded"] = _last_event(c.get("stage_detail", ""))
    companies = company_rows(rows, nojob, areas)
    add_funded_sectors(funded, companies)
    companies += funded_companies(funded, companies)
    data = json.dumps({"meta": meta, "jobs": rows, "funded": funded, "interview": interview, "nojob": nojob,
                       "companies": companies},
                      separators=(",", ":"))
    with open(TEMPLATE_PATH) as f:
        template = f.read()
    page = template.replace("/*DATA*/null", data.replace("</", "<\\/"))
    page = page.replace("{{NAME}}", html.escape(meta["name"]))
    with open(out, "w") as f:
        f.write(page)
    print(f"Wrote {out}: {len(rows)} openings ({len(jobs)} postings), "
          f"{sum(1 for r in rows if r['score'] >= 50)} scoring 50+.", file=sys.stderr)


# Sector for a funding round with no researched company row, guessed from the headline.
# First match wins, so the narrower sectors come first.
SECTOR_RULES = [
    ("Security", r"secur|cyber|threat|pentest|penetration|\bsoc\b|siem|identity|zero.?trust|fraud|vulnerab|malware|privacy|compliance"),
    ("Hardware & chips", r"\bchips?\b|semiconductor|silicon|photonic|asic|fpga|hardware"),
    ("AI infra & compute", r"inference|\bgpus?\b|compute|data ?cent|mlops|llmops|ai infra|model serving|training data|fine-?tun|vector"),
    ("Robotics & autonomy", r"robot|drone|autonomous|humanoid|self-driving"),
    ("Aerospace & defense", r"defen[cs]e|aerospace|satellite|\bspace\b|military"),
    ("Dev tools", r"developer|devtool|\bcod(e|ing)\b|software engineer|\bapi\b|testing|observability|devops|open.?source"),
    ("Data & databases", r"\bdata\b|database|analytics|warehouse"),
    ("Fintech & payments", r"fintech|payment|\bbank|lending|credit|insur|wealth|invest|trading|crypto|web3|blockchain|neobank|accounting|tax"),
    ("Health & bio", r"health|medic|\bbio|pharma|clinic|drug|\bcare\b|diagnos|hospital|patient|wellness"),
    ("Climate & energy", r"climate|energy|solar|batter|\bev\b|electric vehicle|carbon|clean ?tech|grid"),
    ("Edtech & HR", r"edtech|education|learning|student|\bhr\b|hiring|recruit|talent|payroll|workforce"),
    ("Commerce & logistics", r"commerce|retail|logistic|supply chain|delivery|d2c|marketplace|shopping|freight|fashion|beauty|grocery"),
    ("Consumer", r"consumer|social|gaming|\bgames?\b|media|content|creator|dating|travel|food|music|video"),
    ("AI apps & agents", r"\bai\b|agent|\bllm|genai|generative|artificial intelligence|copilot"),
    ("Enterprise software", r"saas|enterprise|b2b|workflow|\bcrm\b|sales|automation|platform"),
]
_SECTOR_RES = [(name, re.compile(rx, re.I)) for name, rx in SECTOR_RULES]
ROUND_STAGE = {"pre-seed": "pre_seed", "seed": "seed", "series a": "series_a", "series b": "series_b",
               "series c": "series_c"}


def add_funded_sectors(funded, companies):
    """Sector for every funding row: the researched one when the startup is in companies.json,
    else a guess from the headline (SECTOR_RULES)."""
    known = {c["name"].lower(): c.get("sector") for c in companies}
    for f in funded:
        sec = known.get(f["company"].lower())
        if not sec:
            text = " ".join(str(f.get(k) or "") for k in ("headline", "category", "company"))
            sec = next((name for name, rx in _SECTOR_RES if rx.search(text)), "Other")
        f["sector"] = sec


def funded_companies(funded, companies):
    """Recently funded startups that fit the resume (profile funding_fit) or are in security,
    added to the Companies tab so they stay findable after they drop off the funding list."""
    have = {c["name"].lower() for c in companies}
    out = {}
    for f in funded:
        name = f["company"]
        if name.lower() in have or name.lower() in out or f.get("watch"):
            continue
        if not (f.get("fit") or f.get("sector") == "Security"):
            continue
        amt = f.get("amount_m")
        rnd = ROUND.get(f.get("round"), f.get("round") or "")
        out[name.lower()] = {
            "name": name, "what": f.get("headline", ""), "sector": f.get("sector") or "Other",
            "stage": ROUND_STAGE.get(f.get("round"), "unknown"),
            "last_round": (f"${amt:g}M " if amt else "") + rnd, "last_round_date": (f.get("date") or "")[:7],
            "total_raised": "", "founders": f.get("founders") or [], "hq": "India" if f.get("india") else "",
            "website": "", "confidence": "low", "roles": 0, "board": bool(f.get("board")),
            "linkedin": "", "fit": f.get("fit") or [], "from_funding": True,
        }
    return list(out.values())


ROUND = {"pre-seed": "Pre-seed", "seed": "Seed", "series a": "Series A", "series b": "Series B", "series c": "Series C",
         "unnamed": "(round not named)"}


def company_rows(rows, nojob, areas):
    """Directory of every tracked company (companies.json), with live open-role counts and LinkedIn pages."""
    try:
        with open(COMPANIES) as f:
            comps = json.load(f).get("companies", [])
    except (OSError, ValueError):
        return []
    with open(scrape.COMPANIES_YAML) as f:
        doc = yaml.safe_load(f) or {}
    has_board = set(doc.get("companies") or {})
    li_ids = doc.get("linkedin_ids") or {}
    li = {c["company"]: c.get("linkedin") for c in nojob if c.get("linkedin")}
    try:
        with open(WATCH) as f:
            li.update({c["company"]: c["linkedin"] for c in json.load(f).get("companies", []) if c.get("linkedin")})
    except (OSError, ValueError):
        pass
    roles = {}
    for g in rows:
        roles[g["company"]] = roles.get(g["company"], 0) + 1
    out = []
    for c in comps:
        n = c["name"]
        c = dict(c, roles=roles.get(n, 0), board=n in has_board,
                 linkedin=li.get(n) or (f"https://www.linkedin.com/company/{li_ids[n]}/" if n in li_ids else ""))
        text = " ".join(str(c.get(k) or "") for k in ("name", "what", "sector"))
        c["fit"] = [label for label, rx in areas if rx.search(text)]
        out.append(c)
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path in ("/", "/index.html", "/board.html"):
            with open(OUT, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if self.path == "/api/status":
            return self._send(200, json.dumps(_load_apps()))
        self._send(404, "{}")

    def do_POST(self):
        if self.path != "/api/status":
            return self._send(404, "{}")
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            key = str(body["key"])
        except (ValueError, KeyError):
            return self._send(400, "{}")
        with _lock:
            apps = _load_apps()
            if body.get("status"):
                apps[key] = {"status": str(body["status"]), "note": str(body.get("note", "")),
                             "updated": dt.date.today().isoformat(),
                             **{k: body[k] for k in ("company", "title", "url") if k in body}}
            else:
                apps.pop(key, None)
            tmp = APPS + ".tmp"
            with open(tmp, "w") as f:
                json.dump(apps, f, indent=1)
            os.replace(tmp, APPS)
        self._send(200, "{}")


_lock = threading.Lock()


def _load_apps():
    if not os.path.exists(APPS):
        return {}
    with open(APPS) as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-scan", action="store_true", help="re-rank the last scan (board_jobs.json)")
    ap.add_argument("--no-serve", action="store_true", help="only write board.html")
    ap.add_argument("--jobs", help="build from this matches JSON instead of scanning")
    ap.add_argument("--out", default=OUT, help="where to write the page (default board.html)")
    ap.add_argument("--seen", default=SEEN, help="first-seen dates file (default board_seen.json)")
    ap.add_argument("--funding", help="recently funded rounds (default funding.json)")
    args = ap.parse_args()

    if args.jobs or args.no_scan:
        path = args.jobs or JOBS_CACHE
        if not os.path.exists(path):
            sys.exit(f"{path} not found; run without --no-scan first.")
        with open(path) as f:
            jobs = json.load(f)
    else:
        jobs = scan()
    build(jobs, args.out, args.seen, args.funding)
    if args.no_serve:
        return
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}/"
    print(f"Serving {url} (Ctrl+C to stop)", file=sys.stderr)
    threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


TEMPLATE_PATH = f"{HERE}/board_template.html"  # the page: sidebar dashboard, faceted filters, drawers

if __name__ == "__main__":
    main()
