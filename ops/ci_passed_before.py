"""Exit 0 when this workflow already passed on this exact commit in an earlier run, 1 when nothing proves that.

A rerun after one failed shard used to repeat the seven that had passed. The proof is the forge's own commit status:
the same workflow, the same commit, a success from an earlier pipeline. Without that proof the shard runs its tests.
Usage: ci_passed_before.py   (reads the CI_* variables Woodpecker sets and GEN_GITEA_READ_TOKEN)
Shared by every repository that has no rerun planner of its own; each pins a commit of this file.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

API = "https://git.gen.pro/api/v1/repos"


def read_page(url: str, token: str) -> list[dict]:
    request = urllib.request.Request(url, headers={"Authorization": f"token {token}", "User-Agent": "gen-ci"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def earlier_success(repo: str, sha: str, workflow: str, pipeline: int, token: str, read=read_page) -> int | None:
    """The newest earlier pipeline in which this workflow succeeded on this commit."""
    context, found = f"ci/woodpecker/pr/{workflow}", []
    for page in range(1, 21):
        rows = read(f"{API}/{repo}/commits/{sha}/statuses?limit=50&page={page}", token)
        for row in rows:
            number = re.search(r"/pipeline/(\d+)", row.get("target_url") or "")
            if row["context"] == context and row["status"] == "success" and number and int(number[1]) < pipeline:
                found.append(int(number[1]))
        if len(rows) < 50:
            break
    return max(found, default=None)


def main(env=os.environ, read=read_page) -> int:
    if env["CI_PIPELINE_EVENT"] != "pull_request":
        return 1
    try:
        number = earlier_success(env["CI_REPO"], env["CI_COMMIT_SHA"], env["CI_WORKFLOW_NAME"],
                                 int(env["CI_PIPELINE_NUMBER"]), env["GEN_GITEA_READ_TOKEN"], read)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"[ci-rerun] PRIOR_RESULT_UNREADABLE: {exc}; running the tests", file=sys.stderr)
        return 1
    if number is None:
        return 1
    print(f"[ci-rerun] {env['CI_WORKFLOW_NAME']} already passed on {env['CI_COMMIT_SHA'][:10]} in pipeline {number}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
