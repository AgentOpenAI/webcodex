"""仅临时文件与模拟服务；验证单备份轮换及失败回滚，不操作宿主服务。"""
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("local_deploy", Path(__file__).parents[1] / "deploy_local_runtime.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class DeploymentTests(unittest.TestCase):
    def test_effective_server_values_include_dropins_and_fence_process_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            installed = root / "bin"; installed.mkdir()
            binary = installed / "webcodex-server"; binary.touch()
            process = root / "proc" / "123"; process.mkdir(parents=True)
            (process / "exe").symlink_to(binary)
            (process / "environ").write_bytes(
                b"WEBCODEX_OAUTH2_ENABLED=true\0WEBCODEX_TOKEN=fixture-live\0PATH=/ignored\0")
            env = root / "server.env"
            env.write_text("WEBCODEX_OAUTH2_ENABLED=false\nWEBCODEX_TOKEN=fixture-file\n")
            def path(*parts):
                return root / "proc" if parts == ("/proc",) else Path(*parts)
            with patch.multiple(deploy, SERVER_ENV=env, INSTALLED=installed), \
                 patch.object(deploy, "Path", side_effect=path), \
                 patch.object(deploy, "run", return_value=SimpleNamespace(stdout="123\n")) as run:
                values = deploy.server_values()
                self.assertEqual(values["WEBCODEX_OAUTH2_ENABLED"], "true")
                self.assertEqual(values["WEBCODEX_TOKEN"], "fixture-live")
                self.assertNotIn("PATH", values)
                run.side_effect = [SimpleNamespace(stdout="123\n"), SimpleNamespace(stdout="124\n")]
                with self.assertRaisesRegex(RuntimeError, "Server 已替换"):
                    deploy.server_values()

    def test_sqlite_inventory_ignores_stale_json_only_after_committed_import(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            (data / "sessions.json").write_text(json.dumps({"sessions": [{"session_id": "legacy"}]}))
            with sqlite3.connect(data / "webcodex.db") as db:
                db.execute("CREATE TABLE workflow_sessions(session_id TEXT PRIMARY KEY)")
                db.execute("INSERT INTO workflow_sessions VALUES ('current')")
                db.execute("CREATE TABLE workflow_session_storage(singleton INTEGER, imported INTEGER)")
                db.execute("INSERT INTO workflow_session_storage VALUES (1,0)")
            self.assertEqual(deploy.session_inventory(data), {"legacy", "current"})
            with sqlite3.connect(data / "webcodex.db") as db:
                db.execute("UPDATE workflow_session_storage SET imported=1")
            self.assertEqual(deploy.session_inventory(data), {"current"})
            (data / "sessions.json").unlink()
            self.assertEqual(deploy.session_inventory(data), {"current"})

    def exercise_probe(self, replace_identity=False, stale_legacy=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); data = root / "data"; data.mkdir()
            legacy = [] if stale_legacy else [{"session_id": "original"}]
            (data / "sessions.json").write_text(json.dumps({"sessions": legacy}))
            with sqlite3.connect(data / "webcodex.db") as db:
                db.execute("CREATE TABLE workflow_sessions(session_id TEXT PRIMARY KEY)")
                db.execute("INSERT INTO workflow_sessions VALUES ('original')")
                db.execute("CREATE TABLE workflow_session_storage(singleton INTEGER, imported INTEGER)")
                db.execute("INSERT INTO workflow_session_storage VALUES (1,1)")
            def observed(_values):
                if replace_identity:
                    with sqlite3.connect(data / "webcodex.db") as db:
                        db.execute("UPDATE workflow_sessions SET session_id='replacement'")
                return {"session_store": {"restored_sessions": 1}}
            with patch.object(deploy.subprocess, "Popen") as popen, \
                 patch.object(deploy.os, "killpg"), \
                 patch.object(deploy.urllib.request, "urlopen") as health, \
                 patch.object(deploy, "status", side_effect=observed):
                popen.return_value.poll.return_value = None
                popen.return_value.returncode = 0
                health.return_value.__enter__.return_value.status = 200
                values = {"HOME": "/production", "WEBCODEX_ENV_FILE": "/production/server.env",
                          "WEBCODEX_DATA": "/production", "WEBCODEX_ADDR": "0.0.0.0:80"}
                if replace_identity:
                    with self.assertRaisesRegex(RuntimeError, "Session 身份"):
                        deploy.probe(root / "fixture-server", data, values, root)
                else:
                    deploy.probe(root / "fixture-server", data, values, root)
                    child = popen.call_args.kwargs["env"]
                    self.assertEqual(child["HOME"], str(root))
                    self.assertEqual(child["WEBCODEX_ENV_FILE"], str(root / "empty.env"))
                    self.assertEqual(child["WEBCODEX_DATA"], str(data))
                    self.assertTrue(child["WEBCODEX_ADDR"].startswith("127.0.0.1:"))

    def test_probe_pins_private_environment_after_effective_configuration(self):
        self.exercise_probe()

    def test_probe_restores_sqlite_sessions_even_when_legacy_json_count_is_stale(self):
        self.exercise_probe(stale_legacy=True)

    def test_probe_rejects_replaced_session_identity_even_with_same_count(self):
        self.exercise_probe(replace_identity=True)

    def test_marked_backup_requires_complete_payload_and_accepts_deployed_env_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory)
            (backup / deploy.MARKER).touch()
            self.assertFalse(deploy.recognized_backup(backup))
            for name in ("bin", "data", "runner", "etc-webcodex"):
                (backup / name).mkdir()
            for name in deploy.NAMES:
                (backup / "bin" / name).touch()
            (backup / "data" / "webcodex.db").touch()
            (backup / "manifest.json").write_text("{}")
            legacy_env = backup / "etc-webcodex" / "webcodex.env"
            legacy_env.write_text("fixture")
            self.assertTrue(deploy.recognized_backup(backup))
            self.assertEqual(deploy.backup_environment(backup), legacy_env)
            legacy_env.unlink()
            self.assertFalse(deploy.recognized_backup(backup))

    def test_restore_accepts_nested_env_from_existing_deployment_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); backup = root / "previous"; backup.mkdir()
            (backup / deploy.MARKER).touch()
            for folder in ("bin", "data", "runner", "etc-webcodex"):
                (backup / folder).mkdir()
            for name in deploy.NAMES:
                (backup / "bin" / name).write_bytes(b"previous")
            (backup / "data" / "webcodex.db").write_bytes(b"previous database")
            (backup / "runner" / "runner.toml").write_text("previous runner")
            (backup / "etc-webcodex" / "webcodex.env").write_text("previous environment")
            (backup / "manifest.json").write_text("{}")
            installed = root / "bin"; installed.mkdir()
            data = root / "data"; data.mkdir()
            runner = root / "runner" / "runner.toml"; runner.parent.mkdir()
            runner.write_text("current runner")
            env = root / "server.env"; env.write_text("current environment")
            with patch.multiple(deploy, INSTALLED=installed, SERVER_ENV=env), \
                 patch.object(deploy, "services"), patch.object(deploy.os, "chown"):
                deploy.restore(backup, "ubuntu", data, runner, False)
            self.assertEqual(env.read_text(), "previous environment")
            self.assertEqual(runner.read_text(), "previous runner")
            self.assertEqual((data / "webcodex.db").read_bytes(), b"previous database")

    def test_legacy_backup_requires_its_manifest_and_complete_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory)
            (backup / "manifest.json").write_text(json.dumps({"kind": "previous-local-runtime-and-configuration", "db": "SQLite backup API", "source_commit": "a" * 40}))
            self.assertFalse(deploy.recognized_backup(backup))
            for folder in ("binaries", "server-state", "etc-webcodex", "runner-config", "units"):
                (backup / folder).mkdir()
            for name in deploy.NAMES:
                (backup / "binaries" / name).touch()
            (backup / "server-state" / "webcodex.db").touch()
            (backup / "etc-webcodex" / "webcodex.env").touch()
            self.assertTrue(deploy.recognized_backup(backup))
            (backup / "Caddyfile.before").write_text("legacy")
            (backup / "runner-config" / ".device-id").write_text("device")
            preserved = backup.parent / (backup.name + "-preserved")
            try:
                deploy.preserve_legacy_files(backup, preserved)
                self.assertEqual((preserved / "Caddyfile.before").read_text(), "legacy")
                self.assertEqual((preserved / "runner-config" / ".device-id").read_text(), "device")
                self.assertFalse((preserved / "server-state" / "webcodex.db").exists())
                self.assertFalse((preserved / "binaries" / "webcodex").exists())
            finally:
                import shutil
                shutil.rmtree(preserved)

    def execute(self, fail_migration=False, fail_backup=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"; data.mkdir()
            with sqlite3.connect(data / "webcodex.db") as db:
                db.execute("CREATE TABLE preserved(value)"); db.execute("INSERT INTO preserved VALUES ('original')")
            env = root / "webcodex.env"; env.write_text(f"WEBCODEX_DATA={data}\nWEBCODEX_ADDR=127.0.0.1:18080\nWEBCODEX_TOKEN=fixture\n")
            runner = root / "runner" / "runner.toml"; runner.parent.mkdir(); runner.write_text("client_id='unchanged'\n")
            binaries = root / "bin"; binaries.mkdir()
            candidate = root / "candidate"; candidate.mkdir()
            for name in deploy.NAMES:
                (binaries / name).write_bytes(b"old"); (candidate / name).write_bytes(b"new")
            backups = root / "backups"; previous = backups / "previous"; previous.mkdir(parents=True)
            (previous / deploy.MARKER).touch(); (previous / "obsolete").write_text("older backup")
            for name in ("bin", "data", "runner"):
                (previous / name).mkdir()
            for name in deploy.NAMES:
                (previous / "bin" / name).write_bytes(b"older")
            (previous / "data" / "webcodex.db").touch()
            (previous / "webcodex.env").write_text("older configuration")
            (previous / "manifest.json").write_text("{}")
            caddy = root / "Caddyfile"; caddy.write_text("current host configuration")
            old = {name: {"version":"0.5.0", "git_commit":"old", "git_dirty":False} for name in deploy.NAMES}
            new = {name: {"version":"0.5.0", "git_commit":"a"*12, "git_dirty":False} for name in deploy.NAMES}
            calls = []
            def migration(*args):
                calls.append(args)
                if fail_migration and len(calls) == 2:
                    (data / "post-migration").write_text("partial")
                    raise RuntimeError("fixture migration failed")
            copy = deploy.private_copy
            def copying(source, destination):
                if fail_backup and source == binaries:
                    raise RuntimeError("fixture snapshot failed")
                copy(source, destination)
            argv = ["deploy", "apply", "--candidate-dir", str(candidate), "--expected-commit", "a"*40, "--runner-config", str(runner)]
            with patch.multiple(deploy, SERVER_ENV=env, DATA=data, INSTALLED=binaries, BACKUPS=backups,
                                HOST_CONFIGURATION={"Caddyfile": caddy}), \
                 patch("sys.argv", argv), patch.object(deploy.os,"geteuid",return_value=0), \
                 patch.object(deploy,"server_values",side_effect=lambda: deploy.env_file(env)), \
                 patch.object(deploy,"build_info",side_effect=lambda p: new if p==candidate else old), \
                 patch.object(deploy,"services") as services, patch.object(deploy,"systemd"), patch.object(deploy,"tunnel_active",return_value=False), \
                 patch.object(deploy,"configure"), patch.object(deploy,"migrate",side_effect=migration), \
                 patch.object(deploy,"private_copy",side_effect=copying), \
                 patch.object(deploy,"status",return_value={"jobs":{"active_count":0},"build":{"git_commit":"a"*12},"runners":{"clients":[{"client_id":"unchanged","status":"online","build":{"git_commit":"a"*12,"git_dirty":False}}]}}):
                if fail_migration or fail_backup:
                    with self.assertRaisesRegex(RuntimeError,"fixture"):
                        deploy.main()
                    self.assertEqual((binaries/"webcodex-server").read_bytes(),b"old")
                    self.assertFalse((data/"post-migration").exists())
                    if fail_backup:
                        self.assertTrue((previous/"obsolete").exists(),"An incomplete new backup must not replace the previous rollback point")
                else:
                    deploy.main()
                    self.assertEqual((binaries/"webcodex-server").read_bytes(),b"new")
                    self.assertEqual(list(backups.iterdir()),[previous])
                    self.assertFalse((previous/"obsolete").exists())
                    self.assertEqual((previous/"bin"/"webcodex-server").read_bytes(),b"old")
                    self.assertEqual((previous/"Caddyfile").read_text(), "current host configuration")
                    self.assertIn("candidate_hashes",json.loads((previous/"manifest.json").read_text()))
                self.assertTrue(services.called)
                self.assertTrue(all(call.args[2] is False for call in services.call_args_list))

    def test_services_only_touch_tunnel_when_previously_active(self):
        with patch.object(deploy, "systemd") as systemd:
            deploy.services("ubuntu", "stop", False)
            deploy.services("ubuntu", "start", False)
            self.assertFalse(any("webcodex-openai-tunnel.service" in call.args for call in systemd.call_args_list))
            systemd.reset_mock()
            deploy.services("ubuntu", "stop", True)
            deploy.services("ubuntu", "start", True)
            self.assertEqual(sum("webcodex-openai-tunnel.service" in call.args for call in systemd.call_args_list), 2)

    def test_one_previous_backup_replaces_only_the_older_backup(self):
        self.execute()

    def test_failed_migration_restores_current_program_and_data(self):
        self.execute(fail_migration=True)

    def test_failed_backup_does_not_restore_a_stale_previous_deployment(self):
        self.execute(fail_backup=True)

    def test_health_requires_the_exact_runner_and_matching_clean_build(self):
        # /api/runtime/status uses runtime_status_client_summary's nested build;
        # the separate health/alignment projection has flattened build fields.
        status={"build":{"git_commit":"a"*12},"runners":{"clients":[{"client_id":"expected","status":"online","build":{"git_commit":"a"*12,"git_dirty":False}}]}}
        self.assertTrue(deploy.healthy_candidate(status,"a"*40,"expected"))
        self.assertFalse(deploy.healthy_candidate(status,"a"*40,"another"))
        self.assertFalse(deploy.healthy_candidate(status,"b"*40,"expected"))
        status["runners"]["clients"][0]["build"]["git_dirty"]=True
        self.assertFalse(deploy.healthy_candidate(status,"a"*40,"expected"))


if __name__ == "__main__":
    unittest.main()
