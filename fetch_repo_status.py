#!/usr/bin/env python3
"""
Step 4 — collect per-repo maintenance signals for the reliable repo set.

Reads:  repos_reliable.json  (manifest-sourced likely_app repos)
Writes: repo_cache/<slug>.json   one raw record per unique repo (resumable cache)
        repo_status.json         aggregated table for analysis

NO maintained/abandoned verdict is applied here. We only collect raw signals:
  - exists            repo still reachable (False => 404 / deleted / renamed-away)
  - archived          GitHub "archived" flag
  - pushed_at         last push to any branch (repo metadata)
  - default_branch
  - last_commit_date          most recent commit on default branch
  - last_commit_msg
  - last_nontrivial_date      most recent commit that is NOT README-only / bot /
                              merge / version-bump (see TRIVIAL_* below)
  - last_nontrivial_msg
  - commits_scanned           how many recent commits we inspected
  - host                      github.com / gitlab.* / codeberg.org / ...

Only github.com repos get automated commit inspection (via `gh api`). Non-GitHub
forges are recorded with host + a `needs_manual` flag; their existence/commits
are left for a later pass (different APIs).

Design:
  - Resumable: a repo whose cache file exists and is valid is skipped.
  - Rate-limit aware: on HTTP 403/429 with rate-limit headers, sleep to reset.
  - Deterministic: no Date.now(); we read timestamps from the API responses only.
"""
import json, subprocess, sys, time, re, os
from pathlib import Path

RELIABLE = Path("repos_reliable.json")
CACHE = Path("repo_cache")
OUT = Path("repo_status.json")

CACHE.mkdir(exist_ok=True)

# Commits we treat as "trivial" (ignored when computing last_nontrivial_date),
# mirroring the blog's "ignore README changes / dependabot" rule.
TRIVIAL_AUTHORS = re.compile(
    r"(dependabot|renovate|github-actions|weblate|transifex|"
    r"crowdin|pre-commit-ci|flathubbot|flatpak.*bot)", re.IGNORECASE)
TRIVIAL_MSG = re.compile(
    r"^\s*(merge |bump |chore\(deps\)|update (readme|changelog|dependencies|"
    r"translations?|flatpak)|readme|typo|\d+\.\d+\.\d+\s*$|"
    r"version bump|release \d|translated using weblate|"
    r"update .*\.po\b|l10n|i18n)", re.IGNORECASE)
TRIVIAL_PATH = re.compile(
    r"^(README|CHANGELOG|LICENSE|\.github/|.*\.po$|.*\.pot$|.*\.md$)",
    re.IGNORECASE)


def slug(url: str) -> str:
    s = re.sub(r"https?://", "", url)
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")


def host_of(url: str) -> str:
    return re.sub(r"https?://", "", url).split("/")[0]


def owner_repo(url: str):
    m = re.match(r"https?://[^/]+/([^/]+)/([^/]+)", url)
    return (m.group(1), m.group(2)) if m else (None, None)


def gh(*args, accept=None):
    """Call `gh api`; return (ok, status_code, parsed_json_or_text)."""
    cmd = ["gh", "api", *args]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode == 0:
        try:
            return True, 200, json.loads(p.stdout)
        except json.JSONDecodeError:
            return True, 200, p.stdout
    # error path — sniff status code and rate-limit
    err = p.stderr + p.stdout
    m = re.search(r"HTTP (\d{3})", err)
    code = int(m.group(1)) if m else 0
    return False, code, err


def wait_for_rate_limit():
    ok, _, data = gh("rate_limit")
    if ok and isinstance(data, dict):
        core = data.get("resources", {}).get("core", {})
        remaining = core.get("remaining", 1)
        reset = core.get("reset")
        if remaining is not None and remaining <= 2 and reset:
            # sleep until reset (+2s cushion). reset is epoch seconds from API.
            ok2, _, now = gh("meta")  # cheap call; but we need current time...
            # We can't call time-of-day deterministically; use the header-based
            # reset relative to a fresh rate_limit fetch instead:
            wait = 60
            print(f"  rate limit low ({remaining}); sleeping {wait}s", file=sys.stderr)
            time.sleep(wait)


def fetch_github(owner, repo):
    """Collect signals for a github.com repo. Returns a dict record."""
    rec = {"exists": None}
    ok, code, data = gh(f"repos/{owner}/{repo}")
    if not ok:
        if code in (404, 451):
            return {"exists": False, "http": code}
        if code in (403, 429):
            wait_for_rate_limit()
            ok, code, data = gh(f"repos/{owner}/{repo}")
        if not ok:
            return {"exists": None, "http": code, "error": True}
    if not isinstance(data, dict):
        return {"exists": None, "error": True}

    rec.update({
        "exists": True,
        "archived": data.get("archived"),
        "disabled": data.get("disabled"),
        "fork": data.get("fork"),
        "pushed_at": data.get("pushed_at"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "default_branch": data.get("default_branch"),
        "stargazers": data.get("stargazers_count"),
        "open_issues": data.get("open_issues_count"),
        # if the repo was renamed, GitHub returns the new full_name
        "full_name": data.get("full_name"),
    })

    # Recent commits on default branch (up to 100), to find last non-trivial.
    ok, code, commits = gh(f"repos/{owner}/{repo}/commits",
                           "-X", "GET", "-F", "per_page=100")
    if ok and isinstance(commits, list) and commits:
        rec["commits_scanned"] = len(commits)
        top = commits[0]["commit"]
        rec["last_commit_date"] = top["author"]["date"]
        rec["last_commit_msg"] = top["message"].splitlines()[0][:200]
        # walk for first non-trivial
        for c in commits:
            cm = c["commit"]
            msg = cm["message"].splitlines()[0] if cm["message"] else ""
            author = ((c.get("author") or {}).get("login")
                      or cm["author"].get("name") or "")
            if TRIVIAL_AUTHORS.search(author) or TRIVIAL_MSG.search(msg):
                continue
            rec["last_nontrivial_date"] = cm["author"]["date"]
            rec["last_nontrivial_msg"] = msg[:200]
            break
    else:
        rec["commits_scanned"] = 0
    return rec


def main():
    reliable = json.loads(RELIABLE.read_text())

    # unique repo -> list of cohorts that reference it
    repo_cohorts = {}
    for pr in reliable:
        for url in pr["app_repos"]:
            repo_cohorts.setdefault(url, {"cohorts": set(), "prs": []})
            repo_cohorts[url]["cohorts"].add(pr["cohort"])
            repo_cohorts[url]["prs"].append(int(pr["pr"]))

    urls = sorted(repo_cohorts)
    total = len(urls)
    print(f"unique repos to fetch: {total}", file=sys.stderr)

    done = 0
    for i, url in enumerate(urls, 1):
        cf = CACHE / f"{slug(url)}.json"
        if cf.exists():
            try:
                json.loads(cf.read_text())
                done += 1
                continue  # resume: already have it
            except json.JSONDecodeError:
                pass  # corrupt cache -> refetch

        host = host_of(url)
        owner, repo = owner_repo(url)
        rec = {"url": url, "host": host, "owner": owner, "repo": repo}

        if host == "github.com" and owner and repo:
            rec.update(fetch_github(owner, repo))
            time.sleep(0.5)  # gentle pacing
        else:
            rec.update({"exists": None, "needs_manual": True})  # non-GitHub forge

        cf.write_text(json.dumps(rec, indent=2))
        done += 1
        if i % 25 == 0:
            print(f"  {i}/{total} (cached={done})", file=sys.stderr)

    # ---- aggregate all cache files into repo_status.json ----
    status = {}
    for url in urls:
        cf = CACHE / f"{slug(url)}.json"
        rec = json.loads(cf.read_text())
        rec["cohorts"] = sorted(repo_cohorts[url]["cohorts"])
        rec["prs"] = sorted(repo_cohorts[url]["prs"])
        status[url] = rec
    OUT.write_text(json.dumps(status, indent=2))

    # ---- summary ----
    vals = list(status.values())
    gh_repos = [v for v in vals if v["host"] == "github.com"]
    print(f"\nwrote {OUT} ({len(status)} repos)", file=sys.stderr)
    print(f"  github.com:   {len(gh_repos)}", file=sys.stderr)
    print(f"  non-github:   {len(vals) - len(gh_repos)} (needs_manual)", file=sys.stderr)
    print(f"  exists=True:  {sum(1 for v in gh_repos if v.get('exists') is True)}",
          file=sys.stderr)
    print(f"  exists=False: {sum(1 for v in gh_repos if v.get('exists') is False)} "
          f"(deleted/404)", file=sys.stderr)
    print(f"  archived:     {sum(1 for v in gh_repos if v.get('archived'))}",
          file=sys.stderr)
    print(f"  fetch errors: {sum(1 for v in gh_repos if v.get('error'))}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
