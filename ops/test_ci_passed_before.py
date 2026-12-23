"""A rerun skips only what the forge proves already passed on this commit."""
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
