#!/usr/bin/env python3
"""Nothing a customer can see or use disappears with a code deletion (GEN-16317, mav 2027-01-01).

Three refactors removed about 300,000 lines and 3,937 tests in three days (b2b694b8ac, 09622387f6, f4b4e98cbf).
The abilities and the tests that guarded them went in the same commits, so every check stayed green. A week later
102 abilities were missing or unproven. This gate asks for the list BEFORE the merge.

A change that removes product code carries one table, docs/removals/<name>.tsv, a row per ability:
  ability   what the customer or another service could do, in plain words
  seen_60d  how often production used or showed it in the last 60 days (a number, counted, never guessed)
  old       what goes: source files and test names, comma separated, * allowed (one row covers at most 25 tests)
  decision  MOVED (same behavior, new place) | DEAD (nobody can reach it) | DROPPED (mav does not want it)
  new       MOVED: path:symbol that does it now
  proof     MOVED: a test that exists after the change | DEAD: how it was proven, callers in all repos and prod count
  ok        DROPPED: mav YYYY-MM-DD "his words"

Usage:
  removal_gate.py <repo dir> [base] [head] [--abilities <tsv>] [--repo <name>] [--repos-root <dir>]
  removal_gate.py --ci <repo dir> [--abilities <tsv>] [--repo <name>]
  removal_gate.py --staged <repo dir> [--repos-root <dir>]
Exit 0 pass, 1 blocked. Called by CI, pre-commit, handoff_preflight.py, ship.sh and ship-web.sh.
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import subprocess
import sys
import time
from collections import Counter
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Callable, NamedTuple

MAX_SOURCE_LINES = 3000
FREE_SOURCE_LINES = 300
FREE_TESTS = 5
MAX_TESTS_PER_ROW = 25
MAX_REPLACED_COPY_LINES = 200
MOVED_MIN_CHARS = 8
CI_FETCH_BUDGET_SECONDS = 110.0
COLUMNS = ("ability", "seen_60d", "old", "decision", "new", "proof", "ok")
REQUIRED_ABILITY_COLUMNS = ("ability", "repo", "test", "status")
ABILITY_COLUMNS = ("ability", "repo", "test", "status", "reason")
ABILITY_STATUSES = ("covered", "open", "dropped")
ABILITIES_RELPATH = "ops/abilities.tsv"
DEFAULT_ABILITIES = Path(__file__).resolve().with_name("abilities.tsv")
LEDGER = re.compile(r"^docs/removals/[^/]+\.tsv$")
SOURCE = re.compile(
    r"^(?:.*/)?(?:(?:src|app|lib|skills|prompts|config|db|routes)/.*\.(?:py|rb|ts|tsx|js|jsx|md|ya?ml|sql)|routes\.(?:py|rb|ts|tsx|js|jsx))$"
)
COPY_OR_CONSTANTS = re.compile(r"(?:^|/)(?:constants|copy)/|(?:^|/)[^/]*(?:copy|constants)[^/]*\.[a-z]+$", re.IGNORECASE)
TEST_PATH = re.compile(r"(?:^|/)(?:tests?|specs?|__tests__|e2e|playwright)/|(?:^|/)test_[^/]+\.py$|_spec\.rb$|\.(?:test|spec)\.[jt]sx?$")
TEST_PATHSPECS = (
    ":(glob)**/tests/**",
    ":(glob)**/test/**",
    ":(glob)**/specs/**",
    ":(glob)**/spec/**",
    ":(glob)**/__tests__/**",
    ":(glob)**/e2e/**",
    ":(glob)**/playwright/**",
    ":(glob)**/test_*.py",
    ":(glob)**/*_spec.rb",
    ":(glob)**/*.test.*",
    ":(glob)**/*.spec.*",
)
TEST_NAME = re.compile(
    r"""^\s*(?:async\s+)?(?:def\s+(?P<py>test_\w+)|(?P<call>(?:it|test|specify)(?:\.\w+)*(?:\([^)]*\))?(?:\.\w+)*)\s*\(?\s*["'`](?P<js>.+?)["'`]\s*(?:,|do\b|\)))"""
)
SKIP_MODIFIER = re.compile(r"\.(?:skip|todo|only|fixme)\b")
PY_SKIP_DECORATOR = re.compile(r"^\s*@(?:pytest\.mark\.(?:skip|skipif|xfail)\b|unittest\.skip(?:If|Unless)?\b)")
PY_EMPTY_STMT = re.compile(r"^\s*(?:pass|\.\.\.|assert\s+True)\s*(?:#.*)?$")
PY_SKIP_CALL = re.compile(r"^\s*(?:pytest\.skip|self\.skipTest)\s*\(")
JS_SKIP_CALL = re.compile(r"^\s*(?:test|it|ctx|context)\.(?:skip|fixme)\s*\(")
RB_SKIP_OPT = re.compile(r",\s*skip\s*:")
RB_SKIP_CALL = re.compile(r"^\s*(?:skip|pending)\b")
MAV_SAID = re.compile(r'\bmav \d{4}-\d{2}-\d{2} ".{3,}"')
CI_DEEPEN_STEPS = ("--deepen=64", "--deepen=256", "--unshallow")


def _git_run(
    repo: Path,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: float = 120,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(repo), *args],
        capture_output=True, text=True, errors="replace", timeout=timeout, env=env,
    )


def git(repo: Path, *args: str) -> str:
    done = _git_run(repo, *args)
    if done.returncode not in (0, 1):
        raise RuntimeError(f"REMOVAL_GATE_GIT: {' '.join(args[:3])}: {done.stderr.strip()[:200]}")
    return done.stdout


def show_file(repo: Path, ref: str, path: str) -> str | None:
    if not path:
        return None
    done = _git_run(repo, "show", f"{ref}:{path}")
    return done.stdout if done.returncode == 0 else None


def is_source(path: str) -> bool:
    return bool(SOURCE.match(path)) and not TEST_PATH.search(path) and "/generated/" not in path


def _has_py_skip_decorator(lines: list[str], idx: int) -> bool:
    j = idx - 1
    while j >= 0:
        s = lines[j].strip()
        if not s or s.startswith("#"):
            j -= 1
            continue
        if PY_SKIP_DECORATOR.match(lines[j]):
            return True
        if s.startswith("@"):
            j -= 1
            continue
        # Handle closing line of a multi-line decorator directly above def.
        if s.endswith(")"):
            depth = s.count(")") - s.count("(")
            j -= 1
            while j >= 0 and depth > 0:
                if PY_SKIP_DECORATOR.match(lines[j]):
                    return True
                depth += lines[j].count(")") - lines[j].count("(")
                j -= 1
            continue
        break
    return False


def _py_test_state(lines: list[str], idx: int) -> str:
    if _has_py_skip_decorator(lines, idx):
        return "skipped"
    def_indent = len(lines[idx]) - len(lines[idx].lstrip())
    k = idx
    depth = 0
    while k < len(lines):
        code = lines[k].split("#", 1)[0]
        depth += code.count("(") - code.count(")")
        if depth <= 0 and code.rstrip().endswith(":"):
            break
        k += 1
    body: list[str] = []
    for raw in lines[k + 1:]:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if len(raw) - len(raw.lstrip()) <= def_indent:
            break
        body.append(s)
    # Strip a single leading docstring if present.
    if body:
        q = '"""' if body[0].startswith('"""') else ("'''" if body[0].startswith("'''") else "")
        if q:
            if body[0].count(q) >= 2 and len(body[0]) > 3:
                body = body[1:]
            else:
                end = next((n for n in range(1, len(body)) if q in body[n]), None)
                if end is not None:
                    body = body[end + 1:]
    if not body or all(PY_EMPTY_STMT.match(stmt) for stmt in body):
        return "empty"
    return "skipped" if PY_SKIP_CALL.match(body[0]) else "active"


def _js_test_state(lines: list[str], idx: int, call: str) -> str:
    if SKIP_MODIFIER.search(call):
        return "skipped"
    line = lines[idx]
    if "{" not in line:
        # Look ahead for opening brace unless this call ends with no callback (todo-style).
        nxt = next((lines[j].strip() for j in range(idx + 1, min(len(lines), idx + 4)) if lines[j].strip() and not lines[j].strip().startswith("//")), "")
        if re.search(r"""["'`]\s*\)\s*;?\s*$""", line) and "=>" not in line and "function" not in line and "{" not in nxt:
            return "empty"
        return "active"
    after = line[line.index("{") + 1:]
    if "}" in after:
        inner = re.sub(r"/\*.*?\*/|//.*", "", after[:after.index("}")]).strip()
        if not inner:
            return "empty"
        return "skipped" if JS_SKIP_CALL.match(inner) else "active"
    in_block = False
    for raw in lines[idx + 1:]:
        s = raw.strip()
        if in_block:
            if "*/" in s:
                s = s.split("*/", 1)[1].strip()
                in_block = False
            else:
                continue
        s = re.sub(r"/\*.*?\*/", "", s).strip()
        if s.startswith("/*"):
            in_block = True
            continue
        if not s or s.startswith("//"):
            continue
        if s.startswith("}"):
            return "empty"
        return "skipped" if JS_SKIP_CALL.match(s) else "active"
    # Single-line snippet without closing brace (e.g. header grep).
    return "active"


def _rb_test_state(lines: list[str], idx: int) -> str:
    line = lines[idx]
    if RB_SKIP_OPT.search(line):
        return "skipped"
    if re.search(r"\bdo\b(?:\s*\|[^|]*\|)?\s*(?:#.*)?$", line):
        for raw in lines[idx + 1:]:
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            if s == "end":
                return "empty"
            return "skipped" if RB_SKIP_CALL.match(s) else "active"
        return "active"
    return "active"


def extract_test_states(text: str) -> dict[str, str]:
    """Map each declared test name in text to 'active', 'skipped', or 'empty'."""
    lines = text.splitlines()
    states: dict[str, str] = {}
    for idx, line in enumerate(lines):
        m = TEST_NAME.match(line)
        if not m:
            continue
        if m.group("py"):
            name = m.group("py")
            state = _py_test_state(lines, idx)
        else:
            name = m.group("js")
            call = m.group("call") or ""
            if re.search(r"\bdo\b(?:\s*\|[^|]*\|)?\s*(?:#.*)?$", line) or RB_SKIP_OPT.search(line):
                state = _rb_test_state(lines, idx)
            else:
                state = _js_test_state(lines, idx, call)
        states[name] = state
    return states


def extract_test_names(text: str) -> set[str]:
    """Return non-skipped test names declared in text."""
    return {name for name, state in extract_test_states(text).items() if state != "skipped"}


def _test_pairs(repo: Path, ref: str) -> dict[tuple[str, str], str]:
    found = git(repo, "grep", "-nE", r"^[[:space:]]*(async )?(def test_|it[ (.]|test[ (.]|specify[ (])", ref, "--", *TEST_PATHSPECS)
    pairs: dict[tuple[str, str], str] = {}
    for line in found.splitlines():
        parts = line.split(":", 3)
        if len(parts) != 4:
            continue
        _, path, _, snippet = parts
        for name, state in extract_test_states(snippet).items():
            if state != "skipped":
                pairs[(path, name)] = state
    return pairs


def test_names(repo: Path, ref: str) -> set[str]:
    return {name for _, name in _test_pairs(repo, ref)}


def _is_lost_transition(old_state: str, new_state: str | None) -> bool:
    if new_state is None or new_state == "skipped":
        return True
    return old_state == "active" and new_state == "empty"


def _source_lines_removed(repo: Path, fork: str, head: str, src_rows: list[tuple[int, int, str]]) -> int:
    """Count removed source lines that are neither replaced in the same file nor moved inside this PR."""
    if not src_rows:
        return 0
    per_file_net = sum(max(0, gone - new) for new, gone, _ in src_rows)
    if per_file_net == 0:
        return 0
    src_paths = [path for _, _, path in src_rows]
    diff = git(repo, "diff", "-M", "-U0", "--no-color", fork, head, "--", *src_paths)
    deleted: Counter[str] = Counter()
    added: Counter[str] = Counter()
    for line in diff.splitlines():
        if line.startswith(("---", "+++", "@@")):
            continue
        if line.startswith("-"):
            s = line[1:].strip()
            if s:
                deleted[s] += 1
        elif line.startswith("+"):
            s = line[1:].strip()
            if len(s) >= MOVED_MIN_CHARS:
                added[s] += 1
    moved_unmatched = sum((deleted - added).values())
    return min(per_file_net, moved_unmatched)


def _lost_tests(repo: Path, fork: str, head: str, touched_tests: list[str]) -> set[str]:
    """Compare (path, name) test states; allow 1-to-1 moves to newly added test pairs in the same PR."""
    if not touched_tests:
        return set()
    gone_pairs: list[tuple[str, str, str]] = []
    gained_by_name: dict[str, list[str]] = {}
    for path in sorted(set(touched_tests)):
        old_body = show_file(repo, fork, path)
        new_body = show_file(repo, head, path)
        old_states = extract_test_states(old_body) if old_body is not None else {}
        new_states = extract_test_states(new_body) if new_body is not None else {}
        for name, old_state in old_states.items():
            if _is_lost_transition(old_state, new_states.get(name)):
                gone_pairs.append((path, name, old_state))
        for name, new_state in new_states.items():
            if name not in old_states and new_state != "skipped":
                gained_by_name.setdefault(name, []).append(new_state)
    lost: set[str] = set()
    for path, name, old_state in gone_pairs:
        candidates = gained_by_name.get(name) or []
        match_idx = next(
            (idx for idx, st in enumerate(candidates) if not _is_lost_transition(old_state, st)),
            None,
        )
        if match_idx is not None:
            candidates.pop(match_idx)
        else:
            lost.add(f"{path}::{name}")
    return lost


class _ReplacedCopyCheck(NamedTuple):
    repo: Path
    fork: str
    head: str
    files: list[str]
    lines: int
    lost: set[str]
    file_gone: dict[str, int]
    added_files: list[str]
    src_rows: list[tuple[int, int, str]]


def _is_replaced_copy_file(ctx: _ReplacedCopyCheck) -> bool:
    """Allow replacing one small copy or constants file when no test is lost."""
    if len(ctx.files) != 1 or ctx.lost or ctx.lines >= FREE_SOURCE_LINES:
        return False
    deleted_path = ctx.files[0]
    if not COPY_OR_CONSTANTS.search(deleted_path) or ctx.file_gone.get(deleted_path, 0) > MAX_REPLACED_COPY_LINES:
        return False
    if any(is_source(p) and not p.endswith(".md") for p in ctx.added_files):
        return True
    stem = Path(deleted_path).stem
    for new, _gone, path in ctx.src_rows:
        if new <= 0 or path == deleted_path:
            continue
        before = show_file(ctx.repo, ctx.fork, path) or ""
        after = show_file(ctx.repo, ctx.head, path) or ""
        if stem in before and stem not in after:
            return True
    return False


def repo_name_for(repo: Path, explicit: str | None = None) -> str:
    raw = explicit or os.environ.get("CI_REPO_NAME") or ""
    if not raw:
        done = _git_run(repo, "remote", "get-url", "origin")
        raw = done.stdout.strip() if done.returncode == 0 else ""
    base = raw.rstrip("/").rsplit("/", 1)[-1] if raw else repo.resolve().name
    return base[:-4] if base.endswith(".git") else base


def removed(repo: Path, base: str, head: str) -> tuple[list[str], int, set[str]]:
    """Deleted source files, removed source lines (moved lines excluded), and lost path::test pairs."""
    span = f"{base}...{head}"
    fork = git(repo, "merge-base", base, head).strip()
    stat = [line.split("\t") for line in git(repo, "diff", "-M", "--numstat", span).splitlines()]
    touched = [row for row in stat if len(row) == 3 and row[0] != "-"]
    src_rows = [(int(new), int(gone), path) for new, gone, path in touched if is_source(path)]
    file_gone = {path: gone for _, gone, path in src_rows}
    lines = _source_lines_removed(repo, fork, head, src_rows)
    files = [p for p in git(repo, "diff", "-M", "--diff-filter=D", "--name-only", span).splitlines() if is_source(p)]
    added_files = git(repo, "diff", "-M", "--diff-filter=A", "--name-only", span).splitlines()
    touched_tests = [
        p for p in git(repo, "diff", "--no-renames", "--name-only", span).splitlines() if TEST_PATH.search(p)
    ]
    lost = _lost_tests(repo, fork, head, touched_tests)
    ctx = _ReplacedCopyCheck(repo, fork, head, files, lines, lost, file_gone, added_files, src_rows)
    if _is_replaced_copy_file(ctx):
        files = []
    return files, lines, lost


def moved(repo: Path, head: str, row: dict[str, str], tests: set[str]) -> str | None:
    path, _, symbol = row["new"].partition(":")
    body = show_file(repo, head, path) or ""
    if not body or not symbol or symbol not in body:
        return f"new '{row['new']}' must be path:symbol that exists after the change"
    return None if any(t in tests for t in re.split(r"\s*,\s*", row["proof"])) else f"proof '{row['proof']}' names no existing test"


def dead(_repo: Path, _head: str, row: dict[str, str], _tests: set[str]) -> str | None:
    if int(row["seen_60d"]):
        return f"DEAD but production used it {row['seen_60d']} times in 60 days"
    return None if len(row["proof"]) >= 20 else "DEAD needs its proof: callers in every repo and the production count"


def dropped(_repo: Path, _head: str, row: dict[str, str], _tests: set[str]) -> str | None:
    return None if MAV_SAID.search(row["ok"]) else 'DROPPED needs ok = mav YYYY-MM-DD "his words"'


DECISIONS: dict[str, Callable[[Path, str, dict[str, str], set[str]], str | None]] = {
    "MOVED": moved, "DEAD": dead, "DROPPED": dropped,
}


def read_rows(repo: Path, base: str, head: str) -> list[dict[str, str]]:
    changed = git(repo, "diff", "--diff-filter=AM", "--name-only", f"{base}...{head}").splitlines()
    rows: list[dict[str, str]] = []
    for path in filter(LEDGER.match, changed):
        body = show_file(repo, head, path) or ""
        for row in csv.DictReader(body.splitlines(), delimiter="\t"):
            rows.append({c: (row.get(c) or "").strip() for c in COLUMNS})
    return rows


def row_problem(repo: Path, head: str, row: dict[str, str], tests: set[str]) -> str | None:
    if not row["ability"] or not row["seen_60d"].isdigit():
        return "needs the ability in plain words and a counted seen_60d"
    decide = DECISIONS.get(row["decision"])
    return decide(repo, head, row, tests) if decide else f"decision must be one of {', '.join(DECISIONS)}"


def parse_abilities_text(text: str, source: str = ABILITIES_RELPATH) -> tuple[list[dict[str, str]], list[str]]:
    reader = csv.DictReader(text.splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE)
    if not reader.fieldnames or any(col not in reader.fieldnames for col in REQUIRED_ABILITY_COLUMNS):
        return [], [f"ABILITY_LIST_INVALID: {source} must have columns {', '.join(REQUIRED_ABILITY_COLUMNS)}"]
    rows = [{c: (raw.get(c) or "").strip() for c in ABILITY_COLUMNS} for raw in reader]
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for idx, row in enumerate(rows, 2):
        label = row["ability"][:60] or f"line {idx}"
        key = (row["repo"], row["ability"])
        if not row["ability"] or not row["repo"]:
            problems.append(f"ABILITY_ROW_INVALID: {label}: needs ability and repo")
        elif key in seen:
            problems.append(f"ABILITY_ROW_INVALID: {label}: duplicate row for {row['repo']}")
        elif row["status"] not in ABILITY_STATUSES:
            problems.append(f"ABILITY_ROW_INVALID: {label}: status must be one of {', '.join(ABILITY_STATUSES)}")
        elif row["status"] == "covered":
            file_path, sep, test_name = row["test"].partition("::")
            if not (sep and file_path and test_name):
                problems.append(f"ABILITY_ROW_INVALID: {label}: covered row needs file::name test")
        elif row["test"]:
            problems.append(f"ABILITY_ROW_INVALID: {label}: {row['status']} row must not name a test")
        elif row["status"] == "dropped" and not MAV_SAID.search(row["reason"]):
            problems.append(f'ABILITY_ROW_INVALID: {label}: dropped row needs reason = mav YYYY-MM-DD "his words"')
        seen.add(key)
    return rows, problems


def read_abilities(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    if not path.is_file():
        return [], [f"ABILITY_LIST_MISSING: {path}"]
    return parse_abilities_text(path.read_text(encoding="utf-8"), str(path))


def _find_product_repo(gen_ops_repo: Path, product_repo: str, repos_root: Path | None) -> Path | None:
    env_root = os.environ.get("GEN_REPOS_ROOT")
    roots = [r for r in (repos_root, Path(env_root) if env_root else None, gen_ops_repo.resolve().parent, Path.home() / "projects") if r]
    for root in roots:
        candidate = root / product_repo
        if (candidate / ".git").exists():
            return candidate
    return None


def _test_exists_in_product_repo(
    gen_ops_repo: Path,
    product_repo: str,
    test_spec: str,
    repos_root: Path | None = None,
) -> str | None:
    file_path, sep, test_name = test_spec.partition("::")
    if not (sep and file_path and test_name):
        return f"invalid replacement test '{test_spec}' (expected file::name)"
    target = _find_product_repo(gen_ops_repo, product_repo, repos_root)
    if target is None:
        return f"product repo '{product_repo}' not found to verify replacement test '{test_spec}'"
    ref = "origin/main" if _git_run(target, "rev-parse", "--verify", "origin/main").returncode == 0 else "HEAD"
    body = show_file(target, ref, file_path)
    if body is None or test_name not in extract_test_names(body):
        return f"replacement test '{test_spec}' not found in {product_repo}@{ref}"
    return None


def _weakening_problem(
    gen_ops_repo: Path,
    old_row: dict[str, str],
    new_row: dict[str, str],
    repos_root: Path | None,
) -> str | None:
    if old_row["status"] != "covered" or MAV_SAID.search(new_row["reason"]):
        return None
    label = new_row["ability"][:80]
    if new_row["status"] != "covered":
        return f'ABILITY_WEAKENED: {label}: changed covered -> {new_row["status"]}; needs reason = mav YYYY-MM-DD "his words"'
    if new_row["test"] == old_row["test"]:
        return None
    if not new_row["reason"]:
        return f'ABILITY_WEAKENED: {label}: changed test {old_row["test"]} -> {new_row["test"]} without reason'
    err = _test_exists_in_product_repo(gen_ops_repo, new_row["repo"], new_row["test"], repos_root)
    return f"ABILITY_WEAKENED: {label}: {err}" if err else None


def check_abilities_diff(
    gen_ops_repo: Path,
    before_text: str,
    after_text: str,
    *,
    repos_root: Path | None = None,
) -> list[str]:
    """Block silent weakening, deletion, or unverified test re-pointing in ops/abilities.tsv (GEN-16317)."""
    after_rows, problems = parse_abilities_text(after_text)
    if problems:
        return problems
    if not before_text.strip():
        return []
    before_rows, _ = parse_abilities_text(before_text)
    after_map = {(r["repo"], r["ability"]): r for r in after_rows}
    for old_row in before_rows:
        key = (old_row["repo"], old_row["ability"])
        new_row = after_map.get(key)
        if new_row is None:
            problems.append(
                f'ABILITY_ROW_DELETED: {old_row["ability"][:80]} ({old_row["repo"]}) deleted; '
                'keep row as status=dropped with reason = mav YYYY-MM-DD "his words"'
            )
            continue
        if issue := _weakening_problem(gen_ops_repo, old_row, new_row, repos_root):
            problems.append(issue)
    return problems


def check_abilities_staged(repo: Path, *, repos_root: Path | None = None) -> list[str]:
    """Pre-commit check in gen-ops: compare HEAD:ops/abilities.tsv against staged ops/abilities.tsv."""
    if not git(repo, "diff", "--cached", "--name-only", "--", ABILITIES_RELPATH).strip():
        return []
    before = show_file(repo, "HEAD", ABILITIES_RELPATH) or ""
    after = show_file(repo, "", ABILITIES_RELPATH)
    if after is None:
        return [f"ABILITY_LIST_MISSING: {ABILITIES_RELPATH} deleted from index"]
    return check_abilities_diff(repo, before, after, repos_root=repos_root)


def ability_counts(path: Path | None, repo_name: str) -> tuple[int, int, int, int]:
    """Return (checked, covered, open, dropped) counts for repo_name."""
    if path is None or not path.is_file():
        return (0, 0, 0, 0)
    rows, problems = read_abilities(path)
    if problems:
        return (0, 0, 0, 0)
    scoped = [r for r in rows if r["repo"] == repo_name]
    cov = sum(1 for r in scoped if r["status"] == "covered")
    opn = sum(1 for r in scoped if r["status"] == "open")
    drp = sum(1 for r in scoped if r["status"] == "dropped")
    return (len(scoped), cov, opn, drp)


def check_abilities(
    repo: Path,
    base: str = "origin/main",
    head: str = "HEAD",
    abilities: Path | None = None,
    repo_name: str | None = None,
) -> list[str]:
    """Fail if this PR removes, moves or renames a linked ability test without updating ops/abilities.tsv."""
    path = abilities if abilities is not None else (DEFAULT_ABILITIES if DEFAULT_ABILITIES.is_file() else None)
    if path is None:
        return []
    rows, problems = read_abilities(path)
    if problems:
        return problems
    target_repo = repo_name_for(repo, repo_name)
    linked = [row for row in rows if row["repo"] == target_repo and row["status"] == "covered"]
    if not linked:
        return []
    touched = set(git(repo, "diff", "--no-renames", "--name-only", f"{base}...{head}").splitlines())
    affected = [row for row in linked if row["test"].partition("::")[0] in touched]
    if not affected:
        return []
    fork = git(repo, "merge-base", base, head).strip()
    cache: dict[tuple[str, str], dict[str, str]] = {}

    def states_at(ref: str, file_path: str) -> dict[str, str]:
        key = (ref, file_path)
        if key not in cache:
            body = show_file(repo, ref, file_path)
            cache[key] = extract_test_states(body) if body is not None else {}
        return cache[key]

    for row in affected:
        file_path, _, test_name = row["test"].partition("::")
        old_state = states_at(fork, file_path).get(test_name)
        new_state = states_at(head, file_path).get(test_name)
        if old_state is not None and _is_lost_transition(old_state, new_state):
            reason = "skipped or emptied" if new_state in ("skipped", "empty") else "removed or renamed"
            problems.append(
                f"ABILITY_TEST_MISSING: {row['ability'][:80]} "
                f"({row['test']} {reason}; restore test or update ops/abilities.tsv)"
            )
    return problems


def verify_abilities(
    repo: Path,
    ref: str = "HEAD",
    abilities: Path | None = None,
    repo_name: str | None = None,
) -> list[str]:
    """Verify every covered row for this repo points to a live file::name test at ref."""
    path = abilities if abilities is not None else DEFAULT_ABILITIES
    rows, problems = read_abilities(path)
    if problems:
        return problems
    target_repo = repo_name_for(repo, repo_name)
    cache: dict[str, set[str]] = {}
    for row in rows:
        if row["repo"] != target_repo or row["status"] != "covered":
            continue
        file_path, _, test_name = row["test"].partition("::")
        if file_path not in cache:
            body = show_file(repo, ref, file_path)
            cache[file_path] = extract_test_names(body) if body is not None else set()
        if test_name not in cache[file_path]:
            problems.append(f"ABILITY_TEST_MISSING: {row['ability'][:80]} ({row['test']} missing at {ref})")
    return problems


def _has_merge_base(repo: Path, base: str, head: str) -> bool:
    return _git_run(repo, "merge-base", base, head).returncode == 0


def _ci_fetch(repo: Path, *fetch_args: str, deadline: float | None = None) -> None:
    budget_end = deadline if deadline is not None else time.monotonic() + CI_FETCH_BUDGET_SECONDS
    remaining = budget_end - time.monotonic()
    if remaining <= 0:
        raise RuntimeError(f"REMOVAL_GATE_FETCH_TIMEOUT: fetch exceeded {int(CI_FETCH_BUDGET_SECONDS)}s budget")
    token = os.environ.get("GEN_GITEA_READ_TOKEN") or os.environ.get("GITEA_TOKEN") or ""
    remote = os.environ.get("CI_REPO_CLONE_URL") or "origin"
    auth = ["-c", f"http.extraHeader=Authorization: token {token}"] if token and remote.startswith("http") else []
    try:
        done = _git_run(repo, *auth, "fetch", "--quiet", *fetch_args, timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"REMOVAL_GATE_FETCH_TIMEOUT: fetch exceeded {int(CI_FETCH_BUDGET_SECONDS)}s budget") from exc
    if done.returncode != 0:
        raise RuntimeError(f"REMOVAL_GATE_FETCH_FAILED: {done.stderr.strip()[:200]}")


def ensure_ci_base(repo: Path, head: str = "HEAD") -> str | None:
    """Resolve and fetch the PR target branch in CI, deepening shallow clones until merge-base exists."""
    event = os.environ.get("CI_PIPELINE_EVENT")
    if event and event != "pull_request":
        return None
    target = os.environ.get("CI_COMMIT_TARGET_BRANCH") or "main"
    base = f"origin/{target}"
    if _has_merge_base(repo, base, head):
        return base
    remote = os.environ.get("CI_REPO_CLONE_URL") or "origin"
    refspec = f"+refs/heads/{target}:refs/remotes/origin/{target}"
    deadline = time.monotonic() + CI_FETCH_BUDGET_SECONDS
    _ci_fetch(repo, "--depth=50", remote, refspec, deadline=deadline)
    if _has_merge_base(repo, base, head):
        return base
    for flag in CI_DEEPEN_STEPS:
        if _git_run(repo, "rev-parse", "--is-shallow-repository").stdout.strip() != "true":
            break
        _ci_fetch(repo, flag, remote, refspec, deadline=deadline)
        if _has_merge_base(repo, base, head):
            return base
        _ci_fetch(repo, flag, remote, deadline=deadline)
        if _has_merge_base(repo, base, head):
            return base
    if not _has_merge_base(repo, base, head):
        raise RuntimeError(f"REMOVAL_GATE_BASE_UNAVAILABLE: no merge-base between {base} and {head}")
    return base


def check(
    repo: Path,
    base: str = "origin/main",
    head: str = "HEAD",
    *,
    abilities: Path | None = None,
    repo_name: str | None = None,
    repos_root: Path | None = None,
) -> list[str]:
    problems = check_abilities(repo, base, head, abilities=abilities, repo_name=repo_name)
    if repo_name_for(repo, repo_name) == "gen-ops" and ABILITIES_RELPATH in git(repo, "diff", "--name-only", f"{base}...{head}").splitlines():
        fork = git(repo, "merge-base", base, head).strip()
        before = show_file(repo, fork, ABILITIES_RELPATH) or ""
        after = show_file(repo, head, ABILITIES_RELPATH)
        if after is None:
            problems.append(f"ABILITY_LIST_MISSING: {ABILITIES_RELPATH} deleted")
        else:
            problems.extend(check_abilities_diff(repo, before, after, repos_root=repos_root))
    files, lines, lost = removed(repo, base, head)
    if not files and lines < FREE_SOURCE_LINES and len(lost) < FREE_TESTS:
        return problems
    if lines > MAX_SOURCE_LINES:
        problems.append(f"REMOVAL_TOO_BIG: {lines} source lines go at once, at most {MAX_SOURCE_LINES}. Split it by ability.")
    rows = read_rows(repo, base, head)
    if not rows:
        return problems + [f"REMOVAL_LIST_MISSING: {len(files)} source files, {lines} source lines and {len(lost)} tests go. "
                           "Add docs/removals/<name>.tsv, see ~/AI-Skills/refactor/SKILL.md, 'Before you delete'."]
    tests = test_names(repo, head)
    covered: set[str] = set()
    for row in rows:
        globs = [g for g in re.split(r"\s*,\s*", row["old"]) if g]
        mine = {
            entry for entry in {*files, *lost}
            if any(fnmatchcase(entry, g) or ("::" in entry and "::" not in g and fnmatchcase(entry.split("::", 1)[1], g)) for g in globs)
        }
        problem = row_problem(repo, head, row, tests)
        if len(mine & lost) > MAX_TESTS_PER_ROW:
            problem = f"covers {len(mine & lost)} tests, at most {MAX_TESTS_PER_ROW}: name the abilities one by one"
        if problem:
            problems.append(f"REMOVAL_ROW: {row['ability'][:60] or '(no name)'}: {problem}")
        covered |= mine
    missing = sorted({*files, *lost} - covered)
    if missing:
        problems.append(f"REMOVAL_NOT_LISTED: {len(missing)} without a row, for example: {'; '.join(missing[:8])}")
    return problems


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="GEN-16317 removal & ability-test gate")
    parser.add_argument("repo", type=Path, help="Git repository directory")
    parser.add_argument("base", nargs="?", default="origin/main", help="Base ref (default: origin/main)")
    parser.add_argument("head", nargs="?", default="HEAD", help="Head ref (default: HEAD)")
    parser.add_argument("--ci", action="store_true", help="CI mode: fetch PR target branch and require abilities list")
    parser.add_argument("--staged", action="store_true", help="Pre-commit mode: guard staged ops/abilities.tsv changes")
    parser.add_argument("--abilities", type=Path, default=None, help="Path to shared abilities.tsv")
    parser.add_argument("--repo", dest="repo_name", default=None, help="Override logical repo name")
    parser.add_argument("--repos-root", type=Path, default=None, help="Directory holding product repos for verification")
    return parser.parse_args(argv)


def _ok_line(repo: Path, abilities: Path | None, repo_name: str | None) -> str:
    if abilities is None or not abilities.is_file():
        return "REMOVAL_GATE ok"
    checked, cov, opn, drp = ability_counts(abilities, repo_name_for(repo, repo_name))
    extra = f", dropped={drp}" if drp else ""
    return f"REMOVAL_GATE ok: abilities checked={checked}, covered={cov}, open={opn}{extra}"


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    try:
        if args.staged:
            problems = check_abilities_staged(args.repo, repos_root=args.repos_root)
            if problems:
                print("\n".join(problems))
                return 1
            return 0
        base = args.base
        abilities = args.abilities
        if args.ci:
            base = ensure_ci_base(args.repo, args.head)
            if base is None:
                print(f"REMOVAL_GATE skipped (event={os.environ.get('CI_PIPELINE_EVENT')})")
                return 0
            if abilities is None:
                abilities = DEFAULT_ABILITIES
        problems = check(
            args.repo, base, args.head,
            abilities=abilities, repo_name=args.repo_name, repos_root=args.repos_root,
        )
    except RuntimeError as exc:
        print(str(exc))
        return 1
    eff_abilities = abilities if abilities is not None else (DEFAULT_ABILITIES if DEFAULT_ABILITIES.is_file() else None)
    print("\n".join(problems) if problems else _ok_line(args.repo, eff_abilities, args.repo_name))
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
