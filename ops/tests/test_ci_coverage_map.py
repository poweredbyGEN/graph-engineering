"""The shared nightly test map: one real parallel pytest run is recorded, published, fetched and used to select tests."""

import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

OWNER = Path(__file__).parents[1] / "ci_coverage_map.py"
SETTINGS = {
    "package": "demo-coverage",
    "sources": {"src/demo": "demo", "app": "app"},
    "tests": ["tests", "contracts/tests"],
}
FILES = {
    "src/demo/__init__.py": "",
    "src/demo/core.py": "ORDER = 7\n\n\ndef used():\n    return 1\n\n\ndef fails():\n    return 2\n\n\ndef unused():\n    return 3\n",
    "src/demo/late.py": "from demo import core\n\nROWS = max(core.ORDER, 1)\n",
    "src/demo/reuse.py": "from .late import ROWS\n\n\ndef rows():\n    return ROWS\n",
    "app/__init__.py": "",
    "app/store.py": "def save():\n    return 'saved'\n",
    "tests/test_core.py": "from demo import core\n\n\ndef test_used():\n    assert core.used() == 1\n\n\ndef test_red():\n    assert core.fails() == 0\n",
    "tests/test_reuse.py": "from demo import reuse\n\n\ndef test_rows():\n    assert reuse.rows() == 7\n",
    "contracts/tests/test_store.py": "from app import store\n\n\ndef test_save():\n    assert store.save() == 'saved'\n",
}


def load(root: Path):
    """The owner reads its repository from the working directory, as CI runs it."""
    here = Path.cwd()
    os.chdir(root)
    try:
        spec = importlib.util.spec_from_file_location("ci_coverage_map", OWNER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        os.chdir(here)


def write(root: Path, files: dict) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=ci@example.com", "-c", "user.name=ci", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(root: Path, files: dict) -> str:
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "change")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def nightly(tmp_path_factory):
    """One recorded nightly shard, run in parallel with one red test, built through the command line."""
    root = tmp_path_factory.mktemp("repo").resolve()
    git(root, "init", "-q")
    base = commit(root, {"scripts/ci/coverage-map.json": json.dumps(SETTINGS), ".gitignore": ".c*\n*.gz\n__pycache__\n", **FILES})
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(OWNER.parent), str(root), str(root / "src")]),
        "CI_COMMIT_SHA": base, "CI_TEST_SHARD_INDEX": "1", "CI_TEST_SHARD_COUNT": "1",
    }
    env.pop("CI_COVERAGE_DIR", None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n", "2", "-p", "no:cacheprovider", "-p", "ci_coverage_map",
         "--import-mode=importlib", "tests", "contracts/tests"],
        cwd=root, env=env, capture_output=True, text=True,
    )
    assert "1 failed, 3 passed" in run.stdout, run.stdout + run.stderr
    subprocess.run([sys.executable, str(OWNER), "build", "shard.json.gz"], cwd=root, env=env, check=True)
    return root, base, (root / "shard.json.gz").read_bytes()


def registry(monkeypatch, module, uploads):
    """Serve the forge's package list and files: {pipeline: (age in seconds, shard bytes)}."""
    stamp = lambda age: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))

    def get(url):
        if "/v1/packages/GEN?" in url:
            assert "q=demo-coverage&" in url
            return json.dumps([
                {"name": name, "version": str(number), "created_at": stamp(age)}
                for number, (age, _) in uploads.items() for name in ("demo-coverage", "demo-coverage-other")
            ]).encode()
        prefix = "https://git.gen.pro/api/packages/GEN/generic/demo-coverage/"
        assert url.startswith(prefix)
        return uploads[int(url.removeprefix(prefix).split("/")[0])][1]

    monkeypatch.setattr(module, "_get", get)
    monkeypatch.delenv("CI_PIPELINE_EVENT", raising=False)  # as the nightly, whichever event runs this test


def test_a_red_parallel_nightly_still_selects_exactly_what_ran(nightly, monkeypatch, tmp_path):
    # intent: a failing test ran its code, so a red night still yields the map; both source directories and both test
    # roots are recorded; a changed function selects its own tests and nothing else.
    # sabotage: record only the first source directory, or refuse the build when a test failed.
    root, base, shard = nightly
    module = load(root)
    registry(monkeypatch, module, {5: (4 * 3600, shard)})
    monkeypatch.delenv("CI_PIPELINE_CREATED", raising=False)
    found = module.fetch(1, tmp_path / "map.json")
    assert module.load(tmp_path / "map.json") == found
    assert found["source_commit"] == base
    assert len(found["node_durations"]) == 4

    def selected(path, old, new):
        head = commit(root, {path: FILES[path].replace(old, new)})
        try:
            return module.select(found, path, base, head)
        finally:
            git(root, "reset", "-q", "--hard", base)

    assert selected("src/demo/core.py", "return 1", "return 10").tests == {"tests/test_core.py::test_used"}
    assert selected("src/demo/core.py", "return 2", "return 20").tests == {"tests/test_core.py::test_red"}
    assert selected("src/demo/core.py", "return 3", "return 30").tests == set()
    assert selected("app/store.py", "'saved'", "'kept'").tests == {"contracts/tests/test_store.py::test_save"}
    # A constant recomputed at import by a second module reaches the reader in a third.
    assert "tests/test_reuse.py::test_rows" in selected("src/demo/core.py", "ORDER = 7", "ORDER = 8").tests


def test_every_shard_of_one_run_reads_the_same_map(nightly, monkeypatch, tmp_path):
    # intent: a nightly that publishes while a PR run is starting must not split that run's shards over two maps.
    # sabotage: drop the MAP_SETTLE_SECONDS condition.
    root, _, shard = nightly
    module = load(root)
    registry(monkeypatch, module, {5: (10 * 3600, shard), 6: (60, shard)})
    monkeypatch.delenv("CI_PIPELINE_CREATED", raising=False)
    assert module.fetch(1, tmp_path / "map.json")["pipeline_number"] == 5
    monkeypatch.setenv("CI_PIPELINE_CREATED", str(int(time.time()) - 6 * 3600))
    assert module.fetch(1, tmp_path / "map.json")["pipeline_number"] == 5
    monkeypatch.setenv("CI_PIPELINE_CREATED", str(int(time.time()) - 12 * 3600))
    with pytest.raises(module.CoverageMapError, match="CI_COVERAGE_MAP_UNAVAILABLE"):
        module.fetch(1, tmp_path / "map.json")


def test_measured_files_map_back_to_the_repository(nightly):
    # intent: Hub runs from an installed wheel and DW from the checkout; both must name the same repository file.
    # sabotage: drop the site-packages root.
    root, _, _ = nightly
    module = load(root)
    assert module._rel_source(f"{root}/src/demo/core.py") == "src/demo/core.py"
    assert module._rel_source(f"{root}/.ci-venv/lib/python3.12/site-packages/demo/core.py") == "src/demo/core.py"
    assert module._rel_source("/usr/lib/python3.12/app/core.py") is None
    assert module._rel_source(f"{root}/tests/demo/core.py") is None


@pytest.mark.parametrize("broken", [
    None, "[]", "{}", json.dumps({**SETTINGS, "extra": 1}), json.dumps({**SETTINGS, "sources": {}}),
    json.dumps({**SETTINGS, "tests": ["/tests"]}), json.dumps({**SETTINGS, "sources": {"../src": "demo"}}),
])
def test_missing_or_wrong_settings_are_refused_by_name(tmp_path, broken):
    # intent: a repository that did not say what to measure gets a typed refusal, never an empty map.
    # sabotage: return default settings when the file is missing.
    if broken is not None:
        write(tmp_path, {"scripts/ci/coverage-map.json": broken})
    module = load(tmp_path)
    with pytest.raises(module.CoverageMapError, match="CI_COVERAGE_SETTINGS_(REQUIRED|INVALID)"):
        module.settings()


def test_publish_uploads_this_shard_to_the_repositorys_package(nightly, monkeypatch):
    # intent: the upload names the pipeline and the shard written inside the record.
    # sabotage: publish under a fixed shard number.
    root, _, shard = nightly
    module = load(root)
    sent = []
    monkeypatch.setattr(module.urllib.request, "urlopen", lambda request, timeout: sent.append(request) or io.BytesIO())
    monkeypatch.setenv("GITEA_PACKAGE_TOKEN", "token")
    monkeypatch.setenv("CI_PIPELINE_NUMBER", "77")
    assert module.main(["publish", str(root / "shard.json.gz")]) == 0
    [request] = sent
    assert (request.method, request.full_url) == (
        "PUT", "https://git.gen.pro/api/packages/GEN/generic/demo-coverage/77/shard-1.json.gz")
    assert json.loads(gzip.decompress(request.data))["shard_count"] == 1


def timed_map(times: dict[str, float]) -> dict:
    """A map whose tests took these seconds, one third in each phase."""
    return {"node_durations": {node: [seconds / 3] * 3 for node, seconds in times.items()}}


def test_shards_follow_the_nightly_times_and_run_every_target_once(tmp_path, capsys):
    # intent: mav, shards rebalance every night. Forty files of very different length end within a few percent of each
    # other, a file's tests count together, and nothing is dropped or repeated.
    # sabotage: split by position in the sorted list.
    module = load(tmp_path)
    files = [f"tests/test_{number:02d}.py" for number in range(40)]
    times = {f"{name}::test_{part}": (number % 13) ** 2 / 2 for number, name in enumerate(files) for part in "ab"}
    plan = module.split(files, timed_map(times), 4)
    assert sorted(name for shard in plan for name in shard) == files
    loads = [sum(times[f"{name}::test_{part}"] for name in shard for part in "ab") for shard in plan]
    assert max(loads) / min(loads) < 1.05
    assert module.split(files[::-1] + files, timed_map(times), 4) == plan
    assert "have no time yet" not in capsys.readouterr().err


def test_new_tests_count_as_an_average_file_and_are_named(tmp_path, capsys):
    # intent: files the nightly has not seen are spread out, never gathered on one shard, and the log says which.
    # sabotage: give them zero seconds.
    module = load(tmp_path)
    cov_map = timed_map({"tests/test_old.py::test_a": 30, "tests/test_small.py::test_a": 10})
    new = [f"tests/test_new{number}.py" for number in range(4)]
    plan = module.split(["tests/test_small.py", *new], cov_map, 2)
    assert [len(set(shard) & set(new)) for shard in plan] == [2, 2]
    assert "4 of 5 targets have no time yet: tests/test_new0.py" in capsys.readouterr().err


def test_a_small_selection_uses_few_shards(tmp_path):
    # intent: a small PR does not start every machine; single tests and whole files can be mixed.
    # sabotage: ignore `fit`.
    module = load(tmp_path)
    cov_map = timed_map({"tests/test_a.py::test_1": 50, "tests/test_a.py::test_2": 60, "tests/test_b.py::test_1": 70})
    targets = ["tests/test_a.py::test_1", "tests/test_b.py"]
    assert module.split(targets, cov_map, 4, fit=200) == [sorted(targets), [], [], []]
    assert module.split(targets, cov_map, 4, fit=100) == [["tests/test_b.py"], ["tests/test_a.py::test_1"], [], []]
    assert module.split(targets, cov_map, 4, fit=100, per_file=100)[2:] == [[], []]


def test_split_reads_the_fetched_map_and_refuses_to_run_without_it(nightly, monkeypatch, capsys):
    # intent: the shard command prints its own files from the real nightly's times, and without a map it stops by name
    # instead of splitting another way, which would leave tests that no shard runs.
    # sabotage: split by name when the map is missing.
    root, _, _ = nightly
    module = load(root)
    names = "tests/test_core.py\ntests/test_reuse.py\ncontracts/tests/test_store.py\n"
    monkeypatch.setattr(module, "MAP_PATH", root / "none.json")
    monkeypatch.setattr(module.sys, "stdin", io.StringIO(names))
    monkeypatch.setattr(module, "load", lambda real=module.load: real(root / "none.json"))
    with pytest.raises(module.CoverageMapError, match="CI_COVERAGE_MAP_REQUIRED"):
        module.main(["split", "1", "2"])
    recorded = json.loads(gzip.decompress((root / "shard.json.gz").read_bytes()))
    monkeypatch.setattr(module, "load", lambda: recorded)
    seen = []
    for shard in ("1", "2"):
        monkeypatch.setattr(module.sys, "stdin", io.StringIO(names))
        assert module.main(["split", shard, "2"]) == 0
        seen += capsys.readouterr().out.split()
    assert sorted(seen) == sorted(names.split())
    with pytest.raises(module.CoverageMapError, match="CI_COVERAGE_SPLIT_INVALID"):
        module.main(["split", "3", "2"])


def test_every_run_of_one_commit_uses_the_same_map(tmp_path, monkeypatch):
    # intent: a rerun skips the shards that passed before, so a map published in between must not move the split. The
    # nightly has no earlier run to agree with and takes the newest map.
    # sabotage: order by the pipeline's start time alone.
    write(tmp_path, {"scripts/ci/coverage-map.json": json.dumps(SETTINGS)})
    git(tmp_path, "init", "-q")
    head = commit(tmp_path, {"a.txt": "a"})
    module = load(tmp_path)
    made = float(git(tmp_path, "show", "-s", "--format=%ct", head))
    hour = 3600
    stamp = lambda offset: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(made + offset * hour))  # noqa: E731
    maps = [{"name": "demo-coverage", "version": str(number), "created_at": stamp(offset)}
            for number, offset in ((10, -30), (11, -6), (12, -1), (13, 18))]
    maps.append({"name": "other-coverage", "version": "99", "created_at": stamp(-6)})
    monkeypatch.setenv("CI_COMMIT_SHA", head)
    order = lambda started, listed=maps: module._map_order(listed, started, module._commit_time(started))  # noqa: E731
    for event in ("pull_request", "push", "manual"):
        monkeypatch.setenv("CI_PIPELINE_EVENT", event)
        assert order(made + hour)[0] == 11, "the first run"
        assert order(made + 40 * hour)[0] == 11, "a rerun after another nightly"
    # A commit older than every map takes the oldest one, on every run.
    assert order(made + 5 * hour, maps[2:])[0] == order(made + 40 * hour, maps[2:])[0] == 12
    monkeypatch.setenv("CI_PIPELINE_EVENT", "cron")
    assert order(made + 40 * hour)[0] == 13
    monkeypatch.setenv("CI_PIPELINE_EVENT", "pull_request")
    monkeypatch.setenv("CI_COMMIT_SHA", "0" * 40)
    with pytest.raises(module.CoverageMapError, match="CI_COVERAGE_COMMIT_TIME_REQUIRED"):
        module._commit_time(made)
