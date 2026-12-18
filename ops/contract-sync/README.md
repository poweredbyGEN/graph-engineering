# contract-sync — propagate backend contracts and the public MCP projection

gen-backend-v2 owns the generated contracts. Consumers vendor byte-identical copies or
derive their own artifacts from them, and each consumer has a freshness gate that turns red
while its copy is stale. `contract-sync` closes that loop: when a watched backend path
changes on `main`, it runs each consumer's own regeneration command and opens a PR only when
that produced a diff. Nobody files a ticket for a contract change, and nobody notices the
red gate first.

The MCP catalog's schema and contract records are a second watched source. An MCP-only
change regenerates `api-docs`; a backend change retains every backend consumer. Public docs
join both exact source clones in one PR (GEN-8246).

It never edits a generated artifact by hand — the consumer's own generator produces the
bytes — and it never merges a PR that is not green.

## What it does, per run

1. Resolve the backend and MCP source branches (`git ls-remote`).
2. Stop only if both SHAs match their successful-disposition checkpoints.
3. Clone the backend shallow and hash every watched file:
   `docs/generated/**` (`config/creation_cards.yml` and `config/model_capabilities.yml`
   were retired by GEN-13591 when the catalogue moved to Postgres `/v1/contracts`).
   The list of `<blob-sha> <path>` pairs is stored as
   `/var/lib/contract-sync/last-be-watched.tsv`.
4. Clone MCP separately and hash `src/gen_mcp_server/contracts/catalog-record/`'s
   `schema-paths.tsv` and `contract-paths.tsv`. Its SHA and manifest live in
   `last-mcp-sha` and `last-mcp-watched.tsv`. If both watched manifests are unchanged,
   record the new SHAs and stop — app code or README edits never clone a consumer.
5. Otherwise, for each consumer: fresh shallow clone, run its regeneration command, and
   look at `git status`. No diff means nothing to do.
6. On a diff: branch `auto/contract-sync-<be-sha8>` (api-docs appends `-<mcp-sha8>`), commit
   `chore: sync backend contracts to gen-backend-v2 <be-sha8>`, push, open a PR, poll the
   PR head's statuses, and merge once they are all success.
7. After a PR merges, or when a consumer's regeneration produces no diff, close every other
   open `auto/contract-sync-*` PR in that consumer whose backend sha is older, with a comment
   naming the newer sha or "main already in sync" (GEN-9537).
8. Advance the state only after every consumer reached a terminal disposition. A red check or
   a rebase conflict returns retry (11), so the state is not advanced and the next tick
   revisits the PR; a rebase conflict also closes the PR and drops its branch so the next tick
   regenerates from current main.

One line per consumer goes to stdout, which the unit sends to journald.

## Consumers

| Repo | Regeneration | Artifacts |
|---|---|---|
| `gen-mcp-server` | `scripts/refresh_contracts.py --backend-path <clone> --ref origin/main` inside `CONTRACT_SYNC_MCP_IMAGE` (default `python:3.12-bookworm`, which carries git); it re-vendors every artifact and moves the pins that must change with them (action-schema hash, catalog record, rc09 tool cards). A checkout without that script falls back to the bare `MCP_REGENERATE` vendor list. A checkout that carries `tests/refresh_live_contract_fixture.py` reads Rails contracts live from its own pinned revision, so it is skipped (a backend change cannot alter it, and its regeneration needs CI-built fixtures; GEN-13143) | `src/gen_mcp_server/contracts/`, the `.source` sidecars, `tests/test_rc05_typed_actions.py`, `tests/fixtures/rc09_tool_cards.json` |
| `gen-agentic` | copy from the backend clone, then `scripts/build_creation_card_artifact.py` inside the `gen-agentic-ci` image (`CONTRACT_SYNC_AGENTIC_IMAGE`, `--network none`) | `docs/generated/{vidsheet-operations-schema,vidsheet-semantic-draft-schema}.json` → `src/gen/contracts/` (`user-job-enums.json` retired by GEN-13591), plus the embedded `packages/gen-mcp-server/…/creation-cards.json` |
| `limitless-fe` | `node scripts/sync-vidsheet-contract.mjs` with `GEN_BACKEND_PATH=<clone>` (plain copy of the artifact if that script is gone) | `src/schema/vidsheets/contracts/…schema.json` + `.source.json` + `railsContract.generated.ts` |
| `api-docs` | offline `update-mcp-tools-snapshot.mjs --aliases-repo <mcp-clone> --ref <exact-sha>`; `sync-from-backend.mjs --backend <backend-clone> --mcp-repo <mcp-clone>`; `sync_mcp_surface.py --derive-servers --mcp-src <mcp-clone>` then its normal render | both OpenAPI copies, llms files, MCP snapshot/registry and the existing public surface; skipped while `sync-from-backend.mjs` is absent or still requires retired `config/creation_cards.yml` against a GEN-13591 DB-backed backend (`catalogue-contract-shape.json`) |

The gen-mcp-server list is the `MCP_REGENERATE` array at the top of the script. The other
`vendor_*.py` scripts are deliberately absent: `vendor_publish_platforms.py` reads
gen-backend-python and `vendor_layer_prompts.py` reads limitless-data, so a backend-v2 clone
cannot run them.

`limitless-fe`'s generator stamps a fresh `vendoredAt` on every run. When the artifact bytes
did not change there is nothing to ship, so those timestamp-only edits are reverted and the
consumer reports "no diff" — otherwise every run would open a PR containing only a clock.
The same rule reverts timestamp-only MCP snapshot changes. Tool registry and route rendering
remain owned by api-docs generators; the bot does not create a competing docs or routing model.
The surface generator derives hosts for its committed operation list and renders that list;
adding new operations requires its own supported surface-generation input.

## Adding a consumer

1. Append the repo name to the `CONSUMERS` array.
2. Add a `case` arm in `process_consumer()` and a `regen_<name>()` function next to the
   others. It receives the consumer clone and the backend clone, and must run the repo's own
   generator rather than writing an artifact by hand.
3. If the command can legitimately not exist yet, `return 20` with `SKIP_REASON` set; the
   consumer is then logged as skipped instead of failed.
4. Add the repo to the table above.

Consumers are cloned from `$CONTRACT_SYNC_GIT_BASE/$CONTRACT_SYNC_OWNER/<name>.git`.

## Run it by hand

```bash
# once, with the token in scope
sudo install -m 0600 ops/contract-sync/contract-sync.env.example /etc/contract-sync.env
sudo "${EDITOR:-vi}" /etc/contract-sync.env          # set GEN_GITEA_TOKEN
sudo systemctl start contract-sync.service
journalctl -u contract-sync -n 50

# offline dry run: regenerate and diff locally, plan the PR, never push
sudo DRY_RUN=1 bash ops/contract-sync/contract-sync.sh
```

`DRY_RUN=1` skips push, PR and merge and prints the planned branch, commit message, PR and
merge for each consumer. It still clones, regenerates and diffs, but preserves both durable
source checkpoints. A later real tick therefore still performs the planned work.

The offline test builds local bare repositories and runs the same code against them:

```bash
bash ops/contract-sync/test_contract_sync.sh     # fixtures under /mnt/data/tmp
python3 ops/contract-sync/test_contract_sync_pr_monitor.py
```

The shell test runs the monitor test as one of its cases, so the first command covers both.

## PR monitor

The sync timer leaves a red or conflicted PR open for a human. A second unit on
`qa-deploy-box`, `contract-sync-pr-monitor.py` (timer every 10 minutes), closes that gap: it
lists the open `auto/contract-sync-*` PRs in every consumer, reads the newest
`ci/woodpecker/*` status per context, and classifies each PR:

| Classification | Meaning |
|---|---|
| `RED` | a `ci/woodpecker/*` check is failing |
| `CONFLICT` | the PR is green but `mergeable=false` against its base (GEN-9537) |
| `STALE` | checks are pending or absent past `STALE_HOURS` |
| `OK` | green and mergeable |

PRs retain their existing per-PR Plane ticket mapping, while Slack incidents group
by consumer. The same monitor compares both active production MCP units and
deployed agentic with the Rails production contract and main. Lag alerts after
60 minutes, escalates to one consumer Plane incident at six hours, and respects
gen-deployd deployment windows. It also checks successful sync progress. The
same script's `--watchman` mode runs off-box from gen-prod's existing surface timer.

[Evidence, rollout and budgets](../../docs/ops/CONTRACT-SYNC-MONITOR.md) define the
source boundaries, missing agentic identity stamps and review-only installation.
Tests run offline with:

```bash
python3 ops/contract-sync/test_contract_sync_pr_monitor.py
python3 -m pytest ops/contract-sync/
```

## Install

```bash
sudo install -m 0644 ops/contract-sync/contract-sync.service /etc/systemd/system/
sudo install -m 0644 ops/contract-sync/contract-sync.timer   /etc/systemd/system/
sudo install -m 0644 ops/contract-sync/contract-sync-pr-monitor.service /etc/systemd/system/
sudo install -m 0644 ops/contract-sync/contract-sync-pr-monitor.py /usr/local/bin/contract-sync-pr-monitor.py
sudo systemctl daemon-reload
sudo systemctl enable --now contract-sync.timer contract-sync-pr-monitor.timer
```

Activation is orchestrator-owned after review. Install the off-box
`contract-sync-watchman.conf` drop-in on gen-prod and its Infisical-sourced env
as described in the linked runbook. Preserve existing live alert-policy and ticket
state. An existing timeout override also needs reconciliation with the reviewed unit.

The unit's `ExecStart` assumes the checkout at `/opt/agent-infra`; edit it (or a drop-in) if
the repo lives elsewhere.

## Disable

```bash
sudo systemctl disable --now contract-sync.timer
```

The state directory is `/var/lib/contract-sync`; deleting `last-be-sha` makes the next run
treat itself as a first run and re-check every consumer.

## Guardrails

- **Green means green.** Only a `success` status counts. A `failure`, `error` or `warning`
  is red; anything unrecognised is treated as pending. Newest status per context wins, by
  row id rather than API order. Red, pending and absent checks all leave the PR open and log
  it.
- **main's pipeline first.** A merge on a repo whose pipeline runs with `concurrency: 1`
  cancels the run for the previous main sha and leaves main with no verdict, which blocks
  every deploy gated on it. The script waits for main's own `ci/woodpecker/push/*` statuses
  to settle before merging; a repo with no such status has nothing to cancel.
- **No force-push, no branch reuse.** A branch for this backend sha that already has an open
  PR is that PR. A branch whose PR was closed by a human is an error, never a re-open.
  A retained MCP branch whose exact PR merged may return success on retry only with matching
  repository, base, head, input provenance and ancestry evidence. Its only permitted diff is
  the catalog mirror’s declared `served_sha` cells, checked through the consumer’s canonical
  parser in its normal runtime; every real cell/file change or unavailable proof still refuses
  (GEN-10539). This path makes no remote writes and keeps the all-consumer checkpoint gate.
  Branches are left in place after a merge. A rebase conflict is the exception: the bot closes
  its own PR and deletes that branch so the next tick creates a fresh one from current main.
- **The PR is never abandoned.** A red or still-running PR is left open and the state is not
  advanced, so the next tick re-checks the same PR. A hard failure — clone, regeneration,
  push, or the PR call itself — also does not advance the state. Only a merge or a no-diff
  disposition advances it, and either one closes the older superseded PRs.
- **One run at a time.** `flock /var/lib/contract-sync/lock`; an overlapping tick exits
  immediately instead of cloning a second copy of every consumer.
- **The token is never printed.** It appears only in a curl `Authorization` header.
  `test_contract_sync.sh` asserts that statically and with a sentinel value.

## Requirements

`bash`, `git` (with working git.gen.pro credentials — the unit relies on the box's git
credential helper, not on the API token), `python3` with `PyYAML` (for
`sync_model_capabilities.py`), `node`, `docker` with the `gen-agentic-ci` image, `curl` and `flock`.

The sync stops at the merge. gen-deployd deploys every consumer's main, including
`gen-mcp-server` to staging and to production (`mcp.gen.pro`).
