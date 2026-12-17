"""Resolve a rebase conflict between two runs' state commits (CI only).

Two scrape runs can overlap: both commit state.json / site_seen.json / funding.json,
and rebasing the second commit onto the first conflicts. Each file is a JSON object
of "seen" records, so the fix is a union: keep every key from both sides, and where
both sides have the same key, recurse into objects and otherwise keep this run's value.

Run during a stopped `git pull --rebase`; exits non-zero if a non-state file conflicts.
"""
import json
import subprocess
import sys

STATE = {"state.json", "site_seen.json", "funding.json", "email_queue.json",
         "hiring_posts_state.json", "hiring_posts.json"}


def show(stage, path):
    return json.loads(subprocess.run(["git", "show", f":{stage}:{path}"], check=True,
                                     capture_output=True, text=True).stdout)


def merge(base, mine):
    if isinstance(base, dict) and isinstance(mine, dict):
        out = dict(base)
        for k, v in mine.items():
            out[k] = merge(base[k], v) if k in base else v
        return out
    return mine


conflicted = subprocess.run(["git", "diff", "--name-only", "--diff-filter=U"], check=True,
                            capture_output=True, text=True).stdout.split()
if not conflicted or set(conflicted) - STATE:
    sys.exit(f"Can't auto-resolve: {conflicted}")
for path in conflicted:
    # During a rebase, stage 2 is the branch being rebased onto (the other run's state)
    # and stage 3 is the commit being replayed (this run's state).
    merged = merge(show(2, path), show(3, path))
    with open(path, "w") as f:
        json.dump(merged, f, indent=0 if path in ("state.json", "email_queue.json") else None)
    subprocess.run(["git", "add", path], check=True)
    print(f"Merged {path}")
