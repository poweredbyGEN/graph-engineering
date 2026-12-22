# Ops — the parts that have to keep running

The layers above are things you invoke. These are things that run whether or not anyone
remembers them, because each one guards against a failure that is **invisible while it is
happening**.

| | Guards against |
|---|---|
| [`graphify/`](graphify) | A code graph that silently goes stale or fills with untracked scratch. A contaminated graph looks identical to a good one at the point of use. |
| [`adoption/`](adoption) | Shipping a practice nobody adopts. A skill that fires constantly and one that has never fired look the same from the outside. |
| [`contract-sync/`](contract-sync) | A backend contract change that reaches the consumers only when someone notices a red freshness gate. |
| [`ci_coverage_map.py`](ci_coverage_map.py) | PR CI that silently runs the whole suite. Without a fresh nightly test map nothing fails; every PR just takes an hour. |
| [`check-docs-accurate.py`](check-docs-accurate.py) | Documentation that describes code it no longer matches. |

## check-docs-accurate.py

```bash
python3 ops/check-docs-accurate.py
```

Fails when any markdown file in this repo claims a test count the suites do not have.

**Why it exists:** an audit on 2026-08-07 found **6 of 9 test-count claims in this repo's
own markdown were wrong**. <!-- historical --> The root README said loops had 18 tests when
it had 23; traces 17 when it had 53; `SETUP.md` claimed 51 total. Every one of those numbers was
*true when it was written*. Tests were added; the prose was never touched.

That is this repo's central argument turned on itself. A README that misreports its own test
count is a stale graph in a different costume: confidently specific, and wrong. So the claim
became checkable rather than remembered.

It runs as a check in [`../.evidence.toml`](../.evidence.toml), alongside the four suites —
the cheapest check in the set and the one most likely to fire, because prose rots faster
than code.

Two details worth knowing:

- It reads **preceding lines**, not just the line with the number. `SETUP.md` writes
  `cd harness/servers/verify-mcp` and `# 16 tests` two lines apart; judging that claim in
  isolation attributes it to nothing and lets it rot silently.
- It matches a bare `# 21` trailing a pytest command, not only the words "N tests". The
  first version missed those and under-reported — a checker that under-reports still gets
  trusted, which is worse than one that does not exist.

Sabotage-checked: rotting a count, rotting a bare count, and rotting the total each fail it.

**The escape hatch is real, so use it deliberately.** A line containing `<!-- historical -->`
is skipped, for prose that deliberately quotes a past wrong number to explain an incident.
Verified by sabotage: a genuinely stale claim carrying that marker is NOT caught. It is an
opt-out, not a nuance the checker can infer — which is why it has to be typed on purpose.

## ci_coverage_map.py

The one implementation of "run only the tests a change can reach" for the Python repositories. The nightly run records
which test executed which function; a PR selects the tests that ran the functions it touches.

A repository commits only `scripts/ci/coverage-map.json` and fetches this file at a pinned commit into `.ci-bin/`:

```json
{"package": "gen-mcp-server-coverage",
 "sources": {"src/gen_mcp_server": "gen_mcp_server"},
 "tests": ["tests", "contracts/tests"]}
```

```bash
PYTHONPATH=.ci-bin python -m pytest -p ci_coverage_map ...   # nightly: record
python .ci-bin/ci_coverage_map.py build .ci-coverage-shard.json.gz      # also after red tests
python .ci-bin/ci_coverage_map.py publish .ci-coverage-shard.json.gz    # needs GITEA_PACKAGE_TOKEN
python .ci-bin/ci_coverage_map.py fetch <shards>             # PR: newest complete map
```

A red nightly still publishes, because a failing test ran its code. A run reads only maps that began uploading at least
three hours before it started, so all its shards see the same one. The nightly guard (gen-ops `train/nightly_guard.py`)
restarts a killed nightly and reports a missing or old map.

## contract-sync/

```bash
bash ops/contract-sync/test_contract_sync.sh
```

gen-backend-v2 owns the generated contracts; every consumer vendors a copy and gates its
freshness. Between the backend merge and the consumer PR there used to be a person noticing
a red pipeline. [`contract-sync/`](contract-sync) runs the consumer's own generator against
backend `main` every 10 minutes and opens a PR only when that produces a diff, merging it
when the checks are green.

Its own failure mode is the one this directory exists for: a sync that silently stops
running looks exactly like a backend that never changed. So it logs one line per consumer to
journald, and the state file only advances when every consumer reached a terminal
disposition — a hard failure leaves the change queued for the next tick rather than dropped.

## graphify/ and adoption/

Both ship as systemd timers, capped at `CPUQuota=10%` so background work never
competes with a foreground agent. See [`graphify/README.md`](graphify/README.md) for the
graph freshness story, including the shrink-guard incident that burned 5h31m of CPU
re-deriving one error while `systemctl status` read `active (running)`.
