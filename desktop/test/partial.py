import json
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from gate.tests.test_repo_scope_and_patrol_isolation import OTHER, REPO, RepoScopeTest
from xxn_lite_loop.action_recheck import hydrate_issue_prs
from xxn_lite_loop.forge import ForgeAuthError, ForgeNetworkError


def partial(error):
    env = RepoScopeTest()
    try:
        env.setUp()
        env.config["repos_config"] = {OTHER: {"allow_offline": True}}
        visible = [env.seed(REPO), env.seed(OTHER)]
        failed = env.seed(OTHER)

        def hydrate(forge, issue, *args, **kwargs):
            if issue["ref"] == failed:
                raise error("unavailable")
            return hydrate_issue_prs(forge, issue, *args, **kwargs)

        with patch("xxn_lite_loop.action_recheck.hydrate_issue_prs", hydrate):
            reply = env.cli("desktop", "repos", "--schema", "desktop.v1", "--json")
        return {"reply": reply, "visible": visible, "partial": OTHER}
    finally:
        env.doCleanups()


if __name__ == "__main__":
    print(json.dumps([partial(ForgeAuthError), partial(ForgeNetworkError)]))
