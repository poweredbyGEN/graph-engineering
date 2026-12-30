"""A rerun skips only what the forge proves already passed on this commit."""
import urllib.error

import pytest

import ci_passed_before


def _status(context, status, pipeline):
    return {"context": f"ci/woodpecker/pr/{context}", "status": status,
            "target_url": f"https://ci-gitea.gen.pro/repos/75/pipeline/{pipeline}/11"}


def test_a_rerun_skips_only_a_workflow_that_passed_on_this_commit(capsys):
    # intent: run 1823 repeated seven shards that had passed in 1822 and one of them then failed by chance. Only an
    # earlier success of the same workflow on the same commit is proof; anything else runs the tests.
    # sabotage: ignore the status, the workflow name or the pipeline number.
    rows = [_status("shard-6", "failure", 1822), _status("shard-2", "success", 1822), _status("shard-3", "pending", 1822),
            _status("shard-4", "success", 1823), _status("shard-2", "pending", 1823)]
    env = {"CI_PIPELINE_EVENT": "pull_request", "CI_REPO": "GEN/limitless-data", "CI_COMMIT_SHA": "a" * 40,
           "CI_PIPELINE_NUMBER": "1823", "GEN_GITEA_READ_TOKEN": "read-token"}
    asked = []

    def read(url, token):
        if "/packages/" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        asked.append(url)
        return rows

    outcome = {name: ci_passed_before.main({**env, "CI_WORKFLOW_NAME": name}, read) for name in ("shard-2", "shard-3", "shard-4", "shard-6", "ci")}
    assert outcome == {"shard-2": 0, "shard-3": 1, "shard-4": 1, "shard-6": 1, "ci": 1}
    assert all(f"/GEN/limitless-data/commits/{'a' * 40}/statuses?" in url for url in asked)
    assert ci_passed_before.main({**env, "CI_WORKFLOW_NAME": "shard-2", "CI_PIPELINE_EVENT": "cron"}, read) == 1

    def unreadable(url, token):
        raise OSError("connection reset")

    assert ci_passed_before.main({**env, "CI_WORKFLOW_NAME": "shard-2"}, unreadable) == 1
    assert "PRIOR_RESULT_UNREADABLE: connection reset" in capsys.readouterr().err


def test_an_older_success_on_a_later_page_is_found():
    # intent: a commit with several runs has more than one page of statuses.
    pages = {1: [_status("shard-2", "pending", 1823)] * 50, 2: [_status("shard-2", "success", 1822)]}
    assert ci_passed_before.earlier_success("r", "s", "shard-2", 1823, "t", lambda url, token: pages[int(url.rsplit("=", 1)[1])]) == 1822


@pytest.mark.parametrize("change, repeated", [
    ({}, True),
    ({"clean_failure_list": False}, False),  # a crash or a killed run: other tests never finished
    ({"sha": "b" * 40}, False),
    ({"status": "passed"}, False),
    ({"failed_nodes": ["tests/test_a.py::test_x[a"]}, False),  # "[a b]" cut at its space
    ({"failed_nodes": ["tests/test_gone.py::test_x"]}, False),
    ({"failed_nodes": []}, False),
    ({"failed_nodes": None}, False),
    (None, False),
])
def test_a_failed_shard_repeats_only_its_failed_tests(change, repeated, tmp_path, monkeypatch):
    # intent: DW run 1887 repeated an 18 minute shard for one failed test. Only an exact, complete list for this commit
    # and shard may shorten a rerun; everything else runs the whole shard.
    # sabotage: drop any one of the checks in failed_tests.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").touch()
    nodes = ["tests/test_a.py::test_x[1-a]", "tests/test_a.py::test_y"]
    env = {"CI_PIPELINE_EVENT": "pull_request", "CI_REPO": "GEN/limitless-data", "CI_COMMIT_SHA": "a" * 40,
           "CI_PIPELINE_NUMBER": "1887", "GEN_GITEA_READ_TOKEN": "t", "CI_WORKFLOW_NAME": "ci"}

    def read(url, token):
        if "/statuses?" in url:
            return [_status("ci", "failure", 1886)]
        assert url.endswith(f"/limitless-data-pr-ci/{'a' * 40}/shard-1.json")  # DW calls its first shard "ci"
        if change is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return {"sha": "a" * 40, "target": "shard-1", "status": "failed", "clean_failure_list": True, "failed_nodes": nodes, **change}

    listed = tmp_path / ".ci-failed-tests"
    listed.write_text("tests/test_a.py::test_left_by_an_earlier_run")
    assert ci_passed_before.main(env, read) == 1
    assert (listed.read_text().split() if listed.exists() else None) == (nodes if repeated else None)
