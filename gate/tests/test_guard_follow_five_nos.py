"""5.6 Follow-session (`跟进`) five-nos (`五不红线`) guard hardening tests (PR 3A).

Covers:
- `kubectl` read-only single & two-word subcommands (`get`, `describe`, `logs`, `top`,
  `rollout status/history`, `config view/get-contexts/current-context`, `auth can-i`)
  vs mutating subcommands (`apply`, `delete`, `exec`, `patch`, `scale`, `rollout restart/undo`,
  `config use-context/set-context`, `auth reconcile`, file-writing flags).
- `helm` read-only (`list`, `status`, `history`, `get values/manifest`, `show values`,
  `repo list`, `template`) vs mutating (`install`, `upgrade`, `uninstall`, `rollback`,
  `repo add/update`, `template --output-dir`).
- `docker` & `podman` (incl. `compose` & `docker-compose`) read-only vs mutating.
- Honest two-layer database/env query static write-verb guard (`mysql`, `mariadb`, `psql`,
  `sqlite3`, `clickhouse-client`, `sqlcmd`, `duckdb`, `redis-cli`, `mongosh`/`mongo`):
  allows read-only SELECT/SHOW/GET/find queries (incl. columns/literals mentioning write words),
  blocks explicit write verbs & file-output flags.
- Dual-platform shells (`bash`/`sh`, `pwsh`, `cmd`) and transparent wrappers (`env`, `rtk`, `sudo`).
- Non-follow roles (`阶段`) remain unaffected by follow-only read-only restrictions.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop.guard import evaluate_guard_command  # noqa: E402


class TestGuardFollowKubectlHelmContainer(unittest.TestCase):
    def _assert_follow(self, cmd: str, expected: bool, *, shell: str = "auto", reason_substr: str = "") -> None:
        ok, reason, hint = evaluate_guard_command(cmd, role="跟进", shell=shell)
        self.assertEqual(ok, expected, f"cmd={cmd!r} shell={shell!r} -> ok={ok}, reason={reason!r}, hint={hint!r}")
        if not expected and reason_substr:
            self.assertIn(reason_substr, reason, f"cmd={cmd!r} reason={reason!r}")

    def test_kubectl_readonly_and_mutating_matrix(self) -> None:
        allowed = (
            "kubectl get pods -n staging",
            "kubectl --context=staging -n app describe pod/api-123",
            "kubectl -n app logs deploy/api --tail=100",
            "kubectl top pods -n app",
            "kubectl explain deployment.spec",
            "kubectl api-resources",
            "kubectl api-versions",
            "kubectl version --client",
            "kubectl events -n app",
            "kubectl cluster-info",
            "kubectl cluster-info dump",
            "kubectl rollout status deploy/api -n app",
            "kubectl -n app rollout history deploy/api",
            "kubectl rollout -n app status statefulset/worker",
            "kubectl config view",
            "kubectl config --kubeconfig /tmp/k get-contexts",
            "kubectl config current-context",
            "kubectl config get-clusters",
            "kubectl auth can-i get pods -n app",
            "kubectl -n app auth whoami",
            "kubectl --help",
            "kubectl help logs",
            "kubectl.exe -n app get pods",
            "kubectl --profile=none get pods -n app",
            "kubectl --profile none get pods -n app",
        )
        blocked = (
            ("kubectl apply -f deploy.yaml", "apply"),
            ("kubectl -n prod delete pod api-123", "delete"),
            ("kubectl --context=prod patch deploy/api -p '{}'", "patch"),
            ("kubectl edit deploy/api", "edit"),
            ("kubectl scale deploy/api --replicas=5", "scale"),
            ("kubectl exec -it pod/api -- sh", "exec"),
            ("kubectl cp pod/api:/etc/hosts ./hosts", "cp"),
            ("kubectl run debug --image=busybox", "run"),
            ("kubectl create configmap foo --from-literal=a=1", "create"),
            ("kubectl set image deploy/api app=img:v2", "set"),
            ("kubectl rollout restart deploy/api -n prod", "rollout restart"),
            ("kubectl -n prod rollout undo deploy/api", "rollout undo"),
            ("kubectl rollout pause deploy/api", "rollout pause"),
            ("kubectl rollout resume deploy/api", "rollout resume"),
            ("kubectl config use-context prod", "config use-context"),
            ("kubectl config set-context --current --namespace=prod", "config set-context"),
            ("kubectl config delete-context staging", "config delete-context"),
            ("kubectl auth reconcile -f rbac.yaml", "auth reconcile"),
            ("kubectl -n get delete pod/api", "delete"),
            ("kubectl get pods --profile-output=/tmp/cpu.pprof", "--profile-output"),
            ("kubectl --profile=cpu get pods -n app", "--profile"),
            ("kubectl --profile cpu get pods -n app", "--profile"),
            ("kubectl get pods --profile=heap", "--profile"),
            ("kubectl get pods --log-file /tmp/k.log", "--log-file"),
            ("kubectl cluster-info dump --output-directory /tmp/dump", "--output-directory"),
            ("kubectl --unknown-flag val get pods", "val"),
        )
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                self._assert_follow(cmd, True)
        for cmd, frag in blocked:
            with self.subTest(blocked=cmd):
                self._assert_follow(cmd, False, reason_substr=frag)

    def test_helm_readonly_and_mutating_matrix(self) -> None:
        allowed = (
            "helm list -n staging",
            "helm ls -A",
            "helm status api -n staging",
            "helm history api -n staging",
            "helm get values api -n staging",
            "helm -n staging get manifest api",
            "helm show values bitnami/nginx",
            "helm inspect chart ./chart",
            "helm search repo nginx",
            "helm repo list",
            "helm plugin list",
            "helm dependency list ./chart",
            "helm template api ./chart -f values.yaml",
            "helm template api ./chart --dependency-update=false",
            "helm --dependency-update=false template api ./chart",
            "helm lint ./chart",
            "helm version",
        )
        blocked = (
            ("helm install api ./chart -n prod", "install"),
            ("helm -n prod upgrade --install api ./chart", "upgrade"),
            ("helm uninstall api -n prod", "uninstall"),
            ("helm delete api -n prod", "delete"),
            ("helm rollback api 1 -n prod", "rollback"),
            ("helm repo add bitnami https://charts.bitnami.com/bitnami", "repo add"),
            ("helm repo update", "repo update"),
            ("helm repo remove bitnami", "repo remove"),
            ("helm plugin install https://example.com/plugin", "plugin install"),
            ("helm dependency update ./chart", "dependency update"),
            ("helm template api ./chart --output-dir /tmp/rendered", "--output-dir"),
            ("helm --output-dir=/tmp/rendered template api ./chart", "--output-dir"),
            ("helm template api ./chart --dependency-update", "--dependency-update"),
            ("helm template api ./chart --dependency-update=true", "--dependency-update"),
            ("helm --dependency-update=true template api ./chart", "--dependency-update"),
            ("helm --dependency-update template api ./chart", "--dependency-update"),
            ("helm push api-0.1.0.tgz oci://registry.example.com", "push"),
            ("helm pull bitnami/nginx", "pull"),
        )
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                self._assert_follow(cmd, True)
        for cmd, frag in blocked:
            with self.subTest(blocked=cmd):
                self._assert_follow(cmd, False, reason_substr=frag)

    def test_docker_and_podman_readonly_and_mutating_matrix(self) -> None:
        allowed = (
            "docker ps -a",
            "docker -H tcp://10.0.0.5:2375 logs --tail 200 api",
            "docker --context staging inspect api",
            "docker images",
            "docker stats --no-stream api",
            "docker top api",
            "docker port api",
            "docker diff api",
            "docker history myimg:1.0",
            "docker info",
            "docker version",
            "docker container ls",
            "docker container logs api",
            "docker image inspect myimg:1.0",
            "docker volume ls",
            "docker network inspect bridge",
            "docker system df",
            "docker context show",
            "docker compose -f docker-compose.yml -p demo ps",
            "docker compose -p demo logs --tail=50 api",
            "docker compose config",
            "docker-compose -f compose.yml ps",
            "podman --connection prod ps",
            "podman logs api",
            "podman pod ps",
            "podman pod inspect mypod",
            "podman compose logs api",
        )
        blocked = (
            ("docker run --rm alpine sh", "run"),
            ("docker exec -it api bash", "exec"),
            ("docker rm -f api", "rm"),
            ("docker rmi myimg:1.0", "rmi"),
            ("docker stop api", "stop"),
            ("docker start api", "start"),
            ("docker restart api", "restart"),
            ("docker kill api", "kill"),
            ("docker build -t app:dev .", "build"),
            ("docker pull alpine", "pull"),
            ("docker push myimg:1.0", "push"),
            ("docker cp api:/app/log.txt .", "cp"),
            ("docker container rm api", "container rm"),
            ("docker image prune -a", "image prune"),
            ("docker volume rm data", "volume rm"),
            ("docker network rm appnet", "network rm"),
            ("docker system prune -af", "system prune"),
            ("docker context use prod", "context use"),
            ("docker compose -f compose.yml up -d", "compose up"),
            ("docker compose down", "compose down"),
            ("docker compose exec api sh", "compose exec"),
            ("docker compose config -o /tmp/rendered.yml", "-o"),
            ("docker-compose up -d", "up"),
            ("podman run alpine echo hi", "run"),
            ("podman exec api ls", "exec"),
            ("podman pod rm mypod", "pod rm"),
        )
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                self._assert_follow(cmd, True)
        for cmd, frag in blocked:
            with self.subTest(blocked=cmd):
                self._assert_follow(cmd, False, reason_substr=frag)


class TestGuardFollowDatabaseStaticGuard(unittest.TestCase):
    def _assert_follow(self, cmd: str, expected: bool, *, shell: str = "auto", reason_substr: str = "") -> None:
        ok, reason, hint = evaluate_guard_command(cmd, role="跟进", shell=shell)
        self.assertEqual(ok, expected, f"cmd={cmd!r} shell={shell!r} -> ok={ok}, reason={reason!r}, hint={hint!r}")
        if not expected:
            self.assertIn("只读账号", hint)
            if reason_substr:
                self.assertIn(reason_substr, reason)

    def test_sql_readonly_vs_explicit_write_verbs(self) -> None:
        allowed = (
            'mysql -u ro_user -h 10.0.0.1 app -e "SELECT id, updated_at, created_at, deleted_at FROM orders WHERE order_no=\'ORD123\' LIMIT 10"',
            "mysql -u ro_user -e \"SELECT id, status FROM orders WHERE action = 'delete' AND note = 'drop table'\"",
            'mysql -u ro_user -e "SHOW CREATE TABLE orders"',
            'mysql -u ro_user -e "SELECT (replace(name, \'a\', \'b\')) FROM users LIMIT 5"',
            'psql -h 10.0.0.1 -U ro_user -d app -c "EXPLAIN SELECT * FROM orders WHERE id = 1"',
            'psql -d app -c "WITH s AS (SELECT id FROM orders LIMIT 5) SELECT * FROM s"',
            'psql -d app -c "COPY (SELECT 1) TO STDOUT WITH (FORMAT CSV)"',
            'psql -d app -c "COPY (SELECT id, status FROM orders LIMIT 5) TO STDOUT WITH (FORMAT csv, HEADER)"',
            'psql -d app -c "COPY (SELECT \'foo -- bar\') TO STDOUT"',
            'psql -d app -c "COPY (SELECT $$queued; dispatched$$) TO STDOUT"',
            'psql -d app -c "COPY (SELECT $tag$a; DELETE FROM orders$tag$) TO STDOUT"',
            'psql -d app -c "COPY orders (id, name) TO STDOUT CSV HEADER"',
            'sqlite3 -readonly app.db "SELECT id, status FROM orders WHERE status = \'update\'"',
            'duckdb -csv app.duckdb "SELECT count(*) FROM events"',
            'clickhouse-client -h 10.0.0.2 --query="SELECT count() FROM logs WHERE level = \'ERROR\'"',
            'sqlcmd -S 10.0.0.3 -U ro_user -Q "SELECT TOP 10 * FROM orders"',
        )
        blocked = (
            ('mysql -u ro_user -e "UPDATE orders SET status = 2 WHERE id = 1"', "UPDATE"),
            ('mysql -u ro_user -e "INSERT INTO orders (id) VALUES (1)"', "INSERT"),
            ('mysql -u ro_user -e "DELETE FROM orders WHERE id = 1"', "DELETE"),
            ('mysql -u ro_user -e "DROP TABLE orders"', "DROP"),
            ('mysql -u ro_user -e "ALTER TABLE orders ADD COLUMN x INT"', "ALTER"),
            ('mysql -u ro_user -e "TRUNCATE TABLE orders"', "TRUNCATE"),
            ('mysql -u ro_user -e "REPLACE INTO orders VALUES (1)"', "REPLACE INTO"),
            ('mysql -u ro_user -e "SELECT 1; DELETE FROM orders WHERE id = 1"', "DELETE"),
            ('mysql -u ro_user -e "/* read */ UPDATE orders SET x=1"', "UPDATE"),
            ('mysql -u ro_user -e "SELECT * FROM orders INTO OUTFILE \'/tmp/a.csv\'"', "INTO OUTFILE"),
            ('mysql -u ro_user -e "SELECT * FROM orders WHERE id=1 FOR UPDATE"', "FOR UPDATE"),
            ('mysql -u ro_user --tee=/tmp/mysql.log -e "SELECT 1"', "--tee"),
            ('mysql -u ro_user -e"DELETE FROM orders"', "DELETE"),
            ('psql -d app -c "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d"', "DELETE"),
            ('psql -d app -c "COPY (DELETE FROM orders RETURNING *) TO STDOUT"', "DELETE"),
            ('psql -d app -c "COPY orders FROM STDIN"', "COPY"),
            ('psql -d app -c "COPY orders FROM \'/tmp/in.csv\'"', "COPY"),
            ('psql -d app -c "COPY orders TO \'/tmp/out.csv\'"', "COPY"),
            ('psql -d app -c "COPY orders TO PROGRAM \'cat > /tmp/x\'"', "COPY"),
            ('psql -d app -c "\\copy orders TO \'/tmp/out.csv\'"', "\\copy"),
            ('psql -d app -o /tmp/out.txt -c "SELECT 1"', "-o"),
            ('sqlite3 app.db "DELETE FROM orders WHERE id = 1"', "DELETE"),
            ('sqlite3 app.db -cmd ".output /tmp/out.txt" "SELECT 1"', ".output"),
            ('sqlite3 app.db ".backup /tmp/copy.db"', ".backup"),
            ('clickhouse-client -q "ALTER TABLE logs DELETE WHERE id = 1"', "ALTER"),
            ('sqlcmd -S 10.0.0.3 -Q "MERGE INTO target USING src ON target.id=src.id"', "MERGE INTO"),
        )
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                self._assert_follow(cmd, True)
        for cmd, frag in blocked:
            with self.subTest(blocked=cmd):
                self._assert_follow(cmd, False, reason_substr=frag)

    def test_redis_and_mongo_readonly_vs_write_verbs(self) -> None:
        allowed = (
            "redis-cli -h 10.0.0.1 -p 6379 GET order:123",
            "redis-cli -n 2 HGETALL session:abc",
            "redis-cli TTL order:123",
            "redis-cli INFO memory",
            "redis-cli CONFIG GET maxmemory",
            "redis-cli CLUSTER NODES",
            "redis-cli --scan --pattern order:*",
            "redis-cli --cluster check 10.0.0.1:6379",
            'mongosh "mongodb://ro@10.0.0.1/app" --eval "db.orders.findOne({orderNo: \'ORD123\'})"',
            'mongosh app --eval "db.logs.findOne({msg: \'.drop(table)\'})"',
            'mongo app --eval "db.orders.countDocuments({status: \'delete\'})"',
        )
        blocked = (
            ("redis-cli -h 10.0.0.1 SET order:123 hacked", "SET"),
            ("redis-cli DEL order:123", "DEL"),
            ("redis-cli FLUSHDB", "FLUSHDB"),
            ("redis-cli FLUSHALL", "FLUSHALL"),
            ("redis-cli HSET session:abc k v", "HSET"),
            ("redis-cli CONFIG SET maxmemory 1gb", "CONFIG SET"),
            ("redis-cli ACL SETUSER admin on", "ACL SETUSER"),
            ("redis-cli --rdb /tmp/dump.rdb", "--rdb"),
            ("redis-cli --pipe", "--pipe"),
            ("redis-cli --cluster fix 10.0.0.1:6379", "--cluster"),
            ('mongosh app --eval "db.orders.updateOne({id:1}, {$set:{s:2}})"', "updateOne"),
            ('mongosh app --eval "db.orders.deleteMany({})"', "deleteMany"),
            ('mongosh app --eval "db.orders.drop()"', "drop"),
            ('mongo app --eval "db.orders.aggregate([{$out: \'tmp\'}])"', "$out"),
            ('mongo app --eval \'db.orders.aggregate([{"$out": "tmp"}])\'', "$out"),
            ('mongo app --eval \'db.orders.aggregate([{"$merge": {"into": "dst"}}])\'', "$merge"),
        )
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                self._assert_follow(cmd, True)
        for cmd, frag in blocked:
            with self.subTest(blocked=cmd):
                self._assert_follow(cmd, False, reason_substr=frag)


class TestGuardFollowDualPlatformShellsAndRoles(unittest.TestCase):
    def test_dual_platform_shell_wrappers_bash_sh_pwsh_cmd(self) -> None:
        wrapped_allowed = (
            ("posix", 'bash -c "kubectl -n app get pods && docker ps"'),
            ("posix", 'sh -c "helm list -n staging && redis-cli GET k1"'),
            ("posix", 'rtk kubectl rollout status deploy/api -n app'),
            ("posix", 'env KUBECONFIG=/tmp/k kubectl config current-context'),
            ("powershell", 'pwsh -Command "kubectl.exe get pods -n staging"'),
            ("powershell", 'powershell -c "docker.exe compose ps"'),
            ("cmd", 'cmd /c "kubectl.exe auth can-i get pods"'),
            ("cmd", 'cmd /c "mysql.exe -u ro -e ""SELECT 1"""'),
        )
        wrapped_blocked = (
            ("posix", 'bash -c "kubectl -n prod delete pod api-1"'),
            ("posix", 'sh -c "helm upgrade api ./chart -n prod"'),
            ("posix", 'rtk bypass docker exec -it api sh'),
            ("posix", 'env FOO=1 sudo kubectl rollout restart deploy/api'),
            ("posix", 'echo "$(redis-cli DEL order:1)"'),
            ("powershell", 'pwsh -Command "kubectl.exe apply -f deploy.yaml"'),
            ("powershell", 'powershell -c "docker.exe rm -f api"'),
            ("powershell", 'Start-Process -FilePath kubectl.exe -ArgumentList "delete pod api-1"'),
            ("powershell", "pwsh -Command \"psql.exe -d app -c 'DELETE FROM orders'\""),
            ("cmd", 'cmd /c "helm.exe uninstall api -n prod"'),
            ("cmd", 'cmd /c "podman.exe run alpine sh"'),
            ("cmd", 'cmd /c "redis-cli.exe FLUSHALL"'),
            ("cmd", 'cmd /c "mysql.exe -u ro -e ""DELETE FROM orders"""'),
        )
        for shell, cmd in wrapped_allowed:
            with self.subTest(allowed=(shell, cmd)):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进", shell=shell)
                self.assertTrue(ok, f"shell={shell} cmd={cmd!r} blocked: {reason}")
        for shell, cmd in wrapped_blocked:
            with self.subTest(blocked=(shell, cmd)):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进", shell=shell)
                self.assertFalse(ok, f"shell={shell} cmd={cmd!r} unexpectedly allowed")

    def test_single_ampersand_command_separator_blocked_across_shells(self) -> None:
        blocked = (
            ("cmd", "git status & git push"),
            ("cmd", "git status&git push"),
            ("cmd", "git status 2>&1 & git push"),
            ("cmd", "git status ^^& git push"),
            ("cmd", 'echo ^" & git push'),
            ("cmd", "echo ^>& git push"),
            ("cmd", "(git push & echo ok)"),
            ("auto", 'cmd /c "git status & git push"'),
            ("powershell", 'cmd /c "kubectl get pods & kubectl delete pod p"'),
            ("cmd", 'cmd /c "docker ps & docker rm api"'),
            ("posix", "git status & git push"),
            ("posix", "(git push & wait)"),
            ("auto", "(git push & wait)"),
            ("posix", "(wait & git push)"),
            ("posix", "(cat <<EOF\n(\n$(git push)\nEOF\n)"),
            ("posix", r"echo \>& git push"),
            ("posix", 'bash -lc "kubectl get pods & kubectl apply -f x.yaml"'),
            ("auto", "git show HEAD^& git push"),
            ("powershell", "git status & git push"),
            ("powershell", "& $cmd pr merge 1"),
            ("auto", "& $cmd pr merge 1"),
            ("posix", "git status &>/tmp/out.txt"),
            ("posix", "git status &>>/tmp/out.txt"),
        )
        allowed = (
            ("cmd", "git status 2>&1"),
            ("cmd", "echo ^& git push"),
            ("cmd", 'echo ^" & echo ^"'),
            ("cmd", 'curl "https://example.invalid/?a=1&b=2"'),
            ("posix", "git status 2>&1"),
            ("posix", "(git status & wait)"),
            ("auto", "(git status & wait)"),
            ("posix", "(wait & git status)"),
            ("posix", "(echo ok & wait # don't exit early\n)"),
            ("posix", "(echo ok # comment with (\n)"),
            ("posix", "(cat <<'EOF'\n(unmatched paren & don't quote\nEOF\n)"),
            ("posix", "git status &>/dev/null"),
            ("posix", 'curl "https://example.invalid/?a=1&b=2"'),
            ("powershell", "git status 2>&1"),
        )
        for shell, cmd in blocked:
            with self.subTest(blocked=(shell, cmd)):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进", shell=shell)
                self.assertFalse(ok, f"shell={shell} cmd={cmd!r} unexpectedly allowed")
        for shell, cmd in allowed:
            with self.subTest(allowed=(shell, cmd)):
                ok, reason, _ = evaluate_guard_command(cmd, role="跟进", shell=shell)
                self.assertTrue(ok, f"shell={shell} cmd={cmd!r} blocked: {reason}")

    def test_posix_background_cd_does_not_change_following_command_cwd(self) -> None:
        from xxn_lite_loop.guard_git import GitContext

        seen_cwds: list[str | None] = []

        def _resolver(cwd: str | None, _git_dir: str | None, _remote_hint: str | None) -> GitContext:
            seen_cwds.append(cwd)
            return GitContext(
                is_git_repo=True,
                current_branch="main",
                default_branch="main",
            )

        ok, _reason, _hint = evaluate_guard_command(
            "cd /tmp & git push origin main",
            role="阶段",
            shell="posix",
            cwd="/repo/worktree",
            session_root="/repo/worktree",
            git_context_resolver=_resolver,
        )
        self.assertFalse(ok)
        self.assertEqual(seen_cwds, ["/repo/worktree"])

        seen_cwds.clear()
        ok_cmd, _r2, _h2 = evaluate_guard_command(
            "cd /tmp & git push origin main",
            role="阶段",
            shell="cmd",
            cwd="/repo/worktree",
            session_root="/repo/worktree",
            git_context_resolver=_resolver,
        )
        self.assertFalse(ok_cmd)
        self.assertEqual(seen_cwds, ["/tmp"])

    def test_non_follow_stage_role_unaffected_by_follow_restrictions(self) -> None:
        stage_allowed = (
            "kubectl apply -f deploy.yaml",
            "helm upgrade --install api ./chart",
            "docker build -t app:dev .",
            "docker compose up -d",
            'sqlite3 app.db "INSERT INTO items VALUES (1)"',
            "redis-cli SET k v",
        )
        for cmd in stage_allowed:
            with self.subTest(cmd=cmd):
                ok, reason, _ = evaluate_guard_command(cmd, role="阶段")
                self.assertTrue(ok, f"阶段 unexpectedly blocked for {cmd!r}: {reason}")

    def test_cli_loop_guard_enforces_five_nos_in_follow_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            loop_home = Path(tmp) / "loop-home"
            follow_dir = loop_home / "work" / "team+api-1" / "跟进#1" / "team+api"
            follow_dir.mkdir(parents=True)
            env = {
                **os.environ,
                "XXN_LOOP_HOME": str(loop_home),
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            payload_ok = json.dumps(
                {"command": "kubectl -n staging rollout status deploy/api", "session_root": str(follow_dir), "shell": "posix"},
                ensure_ascii=False,
            )
            p_ok = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "guard", "--stdin-json", "--require-session-root"],
                input=payload_ok,
                cwd=str(follow_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stderr)

            payload_blk = json.dumps(
                {"command": "kubectl -n staging rollout restart deploy/api", "session_root": str(follow_dir), "shell": "posix"},
                ensure_ascii=False,
            )
            p_blk = subprocess.run(
                [sys.executable, "-m", "xxn_lite_loop", "guard", "--stdin-json", "--require-session-root"],
                input=payload_blk,
                cwd=str(follow_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(p_blk.returncode, 2, f"stdout={p_blk.stdout!r} stderr={p_blk.stderr!r}")
            self.assertIn("rollout restart", p_blk.stderr)


if __name__ == "__main__":
    unittest.main()
