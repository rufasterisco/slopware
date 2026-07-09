#!/usr/bin/env python3
"""
Extract upstream source repo URL(s) from Flathub PR patches.

READ-ONLY on patches/. Never modifies patch files.

Strategy (see METHODOLOGY.md, Step 3):
  - Only consider ADDED lines (starting with '+') in the patch.
  - Primary signal: a Flatpak `sources` entry with `"type": "git"` -> take its
    adjacent `"url"`. This is the app's upstream repo and naturally excludes
    dependency tarballs (crates.io, pypi, npm) which are type archive/file.
  - Secondary signal: `type: archive`/`file` whose url points at a source-forge
    code path (/archive/, /releases/download/, codeload, .git) -> normalize to
    the repo root. This catches apps shipped as tarballs rather than git.
  - Skip vendored dependency manifests (cargo-sources.json, *-sources.json,
    pip/npm generated files): the app repo lives in the manifest named after the
    app id, and dep files are pure noise.
  - Dedup repos within a PR (patch history often shows the same repo at several
    tags/commits).

Output: repos.json, keyed by PR number.
"""
import json, re, sys, os
from pathlib import Path
from collections import OrderedDict

PATCHES = Path("patches")
PRS_ALL = Path("prs_all.json")
OUT = Path("repos.json")

# Hosts we treat as code-hosting forges (for archive/tarball normalization).
FORGE_HOSTS = (
    "github.com", "gitlab.com", "gitlab.gnome.org", "gitlab.freedesktop.org",
    "codeberg.org", "gitlab.com", "sr.ht", "git.sr.ht", "bitbucket.org",
    "invent.kde.org", "salsa.debian.org", "framagit.org", "gitea",
    "codeload.github.com",
)

# Dependency-tarball hosts to always ignore even if they slip through.
DEP_HOSTS = (
    "static.crates.io", "crates.io", "files.pythonhosted.org", "pypi.org",
    "registry.npmjs.org", "registry.yarnpkg.com", "rubygems.org",
    "download.gnome.org", "ftp.gnome.org",
)

# Manifest/dep files we never scan for the app repo.
SKIP_FILE_RE = re.compile(
    r"(cargo-sources|generated-sources|-sources\.json|python3?-|pip-|"
    r"node-sources|npm-sources|yarn-sources|gomod|go\.sum|flatpak-cargo)",
    re.IGNORECASE,
)

# Match both JSON  ("type": "git")  and YAML  (type: git  |  - type: git).
# url may be quoted (JSON) or bare (YAML).
url_re = re.compile(r'["\']?url["\']?\s*:\s*["\']?([^"\'\s,}]+)')
type_re = re.compile(r'["\']?type["\']?\s*:\s*["\']?([A-Za-z0-9_-]+)')


def norm_git_url(u: str) -> str | None:
    """Normalize a URL to a canonical repo root, or None if not a forge repo."""
    if not u:
        return None
    if any(h in u for h in DEP_HOSTS):
        return None
    low = u.lower()
    if not any(h in low for h in FORGE_HOSTS):
        return None
    u = u.strip()
    # strip vcs scheme prefixes: git+https://, git+ssh://
    u = re.sub(r"^git\+", "", u)
    # ssh form git@host:owner/repo or ssh://git@host/owner/repo -> https
    u = re.sub(r"^ssh://", "https://", u)
    u = u.replace("git@github.com/", "github.com/")
    u = re.sub(r"^https?://git@", "https://", u)
    u = re.sub(r"^git@([^:/]+):", r"https://\1/", u)
    # api.github.com/repos/owner/repo -> github.com/owner/repo
    u = re.sub(r"api\.github\.com/repos/", "github.com/", u)
    # strip codeload -> github
    u = u.replace("codeload.github.com", "github.com")
    if not u.startswith("http"):
        u = "https://" + u
    # tarball/archive paths -> repo root
    #   .../owner/repo/archive/refs/tags/v1.0.tar.gz
    #   .../owner/repo/releases/download/v1/asset.tar.gz
    for marker in ("/archive/", "/releases/", "/-/archive/", "/-/tags/"):
        if marker in u:
            u = u.split(marker)[0]
            break
    u = re.sub(r"\.git$", "", u)
    u = u.rstrip("/")
    # keep only scheme://host/owner/repo (drop deeper paths, query, fragment)
    m = re.match(r"(https?://[^/]+/[^/]+/[^/#?]+)", u)
    if m:
        u = m.group(1)
    return u


def current_added_file(line, state):
    """Track which +++ file we're inside, so we can skip dep manifests."""
    if line.startswith("+++ b/"):
        state["file"] = line[6:].strip()
    elif line.startswith("diff --git"):
        state["file"] = None


def app_id_tokens(title: str):
    """Extract identifying tokens from a PR title / app-id.

    Flathub app-ids are reverse-DNS: com.github.shmlkv.VoiceInput,
    io.github.karlmh.srcbox, org.gnome.Foo. The last one or two components
    usually relate to the upstream owner/repo name. We return lowercased tokens
    to fuzzy-match against repo owner/name.
    """
    # pull an app-id-looking string out of the title ("Add com.foo.Bar" -> com.foo.Bar)
    m = re.search(r"([a-z0-9_]+(?:\.[A-Za-z0-9_]+){2,})", title or "")
    appid = m.group(1) if m else (title or "")
    parts = [p for p in re.split(r"[.\-_ ]+", appid.lower()) if p]
    # drop the reverse-dns prefix noise
    stop = {"com", "org", "io", "net", "dev", "app", "github", "gitlab",
            "codeberg", "gnome", "kde", "add", "page", "www", "me", "xyz",
            "fyi", "re", "sh", "eu"}
    return [p for p in parts if p not in stop and len(p) > 1]


def extract_from_patch(text: str):
    """Return list of {url, types:set, path_kind, host} evidence per unique repo."""
    order = []          # preserve first-seen order
    evidence = {}       # url -> {"types": set, "path": set}
    pending_type = None
    state = {"file": None}
    in_dep_file = False

    for raw in text.splitlines():
        current_added_file(raw, state)
        if state["file"]:
            in_dep_file = bool(SKIP_FILE_RE.search(state["file"]))

        if not raw.startswith("+") or raw.startswith("+++"):
            continue
        line = raw[1:]  # drop leading '+'

        tm = type_re.search(line)
        if tm:
            t = tm.group(1).lower()
            # ignore metainfo <url type="homepage"> etc. — those aren't sources
            if t in ("git", "archive", "file", "svn", "bzr", "dir", "patch",
                     "shell", "script", "extra-data"):
                pending_type = t

        um = url_re.search(line)
        if not um:
            continue
        url = um.group(1)

        repo = None
        path_kind = None
        if pending_type == "git":
            repo = norm_git_url(url)
            path_kind = "git"
        elif pending_type in ("archive", "file") and not in_dep_file:
            cand = norm_git_url(url)
            low = url.lower()
            if cand:
                if "/archive/" in low or "/-/archive/" in low or "codeload" in low:
                    repo, path_kind = cand, "archive"      # repo source snapshot
                elif "/releases/download/" in low:
                    repo, path_kind = cand, "release-asset"  # published asset (dep-ish)
                elif ".git" in low:
                    repo, path_kind = cand, "git"
        pending_type = None

        if repo:
            if repo not in evidence:
                evidence[repo] = {"types": set(), "path": set()}
                order.append(repo)
            if pending_type:
                evidence[repo]["types"].add(pending_type)
            if path_kind:
                evidence[repo]["path"].add(path_kind)

    return order, evidence


# Fallback: a "Source:" line in FLATHUB_SUBMISSION.md / PR template.
submission_src_re = re.compile(
    r'source\s*[:*]*\s*[:*]*\s*(https?://[^\s"\'`)>\]]+)', re.IGNORECASE)

# Fallback: metainfo <url type="homepage|bugtracker">...</url>. For most apps the
# homepage IS the upstream repo; bugtracker is .../issues (repo-derivable).
metainfo_url_re = re.compile(
    r'<url\s+type="(homepage|bugtracker)"\s*>\s*(https?://[^<\s]+)', re.IGNORECASE)


def extract_metainfo_repo(text: str):
    """Scan added metainfo lines for homepage/bugtracker repo URLs."""
    out, seen = [], set()
    for raw in text.splitlines():
        if not raw.startswith("+") or raw.startswith("+++"):
            continue
        for m in metainfo_url_re.finditer(raw[1:]):
            url = m.group(2)
            # bugtracker often ends in /issues -> norm_git_url strips to repo root
            repo = norm_git_url(url)
            if repo and repo not in seen:
                seen.add(repo)
                out.append(repo)
    return out


def extract_submission_source(text: str):
    """Scan added lines for a submission-template 'Source:' repo URL."""
    out = []
    seen = set()
    for raw in text.splitlines():
        if not raw.startswith("+") or raw.startswith("+++"):
            continue
        line = raw[1:]
        if "source" not in line.lower():
            continue
        for m in submission_src_re.finditer(line):
            repo = norm_git_url(m.group(1))
            if repo and repo not in seen:
                seen.add(repo)
                out.append(repo)
    return out


def rank_repos(order, evidence, title):
    """Attach a likely_app guess + reason to each repo, best candidate = True."""
    tokens = app_id_tokens(title)
    scored = []
    for url in order:
        ev = evidence[url]
        owner_repo = re.sub(r"https?://[^/]+/", "", url).lower()
        reasons = []
        score = 0
        # 1. app-id token appears in owner/repo -> strongest
        if tokens and any(tok in owner_repo for tok in tokens):
            score += 100
            reasons.append("appid-match")
        # 2. git source -> app-ish
        if "git" in ev["path"]:
            score += 20
            reasons.append("git-source")
        # 3. /archive/ snapshot -> app-ish; release asset -> dep-ish
        if "archive" in ev["path"]:
            score += 10
            reasons.append("archive-snapshot")
        if "release-asset" in ev["path"]:
            score -= 15
            reasons.append("release-asset")
        scored.append({"url": url, "score": score, "reasons": reasons,
                       "path": sorted(ev["path"])})
    if scored:
        best = max(s["score"] for s in scored)
        # mark the single best as likely_app (only if it beat the dep-penalty floor)
        for s in scored:
            s["likely_app"] = (s["score"] == best and best > 0)
    return scored


def main():
    prs = json.loads(PRS_ALL.read_text())
    meta = {p["number"]: p for p in prs}

    out = OrderedDict()
    no_repo = []
    host_counts = {}

    n_app_repos = 0
    for num in sorted(meta):
        pf = PATCHES / f"{num}.patch"
        if not pf.exists():
            continue
        text = pf.read_text(errors="replace")
        order, evidence = extract_from_patch(text)
        p = meta[num]
        ranked = rank_repos(order, evidence, p["title"])
        source = "manifest"
        # Fallback tier 2: no manifest repo -> PR-template "Source:" line.
        if not ranked:
            sub = extract_submission_source(text)
            if sub:
                source = "submission-md"
                ranked = [{"url": u, "score": 0, "reasons": ["submission-md"],
                           "path": ["submission-md"],
                           "likely_app": (i == 0)}  # first Source line = app
                          for i, u in enumerate(sub)]
        # Fallback tier 3: metainfo homepage/bugtracker repo URL.
        if not ranked:
            meta_repos = extract_metainfo_repo(text)
            if meta_repos:
                source = "metainfo"
                tokens = app_id_tokens(p["title"])
                ranked = []
                for u in meta_repos:
                    owner_repo = re.sub(r"https?://[^/]+/", "", u).lower()
                    app_match = bool(tokens and any(t in owner_repo for t in tokens))
                    ranked.append({"url": u, "score": 0,
                                   "reasons": ["metainfo",
                                               *(["appid-match"] if app_match else [])],
                                   "path": ["metainfo"], "likely_app": False})
                # prefer an app-id-matching homepage as the app; else first url
                app_idx = next((i for i, s in enumerate(ranked)
                                if "appid-match" in s["reasons"]), 0)
                ranked[app_idx]["likely_app"] = True
        app_repos = [s["url"] for s in ranked if s.get("likely_app")]
        n_app_repos += len(app_repos)
        out[str(num)] = {
            "cohort": p["cohort"],
            "name": p["title"],
            "created_at": p["created_at"],
            "state": p["state"],
            "repo_source": source,       # "manifest" | "submission-md" | "none"
            "app_repos": app_repos,      # best guess(es) at the actual app repo
            "all_repos": ranked,         # every extracted repo + evidence
        }
        if not ranked:
            out[str(num)]["repo_source"] = "none"
            no_repo.append(num)
        for s in ranked:
            host = re.sub(r"https?://", "", s["url"]).split("/")[0]
            host_counts[host] = host_counts.get(host, 0) + 1

    OUT.write_text(json.dumps(out, indent=2))

    # ---- summary to stderr (not part of the data file) ----
    total = len(out)
    with_repo = total - len(no_repo)
    multi = sum(1 for v in out.values() if len(v["all_repos"]) > 1)
    all_repos = [s["url"] for v in out.values() for s in v["all_repos"]]
    app_repos_flat = [r for v in out.values() for r in v["app_repos"]]
    uniq = len(set(all_repos))
    print(f"PRs processed:        {total}", file=sys.stderr)
    print(f"  with >=1 repo:      {with_repo}", file=sys.stderr)
    print(f"  with 0 repos:       {len(no_repo)}", file=sys.stderr)
    print(f"  with >1 repo:       {multi}", file=sys.stderr)
    print(f"repo mentions total:  {len(all_repos)}", file=sys.stderr)
    print(f"unique repos (all):   {uniq}", file=sys.stderr)
    print(f"likely-app repos:     {n_app_repos} "
          f"({len(set(app_repos_flat))} unique)", file=sys.stderr)
    print("host breakdown:", file=sys.stderr)
    for h, c in sorted(host_counts.items(), key=lambda x: -x[1]):
        print(f"  {c:4d}  {h}", file=sys.stderr)
    print(f"\nPRs with 0 repos ({len(no_repo)}): "
          + " ".join(map(str, no_repo)), file=sys.stderr)


if __name__ == "__main__":
    main()
