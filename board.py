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


def _rules(profile, section):
    return [(r["label"], int(r["weight"]), re.compile(r["re"], re.I))
            for r in profile.get(section) or []]


def score(title, region, locations, profile, rules, focus=False):
    """Core skills (capped at core_cap) + general skills (capped at general_cap) + focus
    boost + seniority / off-profile adjustments + location bonus, clamped to 0-100.
    Profiles without general_skills fall back to one cap (skill_cap)."""
    core, general, adj, why, warn = 0, 0, 0, [], []
    for section, items in rules.items():
        for label, w, rx in items:
            if not rx.search(title):
                continue
            if section == "skills":
                core += w
                why.append(label)
            elif section == "general_skills":
                general += w
                why.append(label)
            else:
                adj += w
                if w < 0:
                    warn.append(label)
    if "general_skills" in rules:
        pts = min(core, int(profile.get("core_cap", 55))) + min(general, int(profile.get("general_cap", 30)))
    else:
        pts = min(core, int(profile.get("skill_cap", 100)))
    # Engineering / science roles at companies in the profile's field.
    if focus and (core or general) and not any(w in warn for w in ("Non-eng / support", "Hardware")):
        pts += int(profile.get("focus_boost", 0))
        why.append("Company in your field")
    pts += adj
    bonus = profile.get("location_bonus") or {}
    pts += int(bonus.get(region, 0))
    if region == "india" and any(BLR_RE.search(l) for l in locations):
        pts += int(bonus.get("bengaluru", 0))
    return max(0, min(100, pts)), why, warn


FDE_RE = re.compile(r"forward[- ]?deployed|deployment (engineer|strategist)|\bfde\b", re.I)


def kind_of(j):
    """engineering | fde | science | security | product (board filter)."""
    role = j.get("role") or scrape.role_type(j["title"]) or "engineering"
    return "fde" if FDE_RE.search(j["title"]) else role


def funded_rows(profile, path=None):
    """Recently funded startups from funding.json, each tagged with the areas of the
    profile it fits (profile.yaml `funding_fit`). Only the board uses the fit; the
    email lists every round."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "funding.json")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        rounds = (json.load(f) or {}).get("rounds", {})
    areas = [(a["label"], re.compile(a["re"], re.I)) for a in profile.get("funding_fit") or []]
    out = []
    for key, r in rounds.items():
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


def build(jobs, out=OUT, seen_path=SEEN, funding_path=None):
    with open(PROFILE) as f:
        profile = yaml.safe_load(f)
    rules = {s: _rules(profile, s) for s in ("skills", "general_skills", "seniority", "off_profile")
             if profile.get(s)}
    focus = {c.lower() for c in profile.get("focus_companies") or []}
    focus |= {c.lower() for c, st in scrape.load_stages().items() if st == "research"}
    stages = scrape.load_stages()
    academic = set(scrape.load_academic())

    # LinkedIn is scraped only from the Mac (scrape.py --linkedin), which pushes what it finds to
    # linkedin_jobs.json; fold those roles in unless the same posting is already here.
    try:
        with open(LINKEDIN_JOBS) as f:
            pub = json.load(f)
    except (OSError, ValueError):
        pub = {}
    have = {j.get("url") for j in jobs}
    jobs = (list(jobs) + [{**j, "via": "LinkedIn"} for j in pub.get("jobs", []) if j.get("url") not in have]
            + [{**j, "contract": True} for j in pub.get("contracts", []) if j.get("url") not in have])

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
        g["ids"].append(scrape.contract_key(j) if j.get("contract") else scrape.job_key(c, j))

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
        g["first_seen"] = min(d for d in (known.get(key), by_stable.get(_stable_key(key)), today) if d)
        known[key] = g["first_seen"]
        g["score"], g["why"], g["warn"] = score(g["title"], g["region"], g["locations"],
                                                profile, rules, g["company"].lower() in focus)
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
    data = json.dumps({"meta": meta, "jobs": rows, "funded": funded, "interview": interview, "nojob": nojob,
                       "companies": companies},
                      separators=(",", ":"))
    page = TEMPLATE.replace("/*DATA*/null", data.replace("</", "<\\/"))
    page = page.replace("{{NAME}}", html.escape(meta["name"]))
    with open(out, "w") as f:
        f.write(page)
    print(f"Wrote {out}: {len(rows)} openings ({len(jobs)} postings), "
          f"{sum(1 for r in rows if r['score'] >= 50)} scoring 50+.", file=sys.stderr)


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


TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Job Board</title>
<style>
:root{--bg:#f6f6f3;--panel:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e3e2dc;--accent:#2f5bd3;
--accent-ink:#fff;--good:#1f7a4d;--good-bg:#e3f3ea;--warn:#a2551a;--warn-bg:#fbeee2;--chip:#efeee9;
--hi:#1f7a4d;--mid:#b07d10;--lo:#9b9b94}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#151514;--panel:#1e1e1c;
--ink:#ecebe6;--muted:#9c9b94;--line:#33322f;--accent:#7c9bff;--accent-ink:#10131c;--good:#6fd29e;
--good-bg:#1d3327;--warn:#f0a868;--warn-bg:#3a2a1c;--chip:#2a2a27;--hi:#6fd29e;--mid:#e3b341;--lo:#6b6b66}}
:root[data-theme="dark"]{--bg:#151514;--panel:#1e1e1c;--ink:#ecebe6;--muted:#9c9b94;--line:#33322f;
--accent:#7c9bff;--accent-ink:#10131c;--good:#6fd29e;--good-bg:#1d3327;--warn:#f0a868;--warn-bg:#3a2a1c;
--chip:#2a2a27;--hi:#6fd29e;--mid:#e3b341;--lo:#6b6b66}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:20px 16px 60px}
header h1{margin:0;font-size:22px;letter-spacing:-.01em}
header p{margin:4px 0 0;color:var(--muted)}
.tabs{display:flex;gap:4px;margin:18px 0 12px;border-bottom:1px solid var(--line);overflow-x:auto}
.tab{background:none;border:0;padding:8px 12px;color:var(--muted);font:inherit;cursor:pointer;border-bottom:2px solid transparent;white-space:nowrap}
.tab.on{color:var(--ink);border-color:var(--accent);font-weight:600}
.tab b{font-weight:500;color:var(--muted);margin-left:4px}
.controls{display:grid;grid-template-columns:1fr auto auto auto;gap:8px;align-items:center}
input[type=search],select{font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:7px 10px}
.regions{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}
.pill{font:inherit;font-size:13px;border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:999px;padding:4px 11px;cursor:pointer}
.pill.on{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}
.pill span{opacity:.7;margin-left:3px}
[hidden]{display:none!important}
.row2{display:flex;gap:16px;align-items:center;flex-wrap:wrap;color:var(--muted);font-size:13px;margin-bottom:10px}
.row2 label{display:flex;gap:6px;align-items:center}
.count{margin-left:auto}
.chip.st{font-weight:600;background:var(--accent);color:var(--accent-ink)}.chip.st-saved{background:var(--chip);color:var(--ink);outline:1px solid var(--accent)}
.card.done{box-shadow:inset 4px 0 var(--accent)}.card.done-saved{box-shadow:inset 4px 0 var(--line)}
.card.done:not(.done-saved) .t a{color:var(--muted)}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:8px;display:grid;grid-template-columns:48px 1fr auto;gap:12px;align-items:start}
.score{width:44px;height:44px;border-radius:50%;display:grid;place-items:center;font-weight:700;font-size:15px;border:3px solid currentColor}
.t{font-weight:600;font-size:15px}
.t a{color:inherit;text-decoration:none}.t a:hover{text-decoration:underline}
.sub{color:var(--muted);font-size:13px;margin-top:1px}
.chips{display:flex;flex-wrap:wrap;gap:4px;margin-top:6px}
.chip{font-size:12px;background:var(--chip);border-radius:6px;padding:1px 7px}
.chip.g{background:var(--good-bg);color:var(--good)}
.chip.w{background:var(--warn-bg);color:var(--warn)}
.chip.new{background:var(--accent);color:var(--accent-ink);font-weight:600}
.acts{display:flex;flex-direction:column;gap:6px;align-items:stretch;min-width:132px}
.btn{font:inherit;font-size:13px;border-radius:8px;padding:6px 10px;border:1px solid var(--line);background:var(--panel);color:var(--ink);cursor:pointer;text-align:center;text-decoration:none}
.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:600}
.btn-row{display:flex;gap:6px}.btn-row .btn{flex:1;padding:5px 6px}
.btn.on{border-color:var(--accent);color:var(--accent)}
.acts select{font-size:13px;padding:5px 8px}
.note{width:100%;margin-top:6px;font:inherit;font-size:13px;background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:5px 8px}
.more{display:block;margin:14px auto;padding:8px 18px}
.empty{color:var(--muted);text-align:center;padding:40px 0}
.mode{font-size:12px;color:var(--muted)}
.mode a{color:var(--accent)}
.found{font-size:12px}
.co{display:grid;grid-template-columns:1fr auto;gap:6px 18px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:8px}
.co p{margin:0;overflow-wrap:anywhere}.co-n{font-weight:600;font-size:15px}.co-n a{color:var(--ink)}.co-n span{font-weight:400;color:var(--muted);font-size:12.5px;margin-left:8px}
.co-w{font-size:14px;margin-top:2px}.co-f{color:var(--muted);font-size:12.5px;margin-top:4px}.co-f a{color:var(--muted)}.co-f a:hover{color:var(--accent)}
.co-side{text-align:right;font-size:13px;display:flex;flex-direction:column;gap:2px;align-items:flex-end}
.co-l{display:flex;gap:10px;align-items:center;margin-top:6px}.co-l a{color:var(--muted);font-size:12.5px}.co-l a.btn{font-size:12.5px;padding:4px 10px;text-decoration:none}.co-l a.btn.primary{color:var(--accent-ink)}
@media (max-width:640px){.co{grid-template-columns:1fr}.co-side{text-align:left;align-items:flex-start}}
.iq-group h2{font-size:17px;margin:22px 0 8px;display:flex;gap:8px;align-items:baseline}
.iq-group h2 span,.iq-h span{font-size:12px;color:var(--muted);font-weight:500}
.iq{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:11px 14px;margin-bottom:8px}
.iq p{margin:0;overflow-wrap:anywhere}.iq .qt{font-weight:500}.iq .qn{color:var(--muted);font-size:13px;margin-top:4px}
.iq .src{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;margin-top:6px;font-size:12px}
.iq .src a{color:var(--muted)}.iq .src a:hover{color:var(--accent)}
.iq .src a.btn{color:var(--ink);text-decoration:none}.iq .src a.btn.primary{color:var(--accent-ink)}
.iq-h{font-size:19px;margin:30px 0 4px}
.iq-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:10px;margin-top:10px}
.iq-card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:11px 14px;min-width:0}
.iq-card summary{cursor:pointer;font-weight:600}.iq-card summary span{display:block;font-weight:400;color:var(--muted);font-size:13px}
.iq-card ol,.iq-card ul{margin:8px 0 6px;padding-left:20px;font-size:13px}.iq-card li{margin:3px 0}
.iq-card .qn{color:var(--muted);font-size:13px;margin:6px 0}.iq-card a{color:var(--accent);font-size:13px}
.iq-tips{padding-left:20px}.iq-tips li{margin:6px 0}
mark{background:var(--good-bg);color:inherit;border-radius:3px}
@media (max-width:640px){.controls{grid-template-columns:1fr 1fr}.controls input{grid-column:1/-1}
.card{grid-template-columns:40px 1fr}.acts{grid-column:1/-1;flex-direction:row;flex-wrap:wrap;min-width:0}
.acts>*{flex:1}.score{width:38px;height:38px;font-size:13px}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>Openings for {{NAME}}</h1>
  <p id="summary"></p>
  <p class="mode"><span id="mode"></span> · <a href="#" id="export">Export tracking</a> · <a href="#" id="import">Import</a><input type="file" id="importf" accept=".json,application/json" hidden></p>
</header>
<nav class="tabs" id="tabs"></nav>
<div class="controls">
  <input type="search" id="q" placeholder="Search title, company, location…">
  <select id="stage"><option value="">All stages</option></select>
  <select id="sort"><option value="score">Best match</option><option value="new">Newest</option><option value="company">Company A–Z</option></select>
  <select id="theme" title="Theme"><option value="">Auto</option><option value="light">Light</option><option value="dark">Dark</option></select>
</div>
<div class="regions" id="kinds"></div>
<div class="regions" id="regions"></div>
<div class="row2">
  <label>Min match <input type="range" id="min" min="0" max="90" step="5" value="0"> <b id="minv">0</b></label>
  <label>Posted <select id="age"><option value="">Any time</option><option value="1">Past 24 hours</option><option value="3">Past 3 days</option><option value="7">Past week</option></select></label>
  <label><input type="checkbox" id="newonly"> New since last build</label>
  <label title="Hides roles flagged Senior, Too senior (Staff / Principal / Manager / Director), Lead, Architect, support / test, hardware, intern or another-language"><input type="checkbox" id="hidesenior" checked> Hide senior &amp; off-profile roles</label>
  <span class="count" id="count"></span>
</div>
<div class="row2" id="fundbar" hidden>
  <label>Experience fit <select id="ffit"><option value="">Any startup</option><option value="*">Fits any of my areas</option></select></label>
  <label>Sort <select id="fsort"><option value="new">Newest first</option><option value="fit">Best fit</option><option value="amount">Biggest round</option></select></label>
  <label>Round <select id="fround"><option value="">All rounds</option><option value="pre-seed">Pre-seed</option><option value="seed">Seed</option><option value="series a">Series A</option><option value="series b">Series B</option><option value="series c">Series C</option><option value="watch">Watch list (hand-added)</option></select></label>
  <label><input type="checkbox" id="findia"> India only</label>
  <label>Announced <select id="fage"><option value="">Any time</option><option value="1">Past 24 hours</option><option value="3">Past 3 days</option><option value="7">Past week</option><option value="30">Past month</option></select></label>
  <label>Show <select id="fstat"><option value="">To contact</option><option value="messaged">Messaged</option><option value="replied">Replied</option><option value="hidden">Hidden</option><option value="all">All</option></select></label>
  <span class="count" id="fcount"></span>
</div>
<div class="row2" id="iqbar" hidden>
  <label>Topic <select id="iqcat"><option value="">All topics</option></select></label>
  <label>Company <select id="iqwho"><option value="">All companies</option></select></label>
  <span class="count" id="iqcount"></span>
</div>
<div class="row2" id="cobar" hidden>
  <label>Stage <select id="costage"><option value="">All stages</option></select></label>
  <label>Sector <select id="cosector"><option value="">All sectors</option></select></label>
  <label>Sort <select id="cosort"><option value="stage">By stage</option><option value="recent">Last round (newest)</option><option value="roles">Most open roles</option><option value="name">Name A–Z</option></select></label>
  <label><input type="checkbox" id="cohiring"> Hiring now</label>
  <label><input type="checkbox" id="cofit"> Fits my areas</label>
  <span class="count" id="cocount"></span>
</div>
<div class="row2" id="njbar" hidden>
  <label>Stage <select id="njstage"><option value="">All stages</option></select></label>
  <label>Experience fit <select id="njfit"><option value="">Any company</option><option value="*">Fits any of my areas</option></select></label>
  <label>Last funded <select id="njage"><option value="">Any time</option><option value="3">Past 3 months</option><option value="6">Past 6 months</option><option value="12">Past year</option><option value="24">Past 2 years</option><option value="old">Over 2 years ago</option><option value="none">Date unknown</option></select></label>
  <label>Sort <select id="njsort"><option value="new">Most recently funded</option><option value="fit">Best fit</option><option value="name">Name A–Z</option></select></label>
  <label><input type="checkbox" id="njli"> Has LinkedIn page</label>
  <span class="count" id="njcount"></span>
</div>
<main id="list"></main>
<button class="btn more" id="more" hidden>Show more</button>
</div>
<script>
const DATA = /*DATA*/null;
const REGIONS = {contract:"Contract openings", india:"India & Remote", us_h1b:"US · H-1B sponsors", us_hub:"SF / CA / NYC startups", london:"Europe", abroad:"Abroad", academic:"Academic"};
const STAGES = {research:"Research lab", public:"Public / big co", late:"Late stage", series_c:"Series C", series_b:"Series B", series_a:"Series A", seed:"Seed", pre_seed:"Pre-seed", contract:"Contract platform", other:"Other"};
const STATUS = {saved:"Saved", applied:"Applied", interview:"Interviewing", offer:"Offer", rejected:"Rejected", hidden:"Hidden"};
const KINDS = {engineering:"Engineering", fde:"Forward deployed", science:"Scientist", security:"Security", product:"Product management"};
const TABS = [["review","To review"],["saved","Saved"],["applied","Applied"],["hidden","Hidden"],["companies","Companies"],["funded","Recently funded"],["interview","Interview prep"],["nojob","No job board"]];
const ROUND = {"pre-seed":"Pre-seed", seed:"Seed", "series a":"Series A", "series b":"Series B", "series c":"Series C", watch:"Watch list"};
DATA.funded = DATA.funded || [];
const NJ = DATA.nojob || [];
const CO = DATA.companies || [];
const CO_STAGES = [["public","Public"],["late","Late stage (Series D+)"],["series_c","Series C"],["series_b","Series B"],["series_a","Series A"],
  ["seed","Seed"],["pre_seed","Pre-seed"],["bootstrapped","Bootstrapped / no VC"],["subsidiary","Part of a bigger company"],["acquired","Acquired"],
  ["nonprofit_research","Research institutions & non-profits"],["unknown","Stage unknown"]];
const NJ_STAGES = [["pre-seed","Pre-seed"],["seed","Seed"],["series a","Series A"],["series b","Series B"],["series c","Series C"],
  ["series d+","Series D and later"],["public","Public"],["private (no VC / bootstrapped)","Private, no VC (bootstrapped, funds, foundations)"],
  ["acquired","Acquired"],["shut down","Shut down"],["unknown","Stage unknown"]];
const IQ = Object.assign({cats: [], questions: [], loops: [], prep: [], tips: []}, DATA.interview || {});
const PAGE = 60;
const SENIOR_WARN = new Set(["Senior (often 5+ yrs)", "Too senior", "Lead role", "Architect (often senior)",
  "Non-eng / support", "Hardware", "Intern", "Needs another language", "Security ops"]);
let apps = {}, server = false, tab = "review", region = "", kind = "", shown = PAGE;
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const lsGet = k => { try { return localStorage.getItem(k) } catch(e) { return null } };
const lsSet = (k,v) => { try { localStorage.setItem(k,v) } catch(e) {} };

async function loadApps() {
  try { const r = await fetch("/api/status"); if (r.ok) { apps = await r.json(); server = true; } } catch(e) {}
  if (!server) { try { apps = JSON.parse(lsGet("board-apps") || "{}") } catch(e) { apps = {} } }
  $("mode").textContent = server ? "Tracking saved to applications.json" : "Tracking is saved in this browser; use Export / Import to move it to another device";
}
function setStatus(job, status, note) {
  const cur = apps[job.key] || {};
  if (note === undefined) note = cur.note || "";
  if (!status && !note) delete apps[job.key];
  else apps[job.key] = {status: status || "", note, updated: DATA.meta.today, company: job.company, title: job.title, url: job.url};
  const body = {key: job.key, status: status || (note ? "note" : ""), note, company: job.company, title: job.title, url: job.url};
  if (server) fetch("/api/status", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)});
  else lsSet("board-apps", JSON.stringify(apps));
}
const st = j => (apps[j.key] || {}).status || "";
const inTab = (j, t) => { const s = st(j);
  return t === "review" ? s !== "hidden" : t === "saved" ? s === "saved" : t === "hidden" ? s === "hidden" : ["applied","interview","offer","rejected"].includes(s); };
// When the opening went up: the board's posting date if it gives one, else the day
// it was first scraped.
const when = j => Date.parse(j.posted || j.first_seen + "T00:00:00");
const DAY = 864e5;
// Posting dates are full timestamps, or a bare "YYYY-MM-DD" when the board only gives the day.
function ago(posted) {
  if (posted.length === 10) {
    const d = Math.round((Date.parse(new Date().toISOString().slice(0, 10)) - Date.parse(posted)) / DAY);
    return d <= 0 ? "today" : d === 1 ? "yesterday" : d < 31 ? `${d} days ago` : "on " + fmtDate(posted);
  }
  const t = Date.parse(posted), h = (Date.now() - t) / 36e5;
  if (h < 1) return "less than an hour ago";
  if (h < 24) return `${Math.floor(h)} hour${h < 2 ? "" : "s"} ago`;
  const d = Math.floor(h / 24);
  return d < 31 ? `${d} day${d === 1 ? "" : "s"} ago` : "on " + new Date(t).toLocaleDateString("en-GB", {day: "numeric", month: "short", year: "numeric"});
}
const isNew = j => j.first_seen > DATA.meta.first_build && j.first_seen === DATA.meta.today;

function filtered(ignoreRegion, ignoreKind) {
  const q = $("q").value.trim().toLowerCase(), stage = $("stage").value, min = +$("min").value, nw = $("newonly").checked, age = +$("age").value, hs = $("hidesenior").checked;
  return DATA.jobs.filter(j => inTab(j, tab)
    && (ignoreRegion || !region || j.region === region)
    && (ignoreKind || !kind || j.kind === kind)
    && (!stage || j.stage === stage)
    && (tab !== "review" || j.score >= min)
    && (!nw || isNew(j))
    && (!hs || !j.warn.some(w => SENIOR_WARN.has(w)))
    && (!age || when(j) >= Date.now() - age * DAY)
    && (!q || (j.title + " " + j.company + " " + j.locations.join(" ")).toLowerCase().includes(q)));
}
function color(s) { return s >= 65 ? "var(--hi)" : s >= 45 ? "var(--mid)" : "var(--lo)"; }

function fmtDate(d) {
  const x = new Date(d + "T00:00:00");
  return isNaN(x) ? d : x.toLocaleDateString("en-GB", {day: "numeric", month: "short", year: "numeric"});
}
function card(j) {
  const s = st(j), a = apps[j.key] || {};
  const locs = j.locations.slice(0,3).join(" · ") + (j.locations.length > 3 ? ` +${j.locations.length-3} more` : "");
  const done = tab === "review" && s && s !== "note" ? s : "";
  const chips = [done ? `<span class="chip st st-${done}">${done === "saved" ? "☆" : "✓"} ${esc(STATUS[done])}</span>` : "",
    isNew(j) ? '<span class="chip new">New</span>' : "",
    j.kind !== "engineering" ? `<span class="chip new">${esc(KINDS[j.kind])}</span>` : "",
    `<span class="chip">${esc(REGIONS[j.region])}</span>`, `<span class="chip">${esc(STAGES[j.stage]||j.stage)}</span>`,
    j.pay ? `<span class="chip">${esc(j.pay)}</span>` : "",
    j.via ? `<span class="chip">via ${esc(j.via)}</span>` : "",
    ...j.why.map(w => `<span class="chip g">${esc(w)}</span>`), ...j.warn.map(w => `<span class="chip w">${esc(w)}</span>`)].join("");
  const opts = ['<option value="">Status…</option>', ...Object.entries(STATUS).map(([k,v]) => `<option value="${k}"${s===k?" selected":""}>${v}</option>`)].join("");
  return `<article class="card${done ? " done done-" + done : ""}" data-key="${esc(j.key)}">
    <div class="score" style="color:${color(j.score)}" title="Match score">${j.score}</div>
    <div><div class="t"><a href="${esc(j.url)}" target="_blank" rel="noopener">${esc(j.title)}</a></div>
      <div class="sub">${esc(j.company)}${locs ? " — " + esc(locs) : ""}</div>
      <div class="sub found">${[j.posted ? `<b>Posted ${ago(j.posted)}</b>` : "",
        j.posted ? "" : `<b title="This board gives no posting date; this is when the watcher first found it">Scraped ${ago(j.first_seen)}</b>`].filter(Boolean).join(" · ")}</div>
      <div class="chips">${chips}</div>
      ${s && s !== "hidden" || a.note ? `<input class="note" data-act="note" placeholder="Notes (referral, contact, date applied…)" value="${esc(a.note||"")}">` : ""}
    </div>
    <div class="acts">
      <a class="btn primary" href="${esc(j.url)}" target="_blank" rel="noopener" data-act="apply">Apply ↗</a>
      <div class="btn-row"><button class="btn${s==="saved"?" on":""}" data-act="saved">Save</button>
      <button class="btn${s==="applied"?" on":""}" data-act="applied">Applied</button>
      <button class="btn${s==="hidden"?" on":""}" data-act="hidden" title="Not interested">Hide</button></div>
      <select data-act="status">${opts}</select>
    </div></article>`;
}

// --- Recently funded startups (outreach to founders) ---
const fst = f => (apps[f.key] || {}).status || "";
const fopen = f => !fst(f) || fst(f) === "note";
function fundedRows() {
  const q = $("q").value.trim().toLowerCase(), fit = $("ffit").value, rnd = $("fround").value,
        india = $("findia").checked, show = $("fstat").value, fage = +$("fage").value;
  return DATA.funded.filter(f => (show === "all" || (show ? fst(f) === show : fopen(f)))
    && (!fit || (fit === "*" ? f.fit.length > 0 : f.fit.includes(fit))) && (!rnd || f.round === rnd) && (!india || f.india)
    && (!fage || Date.parse(f.date + "T00:00:00") >= Date.now() - fage * DAY)
    && (!q || (f.company + " " + f.headline + " " + (f.category||"") + " " + (f.founders||[]).join(" ")).toLowerCase().includes(q)));
}
function fcard(f) {
  if (f.watch) return wcard(f);
  const s = fst(f), a = apps[f.key] || {}, L = f.links || {};
  const amt = f.amount_m ? `$${f.amount_m >= 1 ? f.amount_m : f.amount_m.toFixed(2)}M` : "";
  const chips = [`<span class="chip">${esc(ROUND[f.round] || f.round)}${f.round_guessed ? " (est.)" : ""}</span>`,
    amt ? `<span class="chip">${esc(amt)}</span>` : "", f.india ? '<span class="chip new">India</span>' : "",
    f.tracked ? '<span class="chip">On watch list</span>' : "",
    ...f.fit.map(w => `<span class="chip g">${esc(w)}</span>`)].join("");
  const ppl = (f.founders || []).length ? `<div class="sub">Founders / officers: ${esc(f.founders.join(", "))}</div>` : "";
  const board = f.board ? `<a href="${esc(f.board.url)}" target="_blank" rel="noopener" title="Found by name; check it is the same company">Job board (${f.board.jobs} open) ↗</a> · ` : "";
  return `<article class="card" data-fkey="${esc(f.key)}">
    <div class="score" style="color:${f.fit.length >= 2 ? "var(--hi)" : f.fit.length ? "var(--mid)" : "var(--lo)"}" title="Areas of your experience it fits">${f.fit.length}</div>
    <div><div class="t"><a href="${esc((f.sources||[])[0] || L.web)}" target="_blank" rel="noopener">${esc(f.company)}</a></div>
      <div class="sub">${esc(f.headline)}</div>
      <div class="sub found"><b title="${f.round_guessed ? "Date of the SEC Form D filing" : "Date the funding news was published"}">${f.round_guessed ? "Filed" : "Funded"} ${fmtDate(f.date)}</b> (${ago(f.date)})${f.source ? " · " + esc(f.source) : ""}</div>
      ${ppl}<div class="chips">${chips}</div>
      <div class="sub">${board}<a href="${esc(L.linkedin)}" target="_blank" rel="noopener">Founders on LinkedIn ↗</a> · <a href="${esc(L.x)}" target="_blank" rel="noopener">X ↗</a> · <a href="${esc(L.web)}" target="_blank" rel="noopener">Website ↗</a></div>
      ${s && s !== "hidden" || a.note ? `<input class="note" data-act="note" placeholder="Notes (who you messaged, when, reply…)" value="${esc(a.note||"")}">` : ""}
    </div>
    <div class="acts"><div class="btn-row">
      <button class="btn${s==="messaged"?" on":""}" data-act="messaged">Messaged</button>
      <button class="btn${s==="replied"?" on":""}" data-act="replied">Replied</button>
      <button class="btn${s==="hidden"?" on":""}" data-act="hidden" title="Not interested">Hide</button></div>
    </div></article>`;
}
function wcard(f) {
  const s = fst(f), a = apps[f.key] || {}, L = f.links || {};
  const chips = ['<span class="chip">Watch list</span>', f.category ? `<span class="chip">${esc(f.category)}</span>` : "",
    f.india ? '<span class="chip new">India</span>' : "", ...f.fit.map(w => `<span class="chip g">${esc(w)}</span>`)].join("");
  return `<article class="card" data-fkey="${esc(f.key)}">
    <div class="score" style="color:${f.fit.length >= 2 ? "var(--hi)" : f.fit.length ? "var(--mid)" : "var(--lo)"}" title="Areas of your experience it fits">${f.fit.length}</div>
    <div><div class="t"><a href="${esc(L.web)}" target="_blank" rel="noopener">${esc(f.company)}</a></div>
      <div class="sub">${esc(f.headline)}</div>
      <div class="sub found"><b>Total raised ${esc(f.total_text || "unknown")}</b>${f.latest ? " · latest " + esc(f.latest) : ""}${(f.sources||[])[0] ? ` · <a href="${esc(f.sources[0])}" target="_blank" rel="noopener">source ↗</a>` : ""}</div>
      <div class="chips">${chips}</div>
      <div class="sub">${L.company_linkedin ? `<a href="${esc(L.company_linkedin)}" target="_blank" rel="noopener">Company LinkedIn ↗</a> · ` : ""}<a href="${esc(L.linkedin)}" target="_blank" rel="noopener">Founders on LinkedIn ↗</a> · <a href="${esc(L.x)}" target="_blank" rel="noopener">X ↗</a> · <a href="${esc(L.web)}" target="_blank" rel="noopener">Website ↗</a></div>
      ${s && s !== "hidden" || a.note ? `<input class="note" data-act="note" placeholder="Notes (who you messaged, when, reply…)" value="${esc(a.note||"")}">` : ""}
    </div>
    <div class="acts"><div class="btn-row">
      <button class="btn${s==="messaged"?" on":""}" data-act="messaged">Messaged</button>
      <button class="btn${s==="replied"?" on":""}" data-act="replied">Replied</button>
      <button class="btn${s==="hidden"?" on":""}" data-act="hidden" title="Not interested">Hide</button></div>
    </div></article>`;
}
const fobj = f => ({key: f.key, company: f.company, title: f.watch ? "Watch list" : `${ROUND[f.round] || f.round} round`, url: (f.sources||[])[0] || (f.links||{}).web || ""});

function render(keep) {
  if (!keep) shown = PAGE;
  const funded = tab === "funded", iq = tab === "interview", nj = tab === "nojob", co = tab === "companies", other = funded || iq || nj || co;
  $("tabs").innerHTML = TABS.map(([k,v]) => `<button class="tab${tab===k?" on":""}" data-tab="${k}">${v}<b>${k === "funded" ? DATA.funded.filter(fopen).length : k === "interview" ? IQ.questions.length : k === "nojob" ? NJ.length : k === "companies" ? CO.length : DATA.jobs.filter(j => inTab(j,k)).length}</b></button>`).join("");
  ["kinds","regions"].forEach(id => $(id).hidden = other);
  document.querySelector(".row2:not(#fundbar):not(#iqbar):not(#njbar):not(#cobar)").hidden = other;
  $("njbar").hidden = !nj;
  $("cobar").hidden = !co;
  $("fundbar").hidden = !funded;
  $("iqbar").hidden = !iq;
  ["stage","sort"].forEach(id => $(id).hidden = other);
  $("q").placeholder = co ? "Search company, what they do, founder…" : nj ? "Search companies…" : iq ? "Search questions, companies, topics…" : funded ? "Search startups…" : "Search title, company, location…";
  if (iq) { renderIQ(); return; }
  if (nj) { renderNJ(); return; }
  if (co) { renderCO(); return; }
  if (funded) {
    const rows = fundedRows(), fs = $("fsort").value;
    if (fs === "fit") rows.sort((a,b) => b.fit.length - a.fit.length || b.date.localeCompare(a.date));
    else if (fs === "amount") rows.sort((a,b) => (b.amount_m||0) - (a.amount_m||0) || b.date.localeCompare(a.date));
    $("fcount").textContent = `${rows.length} startup${rows.length===1?"":"s"}`;
    $("list").innerHTML = rows.length ? rows.slice(0, shown).map(fcard).join("") : '<p class="empty">Nothing here with these filters.</p>';
    $("more").hidden = rows.length <= shown;
    return;
  }
  const base = filtered(true), counts = {};
  base.forEach(j => counts[j.region] = (counts[j.region]||0) + 1);
  $("regions").innerHTML = `<button class="pill${!region?" on":""}" data-region="">All<span>${base.length}</span></button>` +
    Object.entries(REGIONS).map(([k,v]) => `<button class="pill${region===k?" on":""}" data-region="${k}">${v}<span>${counts[k]||0}</span></button>`).join("");
  const kb = filtered(false, true), kc = {};
  kb.forEach(j => kc[j.kind] = (kc[j.kind]||0) + 1);
  $("kinds").innerHTML = `<button class="pill${!kind?" on":""}" data-kind="">All roles<span>${kb.length}</span></button>` +
    Object.entries(KINDS).map(([k,v]) => `<button class="pill${kind===k?" on":""}" data-kind="${k}">${v}<span>${kc[k]||0}</span></button>`).join("");
  let rows = filtered(false);
  const sort = $("sort").value;
  if (sort === "new") rows.sort((a,b) => when(b) - when(a) || b.first_seen.localeCompare(a.first_seen) || b.score - a.score);
  else if (sort === "company") rows.sort((a,b) => a.company.localeCompare(b.company) || b.score - a.score);
  $("count").textContent = `${rows.length} opening${rows.length===1?"":"s"}`;
  $("list").innerHTML = rows.length ? rows.slice(0, shown).map(card).join("") : '<p class="empty">Nothing here with these filters.</p>';
  $("more").hidden = rows.length <= shown;
}

// --- Companies: every tracked company by funding stage (companies.json) ---
// Open roles per company, counted the way "To review" shows them (senior / off-profile roles hidden when that box is ticked).
function coRoles() { const hs = $("hidesenior").checked, m = {};
  DATA.jobs.forEach(j => { if (!hs || !j.warn.some(w => SENIOR_WARN.has(w))) m[j.company] = (m[j.company] || 0) + 1; }); return m; }
function renderCO() {
  const RC = coRoles(); CO.forEach(c => c.roles = RC[c.name] || 0);
  const q = $("q").value.trim().toLowerCase(), stg = $("costage").value, sec = $("cosector").value, srt = $("cosort").value,
        hiring = $("cohiring").checked, fit = $("cofit").checked;
  const rows = CO.filter(c => (!stg || c.stage === stg) && (!sec || c.sector === sec) && (!hiring || c.roles > 0)
    && (!fit || (c.fit || []).length) && (!q || [c.name, c.what, c.sector, c.hq, (c.founders || []).join(" "), c.last_round].join(" ").toLowerCase().includes(q)));
  rows.sort(srt === "roles" ? (a, b) => b.roles - a.roles || a.name.localeCompare(b.name)
    : srt === "name" ? (a, b) => a.name.localeCompare(b.name)
    : (a, b) => (b.last_round_date || "").localeCompare(a.last_round_date || "") || a.name.localeCompare(b.name));
  const fmtD = d => { if (!d) return ""; const [y, m] = d.split("-"); return m ? new Date(+y, +m - 1).toLocaleString("en", {month: "short", year: "numeric"}) : y; };
  $("cocount").textContent = `${rows.length} of ${CO.length} companies`;
  const card = c => { const n = encodeURIComponent(c.name);
    const founders = (c.founders || []).map(f => `<a href="https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent(f + " " + c.name)}" target="_blank" rel="noopener">${esc(f)}</a>`).join(", ");
    const round = [c.last_round, fmtD(c.last_round_date)].filter(Boolean).join(" · ");
    return `<div class="co"><div class="co-main">
        <p class="co-n">${c.website ? `<a href="${esc(c.website)}" target="_blank" rel="noopener">${esc(c.name)}</a>` : esc(c.name)}${c.hq ? `<span>${esc(c.hq)}</span>` : ""}</p>
        <p class="co-w">${esc(c.what || "")}${c.sector ? ` <span class="chip">${esc(c.sector)}</span>` : ""}</p>
        ${founders ? `<p class="co-f">Founders: ${founders}</p>` : ""}</div>
      <div class="co-side">
        ${round ? `<p><b>${esc(round)}</b></p>` : ""}${c.total_raised ? `<p class="co-f">${esc(c.total_raised)} raised in total</p>` : ""}
        <p class="co-l">${c.roles ? `<a class="btn primary" href="#" data-co="${esc(c.name)}">${c.roles} open role${c.roles === 1 ? "" : "s"}</a>`
          : `<span class="co-f">${c.board ? "No matching roles now" : "No job board"}</span>`}
          ${c.linkedin ? `<a href="${esc(c.linkedin)}" target="_blank" rel="noopener">LinkedIn</a>`
            : `<a href="https://www.linkedin.com/search/results/companies/?keywords=${n}" target="_blank" rel="noopener">LinkedIn</a>`}</p></div></div>`; };
  const groups = srt === "stage" ? CO_STAGES : [["*", ""]];
  $("list").innerHTML = groups.map(([k, v]) => { const g = k === "*" ? rows : rows.filter(c => c.stage === k); if (!g.length) return "";
    return `<div class="iq-group">${v ? `<h2>${esc(v)}<span>${g.length}</span></h2>` : ""}${g.map(card).join("")}</div>`; }).join("")
    || '<p class="empty">No companies match.</p>';
  $("more").hidden = true;
}
$("costage").innerHTML += CO_STAGES.filter(([k]) => CO.some(c => c.stage === k)).map(([k, v]) => `<option value="${k}">${esc(v)} (${CO.filter(c => c.stage === k).length})</option>`).join("");
{ const secs = [...new Set(CO.map(c => c.sector).filter(Boolean))].sort();
  $("cosector").innerHTML += secs.map(s => `<option value="${esc(s)}">${esc(s)} (${CO.filter(c => c.sector === s).length})</option>`).join(""); }

// --- No job board: companies to reach through LinkedIn, grouped by stage (nojob.json) ---
function renderNJ() {
  const q = $("q").value.trim().toLowerCase(), stg = $("njstage").value, li = $("njli").checked,
        fit = $("njfit").value, age = $("njage").value, srt = $("njsort").value;
  // c.funded is "YYYY-MM" or "YYYY" (year only, treated as mid-year) or "".
  const months = c => { if (!c.funded) return null; const [y, m] = c.funded.split("-");
    const now = new Date(); return (now.getFullYear() - +y) * 12 + (now.getMonth() + 1 - (m ? +m : 6)); };
  const ageOk = c => { if (!age) return true; const a = months(c);
    if (age === "none") return a === null; if (a === null) return false; return age === "old" ? a > 24 : a <= +age; };
  const rows = NJ.filter(c => (!stg || c.stage === stg) && (!li || c.linkedin) && ageOk(c)
    && (!fit || (fit === "*" ? (c.fit || []).length > 0 : (c.fit || []).includes(fit)))
    && (!q || [c.company, c.focus, c.stage_detail, c.category || ""].join(" ").toLowerCase().includes(q)));
  rows.sort(srt === "name" ? (a, b) => a.company.localeCompare(b.company)
    : srt === "fit" ? (a, b) => (b.fit || []).length - (a.fit || []).length || (b.funded || "").localeCompare(a.funded || "")
    : (a, b) => (b.funded || "").localeCompare(a.funded || "") || a.company.localeCompare(b.company));
  const fmtF = f => { if (!f) return ""; const [y, m] = f.split("-");
    return m ? new Date(+y, +m - 1).toLocaleString("en", {month: "short", year: "numeric"}) : y; };
  $("njcount").textContent = `${rows.length} of ${NJ.length} companies`;
  const card = c => { const n = encodeURIComponent(c.company);
    return `<div class="iq"><p class="qt">${c.website ? `<a href="${esc(c.website)}" target="_blank" rel="noopener">${esc(c.company)}</a>` : esc(c.company)}
      ${c.total_text ? `<span class="chip">${esc(c.total_text)}</span>` : ""}${c.category ? ` <span class="chip">${esc(c.category)}</span>` : ""}
      ${(c.fit || []).map(w => ` <span class="chip g">${esc(w)}</span>`).join("")}${c.funded ? ` <span class="chip">Last round ${esc(fmtF(c.funded))}</span>` : ""}</p>
      <p class="qn">${esc(c.focus || "")}${c.stage_detail ? ` · <b>${esc(c.stage_detail)}</b>` : ""}</p>
      ${c.note ? `<p class="qn">${esc(c.note)}</p>` : ""}
      <div class="src">${c.linkedin ? `<a class="btn primary" href="${esc(c.linkedin)}" target="_blank" rel="noopener">LinkedIn page ↗</a>`
        : `<a class="btn" href="https://www.linkedin.com/search/results/companies/?keywords=${n}" target="_blank" rel="noopener">Find on LinkedIn ↗</a>`}
        <a href="https://www.linkedin.com/search/results/people/?keywords=${n}%20founder" target="_blank" rel="noopener">Founders ↗</a>
        <a href="https://x.com/search?q=${n}%20founder&f=user" target="_blank" rel="noopener">X ↗</a></div></div>`; };
  $("list").innerHTML = NJ_STAGES.map(([k, v]) => { const g = rows.filter(c => c.stage === k); if (!g.length) return "";
    return `<div class="iq-group"><h2>${esc(v)}<span>${g.length}</span></h2>${g.map(card).join("")}</div>`; }).join("")
    || '<p class="empty">No companies match.</p>';
  $("more").hidden = true;
}
{ const areas = [...new Set(NJ.flatMap(c => c.fit || []))].sort();
  $("njfit").innerHTML += areas.map(a => `<option value="${esc(a)}">${esc(a)} (${NJ.filter(c => (c.fit || []).includes(a)).length})</option>`).join(""); }
$("njstage").innerHTML += NJ_STAGES.map(([k, v]) => `<option value="${esc(k)}">${esc(v)} (${NJ.filter(c => c.stage === k).length})</option>`).join("");

// --- Interview prep: question bank from interview.json ---
function renderIQ() {
  const q = $("q").value.trim().toLowerCase(), c = $("iqcat").value, w = $("iqwho").value;
  const hl = s => { const t = esc(s); if (!q) return t;
    return t.replace(new RegExp("(" + esc(q).replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + ")", "gi"), "<mark>$1</mark>"); };
  const short = u => u.replace(/^https:\/\/(www\.)?/, "").replace(/^leetcode\.com\/discuss\/post\/(\d+).*/, "leetcode discuss #$1").replace(/^x\.com\/([^/]+)\/status\/\d+/, "x.com/$1");
  const rows = IQ.questions.filter(x => (!c || x.c === c) && (!w || x.who === w) &&
    (!q || [x.q, x.who, x.note || ""].join(" ").toLowerCase().includes(q)));
  $("iqcount").textContent = `${rows.length} of ${IQ.questions.length} questions`;
  let out = IQ.cats.map(cat => { const g = rows.filter(x => x.c === cat.k); if (!g.length) return "";
    return `<div class="iq-group"><h2>${esc(cat.name)}<span>${g.length}</span></h2>` + g.map(x => `<div class="iq">
      <p class="qt">${hl(x.q)}</p>${x.note ? `<p class="qn">${hl(x.note)}</p>` : ""}
      <div class="src"><span class="chip g">${hl(x.who)}</span>${x.link ? `<a href="${esc(x.link)}" target="_blank" rel="noopener">${esc(short(x.link))} ↗</a>` : ""}</div></div>`).join("") + `</div>`; }).join("");
  if (!rows.length) out = '<p class="empty">No questions match.</p>';
  if (!q && !c && !w) {
    out += `<h2 class="iq-h">Interview loops <span>${IQ.loops.length}</span></h2><div class="iq-grid">` + IQ.loops.map(l => `<details class="iq-card">
      <summary>${esc(l.co)}<span>${esc(l.meta)} · ${l.rounds.length} rounds</span></summary>
      <ol>${l.rounds.map(r => `<li>${esc(r)}</li>`).join("")}</ol>${l.out ? `<p class="qn">${esc(l.out)}</p>` : ""}
      ${l.link ? `<a href="${esc(l.link)}" target="_blank" rel="noopener">Full write-up ↗</a>` : ""}</details>`).join("") + `</div>`;
    out += `<h2 class="iq-h">Prep checklists <span>${IQ.prep.length}</span></h2><div class="iq-grid">` + IQ.prep.map(p => `<div class="iq-card">
      <b>${esc(p.t)}</b><ul>${p.items.map(i => `<li>${esc(i)}</li>`).join("")}</ul>
      ${p.link ? `<a href="${esc(p.link)}" target="_blank" rel="noopener">${esc(short(p.link))} ↗</a>` : ""}</div>`).join("") + `</div>`;
    if (IQ.tips.length) out += `<h2 class="iq-h">Tips</h2><ol class="iq-tips">${IQ.tips.map(t => `<li>${esc(t)}</li>`).join("")}</ol>`;
  }
  $("list").innerHTML = out;
  $("more").hidden = true;
}
{ const n = k => IQ.questions.filter(x => x.c === k).length;
  $("iqcat").innerHTML += IQ.cats.map(c => `<option value="${esc(c.k)}">${esc(c.name)} (${n(c.k)})</option>`).join("");
  const who = [...new Set(IQ.questions.map(x => x.who))].sort();
  $("iqwho").innerHTML += who.map(w => `<option value="${esc(w)}">${esc(w)} (${IQ.questions.filter(x => x.who === w).length})</option>`).join(""); }

const byKey = new Map(DATA.jobs.map(j => [j.key, j]));
const byFKey = new Map(DATA.funded.map(f => [f.key, fobj(f)]));
$("list").addEventListener("click", e => {
  const co = e.target.closest("[data-co]");
  if (co) { e.preventDefault(); tab = "review"; region = ""; kind = ""; $("q").value = co.dataset.co; render(); scrollTo(0, 0); return; }
  const el = e.target.closest("[data-act]"); if (!el) return;
  const fc = el.closest("[data-fkey]");
  if (fc) { const f = byFKey.get(fc.dataset.fkey), act = el.dataset.act;
    if (act === "note") return;
    setStatus(f, ((apps[f.key]||{}).status) === act ? "" : act); render(true); return; }
  const j = byKey.get(el.closest(".card").dataset.key), act = el.dataset.act;
  if (act === "apply") { if (!st(j)) { setStatus(j, "saved"); setTimeout(() => render(true), 300); } return; }
  if (act === "status" || act === "note") return;
  setStatus(j, st(j) === act ? "" : act); render(true);
});
$("list").addEventListener("change", e => {
  const el = e.target.closest("[data-act]"); if (!el) return;
  const fc = el.closest("[data-fkey]");
  if (fc) { const f = byFKey.get(fc.dataset.fkey); if (el.dataset.act === "note") setStatus(f, (apps[f.key]||{}).status || "note", el.value); return; }
  const j = byKey.get(el.closest(".card").dataset.key);
  if (el.dataset.act === "status") { setStatus(j, el.value); render(true); }
  if (el.dataset.act === "note") setStatus(j, st(j) || "note", el.value);
});
$("tabs").addEventListener("click", e => { const b = e.target.closest("[data-tab]"); if (b) { tab = b.dataset.tab; render(); } });
$("regions").addEventListener("click", e => { const b = e.target.closest("[data-region]"); if (b) { region = b.dataset.region; render(); } });
["q","stage","sort","newonly","age","hidesenior","ffit","fsort","fround","findia","fage","fstat","iqcat","iqwho","njstage","njli","njfit","njage","njsort","costage","cosector","cosort","cohiring","cofit"].forEach(id => $(id).addEventListener("input", () => render()));
$("min").addEventListener("input", () => { $("minv").textContent = $("min").value; render(); });
$("kinds").addEventListener("click", e => { const b = e.target.closest("[data-kind]"); if (b) { kind = b.dataset.kind; render(); } });
$("export").addEventListener("click", e => { e.preventDefault();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(apps, null, 1)], {type: "application/json"}));
  a.download = "applications.json"; a.click(); });
$("import").addEventListener("click", e => { e.preventDefault(); $("importf").click(); });
$("importf").addEventListener("change", async () => {
  const f = $("importf").files[0]; if (!f) return;
  let got; try { got = JSON.parse(await f.text()); } catch(e) { alert("Not a valid applications.json"); return; }
  Object.entries(got).forEach(([k, v]) => { if (!v || typeof v !== "object") return; apps[k] = v;
    if (server) fetch("/api/status", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({key: k, ...v})}); });
  if (!server) lsSet("board-apps", JSON.stringify(apps));
  $("importf").value = ""; render(); });
$("more").addEventListener("click", () => { shown += PAGE; render(true); });
$("theme").addEventListener("change", () => { const v = $("theme").value; v ? document.documentElement.dataset.theme = v : delete document.documentElement.dataset.theme; lsSet("board-theme", v); });
const th = lsGet("board-theme"); if (th) { $("theme").value = th; document.documentElement.dataset.theme = th; }
{ const areas = [...new Set(DATA.funded.flatMap(f => f.fit))].sort(), n = a => DATA.funded.filter(f => f.fit.includes(a)).length;
  $("ffit").innerHTML += areas.map(a => `<option value="${esc(a)}">${esc(a)} (${n(a)})</option>`).join(""); }
$("stage").innerHTML += Object.entries(STAGES).map(([k,v]) => `<option value="${k}">${v}</option>`).join("");
$("summary").textContent = `${DATA.meta.summary} · ${DATA.jobs.length} openings · updated ${DATA.meta.built}`;
loadApps().then(() => render());
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
