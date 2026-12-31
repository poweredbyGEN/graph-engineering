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
    "src/demo/core.py": "import os\n\nORDER = 7\nWIDTH = 9\n\n\ndef used():\n    return 1\n\n\ndef fails():\n    return 2\n\n\ndef unused():\n    return 3\n\n\ndef rewrapped(names=frozenset()):\n    return names\n",
    "src/demo/late.py": "from demo import core\n\nROWS = tuple((core.ORDER,))\n\n\nclass Row:\n    span = core.WIDTH\n",
    "src/demo/reuse.py": "from .late import ROWS, Row\n\n\ndef rows():\n    return ROWS[0]\n\n\ndef span():\n    return Row.span\n",
    "src/demo/prep.py": "def one_file():\n    return 1\n\n\ndef all_files():\n    return 2\n",
    "app/__init__.py": "",
    "app/store.py": "def save():\n    return 'saved'\n",
    "tests/test_core.py": "from demo import core\n\n\ndef test_used():\n    assert core.used() == 1\n\n\ndef test_red():\n    assert core.fails() == 0\n",
    "tests/conftest.py": "import pytest\nfrom demo import prep\n\n\n@pytest.fixture(scope='session', autouse=True)\ndef for_all():\n    prep.all_files()\n",
    "tests/test_reuse.py": "import pytest\nfrom demo import prep, reuse\n\n\n@pytest.fixture(scope='module', autouse=True)\ndef ready():\n    prep.one_file()\n\n\ndef test_rows():\n    assert reuse.rows() == 7\n\n\ndef test_span():\n    assert reuse.span() == 9\n",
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
    assert "1 failed, 4 passed" in run.stdout, run.stdout + run.stderr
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
    assert len(found["node_durations"]) == 5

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


def test_only_constants_and_value_constructors_bind_a_name(tmp_path):
    # intent: an import-time call can register, store or run anything, so a changed assignment that makes one keeps
    # every importer; so does an unchanged one that reads a changed name.
    # sabotage: trust a call by its text, by its method name, or whatever function it is given.
    module = load(tmp_path)
    for value, binds in (
        ("7", True), ("('a', LIMIT)", True), ("frozenset({LIMIT})", True), ("tuple(sorted(NAMES))", True),
        ("tuple(ROWS.items())", True), ("frozenset(name.rstrip('?') for name in NAMES)", True),
        ("logging.getLogger(__name__)", True), ("TypeVar('T')", True), ("Annotated[str, AfterValidator(check)]", True),
        ("sorted(NAMES, key=reg)", False), ("tuple(map(reg, NAMES))", False), ("max(LIMIT, 1)", False),
        ("SHARED.setdefault('limit', LIMIT)", False), ("[reg(name) for name in NAMES]", False),
        ("reg() if LIMIT else None", False), ("ROWS.pop('a')", False), ("prompt()", False),
    ):
        assert module._declaration_lines(f"H = {value}\n", {1}, set()) == ({"H"} if binds else None), value


def test_changed_lines_are_the_ones_that_mean_something_else(tmp_path):
    # intent: rewrapped code is unchanged, and nothing that changed is ever dropped, also on a shared or moved line.
    # sabotage: subtract unchanged lines last, or trust Git's lines for a moved statement.
    module = load(tmp_path)
    for before, after, old, new, expected in (
        ("A = (1)\n", "A = 1\n", {1}, {1}, (set(), set())),
        ("A = 1; B = 2\n", "A = 9; B = 2\n", {1}, {1}, ({1}, {1})),
        # Of two swapped statements one counts as moved, whichever of them Git's diff shows.
        ("A = 1\nB = 2\n", "B = 2\nA = 1\n", {1}, {2}, ({2}, {1})),
        ("A = 1\nB = 2\n", "B = 2\nA = 1\n", {2}, {1}, ({2}, {1})),
        ("def f(a):\n    return 1\n", "def f(\n    a\n):\n    return 2\n", {1, 2}, {1, 2, 3, 4}, ({2}, {4})),
        ("class C:\n    x = 1\n    y = 2\n", "class C:\n    x = (1)\n    y = 3\n", {2, 3}, {2, 3}, ({3}, {3})),
        ("class C:\n    x = 1; y = 2\n", "class C:\n    x = 1; y = 3\n", {2}, {2}, ({2}, {2})),
    ):
        assert module.changed_meaning(before, after, old, new) == expected, (before, after)


def test_selection_follows_what_a_change_can_reach(nightly, monkeypatch, tmp_path):
    # intent: a change that only binds names selects the readers of those names; one that runs code while the module
    # loads returns None, which means every importer.
    # sabotage: skip changed_meaning, ignore the else branch of TYPE_CHECKING, or accept any imported package.
    root, base, shard = nightly
    module = load(root)
    registry(monkeypatch, module, {1: (4 * 3600, shard)})
    cov_map = module.fetch(1, tmp_path / "map.json")
    core = root / "src/demo/core.py"
    source = core.read_text()

    def changed(old, new):
        assert source.count(old) == 1
        head = commit(root, {"src/demo/core.py": source.replace(old, new)})
        try:
            return module.select(cov_map, "src/demo/core.py", base, head)
        finally:
            git(root, "reset", "-q", "--hard", base)

    signature = "def rewrapped(names=frozenset()):"
    typing_only = "import os\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import custom_hooks\n"
    for old, new, tests in (
        (signature, "# why\ndef rewrapped(\n    names=frozenset(),\n):", set()),
        ("import os\n", typing_only, set()),
        ("import os\n", "import os\nfrom pydantic_core import PydanticCustomError\n", set()),
        ("import os\n", "import os\nFIELDS = set('a b'.split())\n", set()),
        # The value travels through late.py to a test that names neither file, by a constructor and by a class.
        ("ORDER = 7", "ORDER = 8", {"tests/test_reuse.py::test_rows"}),
        ("WIDTH = 9", "WIDTH = 10", {"tests/test_reuse.py::test_span"}),
        # A default that only builds a value belongs to the function; one that calls anything else runs at import.
        (signature, "def rewrapped(names=frozenset({1})):", set()),
        (signature, "def rewrapped(names=print()):", None),
        # Our own module by its full name is the same import as by its short one, as long as the name is read.
        ("import os\n", "import os\nfrom app.store import save\nKEEP = (save,)\n", set()),
        ("import os\n", "import os\nfrom app.store import save\n", None),
        ("import os\n", "import os\nfrom apps.store import save\nKEEP = (save,)\n", None),
        ("import os\n", "import os\nfrom typing import TypedDict\n\n\nclass Row(TypedDict, total=False):\n    a: int\n", set()),
        ("import os\n", "import os\nfrom typing import TypedDict\n\n\nclass Row(TypedDict, hook=os):\n    a: int\n", None),
        ("import os\n", typing_only + "else:\n    custom_hooks = print()\n", None),
        ("import os\n", "import os\nimport custom_hooks\n", None),
        ("ORDER = 7", "ORDER = max(7, 1)", None),
    ):
        selected = changed(old, new)
        assert (selected and selected.tests) == tests, new
    # HEAD can move: its files are never remembered under that name. Odd files elsewhere do not stop the search.
    assert set(module._readers("HEAD", "src/demo/core.py", {"ORDER"})) == {"src/demo/reuse.py"}
    commit(root, {"tests/test_new.py": "from demo import core\n\n\ndef test_new():\n    assert core.ORDER\n"})
    (root / "tests/latin.py").write_bytes(b"# caf\xe9\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "latin")
    assert set(module._readers("HEAD", "src/demo/core.py", {"ORDER"})) == {"src/demo/reuse.py", "tests/test_new.py"}
    git(root, "reset", "-q", "--hard", base)
    for path, ref in (("scripts/helper.py", base), ("src/demo/core.py", "0" * 40)):
        with pytest.raises(module.CoverageMapError):
            module.select(cov_map, path, ref, ref)


def test_files_run_in_one_namespace_are_read_as_one_module(tmp_path):
    # intent: parts run inside a host module read each other's names, and names another part imports, without an import;
    # a module below the parts directory is an ordinary one and reaches the host through sys.modules.
    # sabotage: drop `shared` from the settings, collect imports only from files already read, or match subdirectories.
    root = tmp_path.resolve()
    git(root, "init", "-q")
    head = commit(root, {
        "scripts/ci/coverage-map.json": json.dumps({**SETTINGS, "shared": {"src/demo/host.py": "src/demo/parts"}}),
        "src/demo/__init__.py": "",
        "src/demo/values.py": "WIDTH = 9\n",
        "src/demo/host.py": "RUNS = 'parts'\n",
        "src/demo/parts/a_first.py": "LIMIT = 3\n\n\ndef early():\n    return width\n",
        "src/demo/parts/b_later.py": "from .values import WIDTH as width\n\n\ndef later():\n    return LIMIT\n",
        "src/demo/parts/below/deep.py": "def deep():\n    return host_module().LIMIT\n\n\ndef other():\n    return LIMIT, width\n",
        "tests/test_host.py": "from demo import host\n\n\ndef test_limit():\n    assert host.LIMIT == 3\n",
        "tests/test_other.py": "LIMIT = 4\n\n\ndef test_own():\n    assert LIMIT\n",
    })
    module = load(root)
    assert module._readers(head, "src/demo/parts/a_first.py", {"LIMIT"}) == {
        "src/demo/parts/b_later.py": {"later"},
        "src/demo/parts/below/deep.py": {"deep"},
        "tests/test_host.py": set(),
    }
    assert module._readers(head, "src/demo/values.py", {"WIDTH"}) == {"src/demo/parts/a_first.py": {"early"}}


def test_readers_are_found_behind_a_second_module_and_in_a_running_decorator(tmp_path):
    # intent: a name imported by a second module is read from there too; a decorator that runs code reads its function's
    # annotations while the module loads, so such a reader means every importer.
    # sabotage: drop the `passed` names, or the header check.
    root = tmp_path.resolve()
    git(root, "init", "-q")
    head = commit(root, {
        "scripts/ci/coverage-map.json": json.dumps(SETTINGS),
        "src/demo/__init__.py": "from .values import WIDTH as wide\n",
        "src/demo/values.py": "WIDTH = 9\nLABEL = 'a'\nPLAIN = 'b'\n",
        "src/demo/facade.py": "from . import wide\n",
        "src/demo/tools.py": "from .app import tool\nfrom .values import LABEL, PLAIN\n\n\n@tool(LABEL)\ndef run():\n    return 1\n\n\ndef call(a: PLAIN):\n    return a\n",
        "src/demo/use.py": "from demo import facade\n\n\ndef used():\n    return facade.wide\n",
        "tests/test_wide.py": "from demo import wide\n\n\ndef test_wide():\n    assert wide == 9\n",
    })
    module = load(root)
    assert module._readers(head, "src/demo/values.py", {"WIDTH"}) == {
        "src/demo/use.py": {"used"}, "tests/test_wide.py": set(),
    }
    assert module._readers(head, "src/demo/values.py", {"LABEL"}) is None
    assert module._readers(head, "src/demo/values.py", {"PLAIN"}) == {"src/demo/tools.py": {"call"}}


def test_a_test_newer_than_the_map_is_selected_when_it_names_the_change(nightly, monkeypatch, tmp_path):
    # intent: the nightly never saw a test added since; it runs when it names the changed module.
    # A PR changes hundreds of files, so each one may ask git only for its own changed lines.
    # sabotage: drop the `newer` files, or ask git for the changed tests of every file again.
    root, base, shard = nightly
    module = load(root)
    registry(monkeypatch, module, {1: (4 * 3600, shard)})
    cov_map = module.fetch(1, tmp_path / "map.json")
    before = commit(root, {
        "tests/test_added.py": "from demo.core import used\n\n\ndef test_added():\n    assert used()\n",
        "tests/test_unrelated.py": "def test_unrelated():\n    assert True\n",
    })
    core = (root / "src/demo/core.py").read_text()
    head = commit(root, {"src/demo/core.py": core.replace("return 1", "return 5")})
    try:
        assert module.select(cov_map, "src/demo/core.py", before, head).tests == {
            "tests/test_core.py::test_used", "tests/test_added.py",
        }
        asked, ask = [], module._git
        monkeypatch.setattr(module, "_git", lambda *args: asked.append(args) or ask(*args))
        module.select(cov_map, "src/demo/core.py", before, head)
        assert [(args[0], args[-1]) for args in asked] == [("diff", "src/demo/core.py")]
    finally:
        git(root, "reset", "-q", "--hard", base)


def test_a_test_that_reads_source_as_text_is_found_without_a_list(tmp_path):
    # intent: no recording shows a scan or inspect.getsource; hand lists missed 30 such links in one review.
    # sabotage: drop the walkers, the file name, or the imported module.
    root = tmp_path.resolve()
    git(root, "init", "-q")
    head = commit(root, {
        "scripts/ci/coverage-map.json": json.dumps(SETTINGS),
        "src/demo/core.py": "def used():\n    return 1\n",
        "src/demo/other.py": "",
        "tests/test_scan.py": "from pathlib import Path\n\n\ndef test_scan():\n    assert [p.read_text() for p in Path('src').rglob('*.py')]\n",
        "tests/test_follow.py": "import ast\n\n\ndef test_follow(path):\n    assert [n for n in ast.walk(ast.parse(path)) if isinstance(n, ast.Import)]\n",
        "tests/test_body.py": "import inspect\n\nfrom demo.core import used\n\n\ndef test_body():\n    assert 'return' in inspect.getsource(used)\n",
        "tests/test_name.py": "def test_name():\n    assert open('src/demo/core.py').read()\n",
        "tests/test_fixture.py": "from pathlib import Path\n\n\ndef test_fixture():\n    assert Path('tests/data').rglob('*.json') and open('x')\n",
        "tests/test_calls.py": "from demo.core import used\n\n\ndef test_calls():\n    assert used()\n",
    })
    module = load(root)
    scans = {"tests/test_scan.py", "tests/test_follow.py"}
    assert module.text_readers("src/demo/core.py", head) == scans | {"tests/test_body.py", "tests/test_name.py"}
    assert module.text_readers("src/demo/other.py", head) == scans


def test_a_fixture_of_one_file_belongs_to_that_file(nightly):
    # intent: what a module's fixture runs reaches every test of that file and no other; a session's reaches all.
    # sabotage: record the module's fixture as shared, or against only the test that asked for it first.
    root, _, shard = nightly
    blocks = json.loads(gzip.decompress(shard))["files"]["src/demo/prep.py"]
    assert blocks["one_file"] == ["tests/test_reuse.py::test_rows", "tests/test_reuse.py::test_span"]
    assert blocks["all_files"] == [load(root).SHARED]


def test_code_that_also_runs_at_import_is_shared_even_with_a_direct_test(nightly, monkeypatch, tmp_path):
    # intent: one direct test of a registrar says nothing about the tests that need it to have run at import.
    # sabotage: `SHARED in entry and not measured`.
    root, base, shard = nightly
    module = load(root)
    registry(monkeypatch, module, {1: (4 * 3600, shard)})
    cov_map = module.fetch(1, tmp_path / "map.json")
    core = (root / "src/demo/core.py").read_text()
    head = commit(root, {"src/demo/core.py": core.replace("return 1", "return 5")})
    entry = cov_map["files"]["src/demo/core.py"]["used"]
    try:
        assert not module.select(cov_map, "src/demo/core.py", base, head).shared_only
        cov_map["files"]["src/demo/core.py"]["used"] = [module.SHARED, *entry]
        found = module.select(cov_map, "src/demo/core.py", base, head)
        assert found.shared_only and found.tests
    finally:
        git(root, "reset", "-q", "--hard", base)


def test_tests_that_are_gone_or_changed_since_the_map_never_stop_collection(tmp_path):
    # intent: a test that main deleted or gave new parameters after the nightly must not fail a PR as "not found".
    # sabotage: keep every whole-file entry, or keep the old parameter's node.
    git(tmp_path, "init", "-q")
    base = commit(tmp_path, {
        "scripts/ci/coverage-map.json": json.dumps(SETTINGS),
        "tests/test_changed.py": "def test_param(a):\n    pass\n\n\ndef test_kept():\n    pass\n\n\ndef test_deleted():\n    pass\n",
        "tests/test_removed.py": "def test_gone():\n    pass\n",
        "tests/test_edited.py": "A = 1\n",
    })
    git(tmp_path, "rm", "-q", "tests/test_removed.py")
    head = commit(tmp_path, {
        "tests/test_changed.py": "def test_param(a, b):\n    pass\n\n\ndef test_kept():\n    pass\n",
        "tests/test_edited.py": "A = 2\n",
    })
    kept = {"tests/test_edited.py", "tests/test_reader.py", "tests/test_changed.py::test_kept", "tests/test_same.py::test_exact[id]"}
    stale = {"tests/test_changed.py::test_deleted", "tests/test_changed.py::test_param[old]", "tests/test_removed.py::test_gone",
             "tests/test_removed.py"}
    assert load(tmp_path)._reconcile_nodes(kept | stale, base, head) == kept | {"tests/test_changed.py"}


@pytest.mark.parametrize("status, calls", [(504, 3), (404, 1)])
def test_a_server_error_is_repeated_and_a_refusal_is_not(nightly, monkeypatch, status, calls):
    # intent: one gateway 504 failed a whole PR run before any test ran. sabotage: a single attempt, or repeat a 404.
    module = load(nightly[0])
    monkeypatch.setattr(module, "_token", lambda: "t")
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    seen = []

    def urlopen(request, timeout):
        seen.append(request.full_url)
        if len(seen) == 3:
            return io.BytesIO(b"ok")
        raise module.urllib.error.HTTPError(request.full_url, status, "refused", {}, io.BytesIO(b""))

    monkeypatch.setattr(module.urllib.request, "urlopen", urlopen)
    if status == 404:
        with pytest.raises(module.urllib.error.HTTPError):
            module._get("https://example.invalid/x")
    else:
        assert module._get("https://example.invalid/x") == b"ok"
    assert len(seen) == calls


@pytest.mark.parametrize("counts, wanted, error", [
    ([None, None], 2, None),
    ([2, 2], 9, None),
    ([2, 3], 2, "CI_COVERAGE_MAP_INCOMPLETE"),
    ([2, None], 2, "CI_COVERAGE_MAP_INCOMPLETE"),
    ([0], 1, "CI_COVERAGE_MAP_INVALID"),
])
def test_a_map_is_read_whole_or_refused(nightly, monkeypatch, tmp_path, counts, wanted, error):
    # intent: the shard count stamped by the nightly wins over the caller's, and a map with a shard missing or from
    # another split is never used. sabotage: trust the caller's count, or skip the mismatch check.
    module = load(nightly[0])
    registry(monkeypatch, module, {5: (4 * 3600, b"")})
    monkeypatch.delenv("CI_PIPELINE_CREATED", raising=False)
    listing = module._get

    def get(url):
        if "/v1/packages/GEN?" in url:
            return listing(url)
        k = int(url.rsplit("shard-", 1)[1].split(".")[0])
        record = {"schema_version": 2, "shard": k, "source_commit": "a" * 40, "files": {},
                  "node_durations": {f"tests/test_{k}.py::test_x": [0.1, 0.2, 0.0]}}
        if counts[k - 1] is not None:
            record["shard_count"] = counts[k - 1]
        return gzip.compress(json.dumps(record).encode())

    monkeypatch.setattr(module, "_get", get)
    if error is None:
        assert len(module.fetch(wanted, tmp_path / "map.json")["node_durations"]) == 2
    else:
        with pytest.raises(module.CoverageMapError, match=error):
            module.fetch(wanted, tmp_path / "map.json")
        assert not (tmp_path / "map.json").exists()


@pytest.mark.parametrize("owners, fine", [([-1, 0, 4], True), ([], True), ([5], False), ([-2], False), ([True], False), (["0"], False)])
def test_a_map_that_names_a_test_it_does_not_have_is_refused(nightly, monkeypatch, tmp_path, owners, fine):
    # intent: a damaged map stops the selection instead of picking other tests. sabotage: drop the min, max or type check.
    module, path = load(nightly[0]), tmp_path / "map.json"
    registry(monkeypatch, module, {5: (4 * 3600, nightly[2])})
    found = module.fetch(1, path)
    next(iter(found["files"].values()))["probe"] = owners
    path.write_text(json.dumps(found))
    if fine:
        assert module.load(path) == found
    else:
        with pytest.raises(module.CoverageMapError, match="CI_COVERAGE_MAP_INVALID"):
            module.load(path)
