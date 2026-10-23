# Which benchmarks to run

Orientation for choosing what to run with this adapter (state as of 2026-10-23). Leaderboards move fast; re-check the linked sources before quoting a number. How to run any of them: [Usage guide](USAGE.md).

## Short answer
1. **Terminal-Bench 4.0** is the current terminal benchmark. Use it for new headline numbers.
2. **Terminal-Bench 2.1** is superseded but still worth keeping as a cheap, widely published baseline (see below).
3. **SWE-bench Pro** (or **SWE-rebench**) for repository-level software engineering. **SWE-bench Verified** is saturated: use it only as a smoke test.

## Terminal-Bench: 2.1 vs 4.0
| | 2.1 | 4.0 |
|---|---|---|
| Status | superseded by 4.0 | current, a "continuous benchmark" with semantic versions |
| Tasks | 89 (a revision of 2.0 that fixed 28 tasks) | 66 (task set pruned and fixed) |
| Harbor dataset | `terminal-bench/terminal-bench-2-1` | `terminal-bench/terminal-bench@4.0.0` |
| Leaderboard | exists; community submissions closed, maintainers only | active |
| Environment | most tasks run on plain Docker | includes GPU and multi-container tasks; Harbor recommends Modal or Daytona |
| Time limit | per-task | flat 8 hours per task |

Why keep 2.1 as a baseline:
- Many models and agents have published 2.1 numbers, so it is the easiest way to compare against other agents' results.
- It is cheap enough to run locally on Docker.
- A like-for-like comparison needs the same dataset version: results from different versions are not interchangeable (Terminal-Bench says a new major version means "re-run").

Why it should not be your only number:
- Top agents now score in the 80s-90s on 2.1 (third-party reports), so it separates strong models poorly.
- Vals AI has stopped running it on new models.

What to do: run 2.1 once for continuity with earlier Mux results, and use 4.0 from here on. **The adapter has been smoke-tested on one 2.1 task only; it has not been run on 4.0 yet.** Pilot a few 4.0 tasks first. Its GPU and multi-container tasks may not work on a local Docker host.

Sources: [TB 2.1 announcement](https://www.tbench.ai/news/terminal-bench-2-1), [TB 4.0 announcement](https://www.tbench.ai/news/terminal-bench-4-0), [TB 2.1 repo](https://github.com/harbor-framework/terminal-bench-2-1), [Terminal-Bench repo](https://github.com/harbor-framework/terminal-bench), [Vals AI on 2.1](https://www.vals.ai/benchmarks/terminal-bench-2-1).

## Software engineering
| Benchmark | Measures | Harbor dataset | Verdict |
|---|---|---|---|
| SWE-bench Verified (500 tasks) | fix a real GitHub issue in a Python repo | `swe-bench/swe-bench-verified` | Saturated: top scores about 96-97%. OpenAI stopped reporting it in Feb 2026 over flawed tests and contamination. Smoke test only. |
| SWE-bench Pro (Scale AI) | harder, longer-horizon issues in Python, Go, TypeScript, JS | task folders in Harbor format at [scaleapi/SWE-bench_Pro-os](https://github.com/scaleapi/SWE-bench_Pro-os) | Recommended. Has a HARD subset of 51 tasks for a cheaper, more discriminative run. Vendor-reported scores are not comparable to Scale's own standardized board. |
| SWE-rebench | fresh real-world Python tasks, decontaminated, refreshed over time | `swe-rebench/swe-rebench-leaderboard` (860 tasks) | Good complement to Pro because it avoids contamination. |

Sources: [OpenAI on retiring Verified](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/), [Vals AI on Verified](https://www.vals.ai/benchmarks/swebench), [Verified on Harbor Hub](https://hub.harborframework.com/datasets/swe-bench/swe-bench-verified/latest), [SWE-bench Pro dataset card](https://huggingface.co/datasets/ScaleAI/SWE-bench_Pro), [SWE-rebench on Harbor Hub](https://hub.harborframework.com/datasets/swe-rebench/swe-rebench-leaderboard/latest).

## Suggested plan
| Goal | Run | Why |
|---|---|---|
| Continuity with earlier Mux numbers | Terminal-Bench 2.1, full set | same dataset, comparable to published 2.1 results |
| New headline number | Terminal-Bench 4.0, after a pilot | current, still discriminative |
| Repo-level coding | SWE-bench Pro HARD subset, then the full public set | harder than Verified, standardized by Scale |
| Contamination check | SWE-rebench | fresh tasks |
| Cheap regression after a Mux change | Terminal-Bench 2.1 with `-l 10`, plus your own local tasks | fast and cheap enough to repeat; use the same model and `-k` every time |

Run each at least 3 times (`-k 3`) before drawing conclusions: single runs are noisy.

## Not verified here
- That the adapter works on Terminal-Bench 4.0, SWE-bench Pro and SWE-rebench. Run a 1-3 task pilot of each first.
- Cost and wall-clock per full run. Measure with a small pilot (`-l 3`) and extrapolate; do not trust a guess.
- Leaderboard figures from third-party aggregator sites; use the official boards ([Terminal-Bench on Harbor Hub](https://hub.harborframework.com/datasets/terminal-bench/terminal-bench/latest?tab=leaderboard&leaderboard=4-0-0), [swebench.com](https://www.swebench.com/)) for any number you cite.
- The full list of Harbor datasets: browse [Harbor Hub](https://hub.harborframework.com/datasets) (it needs a browser). Others exist, including SWE-Marathon and SWE-Atlas; I did not assess them.
