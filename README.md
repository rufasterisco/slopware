# Democratizing Abandonware — replication

> ⚠️ **All code in this repo was written by an AI (Claude) with no manual review.**
> Treat the scripts, methodology, and numbers as unverified. Do not trust results
> beyond that boundary — re-read the code and re-run before relying on anything.

A rerun of GeopJr's [*Democratizing Abandonware*](https://geopjr.dev/blog/democratizing-abandonware),
extended with a **baseline** cohort: are `AI Slop`–tagged Flathub apps abandoned
more than ordinary submissions from the same window (Jan–Apr 2026)?

## Findings at a glance

GitHub-hosted repos. "Abandoned" = deleted **or** no non-trivial commit in ≥3 months (as of 2026-07-08).

| metric | AI Slop | Baseline |
|--------|--------:|---------:|
| GitHub repos | 116 | 332 |
| **deleted / 404** | **11.2%** | **4.8%** |
| ≥3mo stale (surviving) | 43.7% | 39.2% |
| **abandoned (total)** | **50.0%** | **42.2%** |
| **alive** | **50.0%** | **57.8%** |

**Read:** AI-slop apps are abandoned somewhat more — but the gap is modest (~8pts)
and driven mostly by outright **deletion** (~2.3× the rate). Surviving repos age
about the same, and baseline apps get abandoned plenty too.

## vs. the original (AI Slop only)

| | Original | Ours |
|--|--------:|-----:|
| unique repos | 120 | 116 |
| maintained | 32 (**27%**) | 58 (**50%**) |
| abandoned | 88 (**73%**) | 58 (**50%**) |

We reproduce the **sample** (116 ≈ 120) but not the **verdict**: ~50% survival vs
his ~27%. The result is methodology-sensitive — mainly the staleness threshold and
manual-vs-heuristic judgement, checked at an early point in these PRs' lifetime.
Same direction (lots of abandonment), less damning number.

## Docs

- **[RESULTS.md](RESULTS.md)** — full result tables.
- **[METHODOLOGY.md](METHODOLOGY.md)** — every step, decision, and caveat; how to rerun.
