# Rerunning the "Democratizing Abandonware" test — Methodology

A replication and extension of Evangelos Paterakis' (GeopJr) informal study
["Democratizing Abandonware"](https://geopjr.dev/blog/democratizing-abandonware),
which checked how many Flathub PRs tagged **"AI Slop"** led to repositories that
were still maintained months later.

## What we change vs. the original

The original looked only at **AI Slop**–labelled PRs. We collect **two cohorts**
over the same time window so an abandonment rate can be compared against a
baseline:

- **AI Slop** — PRs carrying the `AI Slop` label.
- **Baseline** — all other Flathub PRs (no `AI Slop` label) in the same window.

We also **only collect raw data**. No maintained/abandoned verdict is applied by
script; that judgement is left for a later manual/analysis pass on the local data.

## Scope

- Repository searched: `flathub/flathub`
- Object type: pull requests
- Date window: `created:2026-01-01..2026-04-01` (inclusive of Apr 1, matching the
  blog's `created:<=2026-04-01`; the `AI Slop` label was introduced ~Jan 2026)

## Tooling

All standard CLI — no LLM, no browser, no packages installed.

| Tool | Version | Role |
|------|---------|------|
| `gh` | 2.70.0 | GitHub API access (auth + pagination) |
| `jq` | 1.7.1 | JSON slicing / dedup / aggregation |
| `curl` | 8.7.1 | Fetching PR `.patch` files |
| `python3` | 3.14.5 | extraction / status fetch / analysis scripts |
| `node` | 22.19.0 | available; not used (original used it) |

Run every step from the repo root. `gh` must be authenticated (`gh auth status`).

---

## Step 0 — Counts (sanity / framing)

The GitHub Search API returns a `total_count`, so a count-only query needs no full
dump:

```bash
# AI Slop count
gh api -X GET search/issues \
  --raw-field q='repo:flathub/flathub is:pr label:"AI Slop" created:2026-01-01..2026-04-01' \
  --jq '.total_count'

# Non-AI-Slop count
gh api -X GET search/issues \
  --raw-field q='repo:flathub/flathub is:pr -label:"AI Slop" created:2026-01-01..2026-04-01' \
  --jq '.total_count'
```

Result: AI Slop = 157, Baseline = 511, Total = 668.

**Caveat (labels):** GitHub search matches PRs that *currently* carry the label,
regardless of when the label was applied (labels aren't timestamped in search).
So "157" = PRs created in the window that carry the `AI Slop` label today.

---

## Step 1 — Fetch the full PR lists (both cohorts)

Paginated fetch of every PR in each cohort, projecting only the fields we need and
tagging each record with its `cohort`.

```bash
# AI Slop cohort -> ai_slop.json  (157 records)
gh api -X GET search/issues \
  --raw-field q='repo:flathub/flathub is:pr label:"AI Slop" created:2026-01-01..2026-04-01' \
  --field per_page=100 --paginate \
  --jq '.items[] | {number, title, url: .html_url, state, created_at, cohort: "ai_slop"}' \
  | jq -s '.' > ai_slop.json

# Baseline cohort -> baseline.json  (511 records)
gh api -X GET search/issues \
  --raw-field q='repo:flathub/flathub is:pr -label:"AI Slop" created:2026-01-01..2026-04-01' \
  --field per_page=100 --paginate \
  --jq '.items[] | {number, title, url: .html_url, state, created_at, cohort: "baseline"}' \
  | jq -s '.' > baseline.json
```

Each record: `number`, `title`, `url`, `state`, `created_at`, `cohort`.

Merge into one file and sanity-check:

```bash
jq -s 'add' ai_slop.json baseline.json > prs_all.json

jq length prs_all.json                                          # -> 668
jq '[.[]|select(.cohort=="ai_slop")]|length'  prs_all.json      # -> 157
jq '[.[]|select(.cohort=="baseline")]|length' prs_all.json      # -> 511
jq '[.[].number]|unique|length' prs_all.json                    # -> 668 (all unique)
```

**Artifacts:** `ai_slop.json`, `baseline.json`, `prs_all.json`

---

## Step 2 — Download every PR patch (persist to disk)

Patches are fetched to `patches/<pr>.patch` first and parsed later, so extraction
logic can be re-run without re-downloading. The loop is **resumable** (skips
already-downloaded non-empty files) and records failures instead of aborting.

```bash
mkdir -p patches
TOKEN=$(gh auth token)   # auth header raises the github.com rate limit

for num in $(jq -r '.[].number' prs_all.json); do
  out="patches/${num}.patch"
  [ -s "$out" ] && continue                      # resume: skip existing

  code=$(curl -sS -L -w '%{http_code}' \
    -H "Authorization: token $TOKEN" \
    -H "Accept: application/vnd.github.v3.patch" \
    -o "$out" "https://github.com/flathub/flathub/pull/${num}.patch")

  if [ "$code" = "200" ] && [ -s "$out" ]; then
    :                                            # success
  else
    echo "$num $code" >> patch_failures.log      # log and continue
    rm -f "$out"                                 # drop partial so it retries
  fi
done
```

Notes:
- `.patch` is served from `github.com`, not `api.github.com`.
- Failed/empty downloads are logged to `patch_failures.log` and the partial file
  removed, so a re-run retries only what's missing.

**Artifacts:** `patches/*.patch`, `patch_failures.log`

---

### Patch download outcome & 3 dropped PRs

665 / 668 patches downloaded. 3 PRs returned persistent GitHub errors on the
`.patch` endpoint (not a pipeline fault) and were **dropped from all cohort
files** so the PR list stays 1:1 with the patches on disk:

| PR | HTTP | cohort | app |
|----|------|--------|-----|
| 7818 | 500 | ai_slop | app.vercel.landonsoft.DisgaeaDSManager |
| 7758 | 404 | baseline | net.v38armageddon.WebSM |
| 7675 | 403 | baseline | im.bernard.Parolu |

Recorded in `skipped_prs.txt`. Effective cohorts after this step: **ai_slop 156,
baseline 509 (665 total)**.

---

## Step 3 — Extract source repos from patches (`extract_repos.py`)

Parse each `<pr>.patch` (READ-ONLY — patch files are never modified) to pull the
upstream repo URL(s) out of the added Flatpak manifest. Output: `repos.json`,
keyed by PR, plus a filtered `repos_reliable.json` (see below).

**Key realisation:** most Flathub manifests are **YAML**, not JSON. A JSON-only
regex (`"type": "git"`) silently missed 77% of PRs. The parser handles both:

- `"type": "git"` / `type: git` — take the adjacent `url`. This is the app's
  upstream repo and naturally excludes dependency tarballs (crates.io, PyPI,
  npm), which are `type: archive`/`file`.
- `type: archive`/`file` whose url is a forge **code path** — distinguished:
  - `/archive/…` or `/-/archive/…` or `codeload` → **repo source snapshot**
    (app-ish)
  - `/releases/download/…` → **published release asset** (dependency-ish, e.g.
    a bundled `xdotool`/`jq` tarball)
- Vendored dep manifests (`cargo-sources.json`, `*-sources.json`, `pip-*`, …)
  are skipped entirely.
- URL normalisation: `git+https://`, `git+ssh://`, `git@host:owner/repo`,
  `https://git@…`, `api.github.com/repos/…`, `codeload.…`, trailing `.git`/`/`
  → canonical `https://host/owner/repo`.

**App vs dependency ranking.** A PR can contain several repos (the app plus
bundled build deps). Rather than guess-and-discard, every repo is kept with
evidence and a `likely_app` flag. Score per repo:

- `+100` app-id token appears in `owner/repo` (e.g. `com.github.shmlkv.VoiceInput`
  → `shmlkv/voice-input-steamdeck`)
- `+20` git source · `+10` archive snapshot · `−15` release-asset (dep signal)

The best-scoring repo(s) in a PR get `likely_app: true`. Nothing is thrown away —
`all_repos` keeps every extracted repo + its evidence; `app_repos` is the
best-guess shortlist.

**Fallbacks (tagged by `repo_source`), used only when the manifest yields
nothing — lower confidence:**

1. `submission-md` — a `Source:` URL in the PR-template markdown.
2. `metainfo` — `<url type="homepage"|"bugtracker">` in the AppStream metainfo.
   For most apps the homepage *is* the repo; but this also catches
   proprietary/no-source apps that resolve to a Flathub-packaging repo or an
   issues-only repo (e.g. Sublime Text, Google Antigravity), so it is the
   shakiest tier.

**Step 3 result (`repos.json`, 665 PRs):**

| `repo_source` | count |
|---------------|------:|
| manifest | 561 |
| metainfo | 26 |
| submission-md | 1 |
| none | 77 |

### Decision: reliable-only working set (`repos_reliable.json`)

Per user direction ("work only on data we know is reliable, collect more
later"), the analysis set is restricted to **`repo_source == "manifest"` PRs
that have ≥1 `likely_app` repo** — the `metainfo`/`submission-md`/`none` tiers
are excluded (but preserved in `repos.json`).

| | PRs | unique app repos |
|--|----:|----:|
| ai_slop | 133 | 117 |
| baseline | 411 | 367 |
| **total** | **544** | **444** |

Sanity check vs the original study: it found **120 unique AI-Slop repos**; our
AI-Slop set is **117** (116 after the GitHub-only restriction below) — ~97%,
i.e. we reproduce his sample faithfully.

---

## Step 4 — Per-repo maintenance signals (`fetch_repo_status.py`)

For each **unique** `likely_app` repo (deduped; a repo referenced by both
cohorts is fetched once and tagged with both), collect raw signals via
`gh api` — **no maintained/abandoned verdict**. Writes one cache file per repo
to `repo_cache/<slug>.json` (resumable) and aggregates to `repo_status.json`.

Signals per repo:
- `exists` (False ⇒ 404/deleted/renamed-away), `archived`, `disabled`, `fork`
- `pushed_at`, `created_at`, `updated_at`, `default_branch`, `stargazers`
- `last_commit_date` / `last_commit_msg`
- `last_nontrivial_date` / `last_nontrivial_msg` — the most recent commit that is
  **not** a bot commit (dependabot/renovate/weblate/CI…), merge, version-bump, or
  README/CHANGELOG/translation-only change. Mirrors the blog's "ignore README /
  dependabot" rule. Scans up to 100 recent commits on the default branch.
- `cohorts`, `prs` — provenance back to the cohort(s)/PR(s) referencing the repo.

### Decision: GitHub-only automated fetch (non-GitHub tagged `needs_manual`)

`gh api` covers github.com. The ~35 non-GitHub repos (GitLab, Codeberg, KDE
Invent, sourcehut, …) are recorded with host + `needs_manual: true` and left for
a later pass (different APIs). This drop is **asymmetric** but negligible for the
question at hand:

| cohort | unique repos | non-GitHub dropped | % |
|--------|----:|----:|----:|
| ai_slop | 117 | 1 | 0.9% |
| baseline | 367 | 35 | 9.5% |

AI-Slop apps are almost exclusively GitHub-hosted (a mild finding in itself);
the baseline is more forge-diverse. Recorded as a limitation rather than fixed
now.

### Attrition summary (PR level, vs the original search count)

| stage | slop | base | total | slop share |
|-------|----:|----:|----:|----:|
| 0. original search count | 157 | 511 | 668 | 23.5% |
| 1. patches downloaded (−3) | 156 | 509 | 665 | 23.5% |
| 2. reliable extraction | 133 | 411 | 544 | 24.4% |
| 3. GitHub-only (Step 4 set) | 132 | 367 | 499 | 26.5% |

Filtering removes ~16% of the AI-Slop cohort but ~28% of the baseline, so the
analyzable set under-samples baseline-style apps (non-GitHub, packaged-tarball,
proprietary). Stated as a known limitation.

---

## Step 5 — Analysis (`analyze.py`)

Reads `repo_status.json` and writes both a machine file (`results.json`) and a
human report (`RESULTS.md`) with per-cohort metrics:

1. **Sample sizes** (unique / GitHub / non-GitHub, repos-in-both-cohorts)
2. **Deleted/404 rate** — the starkest signal (a submitted repo now gone)
3. **Recency of last non-trivial commit** — bucketed (`<1mo`, `1-3mo`, `3-6mo`,
   `>6mo`) for surviving repos
4. **Heuristic maintained-vs-abandoned** split

Key properties:
- **Fixed anchor date** `ANCHOR_DATE = 2026-07-08` (session date) for the
  "how long ago" math — re-running later does **not** shift results unless the
  anchor is changed. (No `Date.now()`.)
- **Heuristic, clearly labelled, not a per-repo verdict:** a repo counts as
  *abandoned* if it is **deleted** OR has **no non-trivial commit in ≥3 months**
  (blog's ~2–3mo rule); deleted repos are in the denominator.
- Operates only on the reliable, GitHub-only set (non-GitHub excluded).

### Headline results (see `RESULTS.md` for full tables)

| metric | AI Slop | Baseline |
|--------|--------:|---------:|
| GitHub repos | 116 | 332 |
| **deleted / 404** | **13 (11.2%)** | **16 (4.8%)** |
| ≥3mo stale (surviving) | 45 (43.7%) | 124 (39.2%) |
| **heuristic alive** | **50.0%** | **57.8%** |

Reading: the biggest difference is **outright deletion** — AI-Slop repos are
~2.3× more likely to have vanished. Among *surviving* repos the activity gap is
modest (43.7% vs 39.2% stale). Net heuristic survival 50% vs 58%. The blog's
AI-Slop survival was ~27% over ~6 months; our shorter window (~3–6mo) and
stricter dedup give ~50%, same direction.

---

## Files produced

| File | Contents |
|------|----------|
| `ai_slop.json` | AI-Slop-labelled PRs (156 after 3 dropped) |
| `baseline.json` | non-labelled PRs (509 after 3 dropped) |
| `prs_all.json` | merged 665, cohort-tagged |
| `skipped_prs.txt` | the 3 PRs dropped for persistent patch-fetch errors |
| `patches/<pr>.patch` | raw PR patch per PR (gitignored — re-downloadable) |
| `extract_repos.py` | Step 3 extractor (read-only on patches) |
| `repos.json` | all 665 PRs, every extracted repo + evidence + `repo_source` |
| `repos_reliable.json` | manifest-only working set (544 PRs / 444 unique repos) |
| `fetch_repo_status.py` | Step 4 fetcher (resumable, GitHub-only) |
| `repo_cache/<slug>.json` | raw per-repo API record (gitignored — resumable) |
| `repo_status.json` | aggregated per-repo maintenance signals |
| `analyze.py` | Step 5 analysis (fixed anchor date, heuristic split) |
| `results.json` | machine-readable per-cohort metrics |
| `RESULTS.md` | human-readable results report (tables) |

## Decisions log

- **Two cohorts**, not one: added a `baseline` (non-slop) cohort the original
  study lacked, to establish a comparison rate.
- **Raw data only**: no script applies a maintained/abandoned verdict; that
  judgement is left for a manual pass (as the blog author did).
- **Dropped 3 PRs** with unrecoverable patch-fetch errors (`skipped_prs.txt`).
- **Handle YAML and JSON** manifests (original bug was JSON-only).
- **Keep-all-repos-with-evidence** instead of guess-and-discard for the app-vs-
  dependency problem; `likely_app` flag + `all_repos` audit trail.
- **Reliable-only working set**: excluded `metainfo`/`submission-md`/`none`
  tiers from analysis (preserved in `repos.json` for a later pass).
- **GitHub-only** automated status fetch; non-GitHub repos tagged `needs_manual`.
- **Never modify patch files**; large/re-derivable artifacts gitignored.
- **Fixed anchor date** for recency math (reproducible; no wall-clock).
- **Heuristic abandonment is labelled as such** and computed by script from raw
  signals; `repo_status.json` stores no verdict, so the rule can be re-tuned.
- **Every stage emits JSON + (where a report is useful) Markdown**, so results
  are both machine-parseable and human-readable.
