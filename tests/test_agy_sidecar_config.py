"""隔离验证 Sidecar 登记。只用虚拟宿主目录，从不执行 agentapi。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

from synapse import agy_sidecar_config as config
from tests.test_r15_wrong_session_wait import _IsolatedDesktopHost
from tests.test_r16_mcp_only_bridge import _snapshot_tree


class SidecarRegistrationTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.host = h = _IsolatedDesktopHost(Path(td.name))
        env = mock.patch.dict(os.environ, h.env)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SYNAPSE_AGY_SIDECAR_ID", None)
        self.sid, self.other = h.agy_target, h.agy_other
        self.directory = h.home / ".gemini/config"
        self.directory.mkdir(mode=0o700)
        self.config = self.directory / "config.json"
        self.config.write_text('{"sidecars":{"third-party":{"enabled":true}}}')
        self.hooks = self.directory / "hooks.json"
        self.hooks.write_text('{"unrelated":true}')
        self.binding = h.syn_home / "agy-sidecar.json"

    def register(self):
        state = config.register(self.sid)
        self.assertTrue(state["ok"] and state["selected"], state)
        self.assertEqual(state["sessionId"], self.sid)
        self.assertFalse(state["enabled"])
        self.name = state["sidecarId"]
        self.manifest = self.directory / "sidecars" / self.name / "sidecar.json"
        return state

    def toggle(self, enabled):
        obj = json.loads(self.config.read_text())
        obj["sidecars"][self.name] = {"enabled": enabled}
        self.config.write_text(json.dumps(obj))

    def enable_all(self):
        state = config.enable_all()
        self.assertTrue(state["ok"] and state["selected"] and state["enabled"], state)
        self.assertEqual((state["scope"], state["sessionId"]), ("all", ""))
        self.assertEqual(state, config.status())
        self.assertEqual(config.active_session(), "*")
        self.name = state["sidecarId"]
        self.manifest = self.directory / "sidecars" / self.name / "sidecar.json"
        return state

    def test_enable_all_preserves_other_settings_and_handles_host_metadata(self):
        obj = json.loads(self.config.read_text())
        obj.update({"enableSidecars": False, "hooks": ["existing"], "mcpServers": {"other": {}}})
        self.config.write_text(json.dumps(obj))
        self.config.chmod(0o640)
        original = self.hooks.read_bytes()
        state = self.enable_all()
        changed = json.loads(self.config.read_text())
        self.assertEqual(changed["sidecars"].pop(self.name), {"enabled": True})
        self.assertEqual(changed, obj)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        snapshot = _snapshot_tree(self.host.home)
        inode = self.config.stat().st_ino
        self.assertEqual(config.enable_all(), state)
        self.assertEqual(config.enable_all(expected_id=self.name), state)
        self.assertFalse(config.register(self.sid)["ok"])
        self.assertEqual(_snapshot_tree(self.host.home), snapshot)
        self.assertEqual(self.config.stat().st_ino, inode)
        metadata = {"projectId": "project", "schemaVersion": 1, "resolvedPermissions": ["read"]}
        changed["sidecars"][self.name] = dict(metadata, enabled=False)
        changed["sidecars"]["parallel"] = {"enabled": False}
        self.config.write_text(json.dumps(changed))
        self.assertEqual(config.status()["reason"], "host_disabled")
        self.assertEqual(config.active_session(), "")
        self.assertEqual(config.enable_all(expected_id=self.name), state)
        changed["sidecars"][self.name]["enabled"] = True
        self.assertEqual(json.loads(self.config.read_text()), changed)
        self.assertEqual(config.unregister(expected_id=self.name)["reason"], "unregistered")
        del changed["sidecars"][self.name]
        self.assertEqual(json.loads(self.config.read_text()), changed)
        self.assertEqual(self.hooks.read_bytes(), original)
        self.assertFalse(self.manifest.exists() or self.binding.exists())
        self.assertEqual(config.active_session(), "")

    def test_enable_all_creates_config_but_never_reuses_old_approval(self):
        self.config.unlink()
        self.enable_all()
        previous = self.name
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertFalse(config.unregister(expected_id=previous)["selected"])
        self.assertFalse(config.enable_all(expected_id=previous)["ok"])
        self.assertFalse(config.enable_all(expected_id="")["ok"])
        self.assertFalse(config.status()["selected"])
        self.enable_all()
        self.assertNotEqual(self.name, previous)
        with mock.patch.dict(os.environ, {"SYNAPSE_AGY_SIDECAR_ID": previous}):
            self.assertEqual(config.active_session(), "")
        self.toggle(False)
        snapshot = _snapshot_tree(self.host.home)
        for action in config.enable_all, config.unregister:
            self.assertEqual(action(expected_id=previous)["reason"], "registration_changed")
        self.assertEqual(snapshot, _snapshot_tree(self.host.home))
        self.assertEqual(config.active_session(), "")

    def test_old_registration_cannot_change_scope_or_be_upgraded(self):
        self.register()
        self.toggle(True)
        original = _snapshot_tree(self.host.home)
        self.assertEqual(config.enable_all()["reason"], "already_registered")
        self.assertFalse(config.enable_all(expected_id=self.name)["ok"])
        self.assertEqual(config.active_session(), self.sid)
        self.assertEqual(_snapshot_tree(self.host.home), original)
        raw = self.binding.read_bytes()
        self.binding.write_text(json.dumps(dict(json.loads(raw), scope="all", sessionId="")))
        self.assertEqual(config.active_session(), "")
        self.assertFalse(config.enable_all()["ok"])
        self.binding.write_bytes(raw)
        before = self.config.read_bytes()
        self.assertFalse(config.unregister()["selected"])
        self.assertEqual(self.config.read_bytes(), before)

    def test_foreign_or_malformed_host_config_never_modified(self):
        for raw in ('{"sidecars":null}', '{"sidecars":{},"sidecars":{}}', '{"x":{"a":1,"a":2}}',
                    '{"x":NaN}', '{'):
            self.config.write_text(raw)
            self.assertFalse(config.enable_all()["ok"])
            self.assertEqual(self.config.read_text(), raw)
        self.config.write_text("{}")
        self.config.chmod(0o400)
        self.assertFalse(config.enable_all()["ok"])
        self.assertEqual(self.config.read_text(), "{}")
        external = self.host.root / "external"
        external.write_text("{}")
        self.config.unlink()
        self.config.symlink_to(external)
        self.assertFalse(config.enable_all()["ok"])
        self.config.unlink()
        os.link(external, self.config)
        self.assertFalse(config.enable_all()["ok"])
        self.assertEqual(external.read_text(), "{}")
        self.assertFalse(self.binding.exists())
        self.assertFalse(list(self.directory.glob("sidecars/*")))

    def test_enable_all_never_claims_existing_config_entry(self):
        nonce = uuid.uuid4()
        self.name = "agent-synapse-" + nonce.hex[:16]
        for enabled in False, True:
            self.toggle(enabled)
            before = self.config.read_bytes()
            with mock.patch.object(config.uuid, "uuid4", return_value=nonce):
                self.assertEqual(config.enable_all()["reason"], "prior_host_approval")
            self.assertEqual(self.config.read_bytes(), before)
            self.assertFalse(self.binding.exists())

    def test_host_config_publish_failure_rolls_back_only_new_registration(self):
        original = self.config.read_bytes()
        with mock.patch.object(os, "replace", side_effect=OSError("failed")):
            self.assertFalse(config.enable_all()["ok"])
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(self.binding.exists() or list(self.directory.glob("sidecars/*")))
        self.enable_all()
        self.toggle(False)
        before = _snapshot_tree(self.host.home)
        with mock.patch.object(os, "replace", side_effect=OSError("failed")):
            self.assertFalse(config.enable_all(expected_id=self.name)["ok"])
        self.assertEqual(before, _snapshot_tree(self.host.home))

    def test_concurrent_host_edit_during_publication_is_preserved(self):
        external = b'{"other":true}'
        fsync = os.fsync

        def intercept(fd):
            fsync(fd)
            if self.binding.exists():
                self.config.write_bytes(external)

        with mock.patch.object(os, "fsync", side_effect=intercept):
            self.assertFalse(config.enable_all()["ok"])
        self.assertEqual(self.config.read_bytes(), external)
        self.assertFalse(self.binding.exists() or list(self.directory.glob("sidecars/*")))

    def test_new_manifest_must_still_be_owned_at_host_publication(self):
        original = self.config.read_bytes()
        fsync = os.fsync

        def intercept(fd):
            fsync(fd)
            if self.binding.exists():
                path, = self.directory.glob("sidecars/*/sidecar.json")
                path.write_bytes(b"external")

        with mock.patch.object(os, "fsync", side_effect=intercept):
            self.assertFalse(config.enable_all()["ok"])
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(self.binding.exists())
        path, = self.directory.glob("sidecars/*/sidecar.json")
        self.assertEqual(path.read_bytes(), b"external")
        self.assertEqual(config.active_session(), "")

    def test_concurrent_enables_share_one_registration(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            states = list(pool.map(lambda _: config.enable_all(), range(6)))
        self.assertTrue(states[0]["enabled"])
        self.assertEqual(states, [config.status()] * len(states))
        self.assertEqual(len(list(self.directory.glob("sidecars/*/sidecar.json"))), 1)

    def test_concurrent_replacement_of_binding_cancels_revoke(self):
        self.enable_all()
        original = self.config.read_bytes()
        read = config._read

        def intercept(path, **kwargs):
            snapshot = read(path, **kwargs)
            if path == self.binding.resolve() and not self.binding.with_suffix(".old").exists():
                self.binding.rename(self.binding.with_suffix(".old"))
                self.binding.write_bytes(snapshot.raw)
                self.binding.chmod(0o600)
            return snapshot

        with mock.patch.object(config, "_read", side_effect=intercept):
            self.assertEqual(config.unregister(expected_id=self.name)["reason"], "registration_changed")
        self.assertTrue(self.binding.exists() and self.manifest.exists())
        self.assertEqual(self.config.read_bytes(), original)

    def test_revocation_preserves_unknown_fields_and_reports_incomplete_cleanup(self):
        self.enable_all()
        obj = json.loads(self.config.read_text())
        obj["sidecars"][self.name]["external"] = "keep"
        self.config.write_text(json.dumps(obj))
        state = config.unregister(expected_id=self.name)
        self.assertEqual(state["reason"], "revoked_host_config_preserved")
        self.assertFalse(state["selected"] or self.binding.exists() or self.manifest.exists())
        del obj["sidecars"][self.name]["enabled"]
        self.assertEqual(json.loads(self.config.read_text()), obj)
        self.enable_all()
        self.config.write_text('{"sidecars":{},"sidecars":{}}')
        self.assertEqual(config.unregister()["reason"], "revoked_host_config_preserved")
        self.assertEqual(self.config.read_text(), '{"sidecars":{},"sidecars":{}}')
        self.assertFalse(self.binding.exists() or self.manifest.exists())

    def test_all_scope_foreign_manifest_is_never_enabled_or_removed(self):
        self.enable_all()
        self.toggle(False)
        self.manifest.write_bytes(b"external")
        snapshot = _snapshot_tree(self.directory)
        self.assertFalse(config.enable_all(expected_id=self.name)["ok"])
        self.assertEqual(config.unregister()["reason"], "revoked_manifest_preserved")
        self.assertEqual(snapshot, _snapshot_tree(self.directory))
        self.assertFalse(self.binding.exists())
        self.assertEqual(config.active_session(), "")

    def test_default_and_invalid_requests_write_nothing(self):
        snapshot = _snapshot_tree(self.host.home)
        state = config.status()
        self.assertEqual(state, config.unregister())
        self.assertTrue(state["ok"])
        self.assertFalse(state["selected"] or state["enabled"])
        self.assertEqual(state["sessionId"], "")
        self.assertEqual(config.active_session(), "")
        for value in (None, 2, "", "*", "auto", "../" + self.sid, self.sid + "\n", self.sid[:8],
                      "agy:" + self.sid, self.sid + "," + self.other, str(uuid.UUID(int=0))):
            self.assertFalse(config.register(value)["ok"])
        self.assertEqual(snapshot, _snapshot_tree(self.host.home))

    def test_explicit_single_session_does_not_change_host_settings(self):
        before = _snapshot_tree(self.host.home)
        state = self.register()
        after = _snapshot_tree(self.host.home)
        self.assertEqual(before, {k: after[k] for k in before})
        self.assertEqual(len([key for key in after.keys() - before.keys() if key.startswith("F:")]), 2)
        for path in self.binding, self.manifest:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config.active_session(), "")
        self.assertEqual(config.status(), state)
        self.assertEqual(config.register(self.sid), state)
        self.assertFalse(config.register(self.other)["ok"])
        self.assertEqual(_snapshot_tree(self.host.home), after)
        self.toggle(True)
        self.assertEqual(config.active_session(), self.sid)
        self.assertTrue(config.status()["enabled"])
        self.assertFalse(config.register(self.other)["ok"])
        self.assertEqual(config.active_session(), self.sid)
        self.toggle(False)
        self.assertEqual(config.active_session(), "")

    def test_entry_uses_current_package_without_path_or_project_imports(self):
        # 只执行无功能的同名替身，目录名包含空格，工作目录内有同名项目。
        trusted = self.host.root / "test install/synapse"
        for folder, label in ((trusted, "trusted"), (self.host.home / "synapse", "project")):
            folder.mkdir(parents=True)
            (folder / "__init__.py").touch()
            (folder / "agy_sidecar.py").write_text(f"print({label!r})")
        with mock.patch.object(config, "__file__", str(trusted / "agy_sidecar_config.py")):
            self.register()
        manifest = json.loads(self.manifest.read_text())
        self.assertTrue(Path(manifest["command"]).is_absolute())
        self.assertNotIn(self.sid, self.manifest.read_text())
        self.assertEqual(manifest["args"][-2:], ["-m", "synapse.agy_sidecar"])
        self.assertEqual(manifest["env"]["SYNAPSE_HOME"], str(self.host.syn_home.resolve()))
        result = subprocess.run([manifest["command"], *manifest["args"]], check=True,
                                cwd=self.host.home, timeout=5, capture_output=True, text=True,
                                env={"HOME": str(self.host.home), "PATH": "", **manifest["env"]})
        self.assertEqual(result.stdout.strip(), "trusted")

    def test_malformed_or_ambiguous_host_config_never_grants_permission(self):
        self.register()
        self.config.unlink()
        self.assertEqual(config.active_session(), "")
        for value in (1, "true", None, [], {}):
            self.toggle_invalid(value)
        for raw in ("{", "null", '{"sidecars":false}',
                    '{"sidecars":{"%s":{"enabled":false,"enabled":true}}}' % self.name):
            self.config.write_text(raw)
            self.assertFalse(config.status()["ok"])
            self.assertEqual(config.active_session(), "")
            self.assertEqual(self.config.read_text(), raw)
        self.assertTrue(config.unregister()["ok"])
        self.assertFalse(self.manifest.exists())

    def toggle_invalid(self, value):
        self.config.write_text(json.dumps({"sidecars": {self.name: {"enabled": value}}}))
        self.assertTrue(config.status()["selected"])
        self.assertFalse(config.status()["enabled"])
        self.assertEqual(config.active_session(), "")

    def test_revoke_first_and_never_reuse_host_approval(self):
        self.register()
        self.toggle(True)
        first = self.name
        original = _snapshot_tree(self.directory)
        extra = self.manifest.parent / "external"
        extra.write_bytes(b"preserve")
        self.assertFalse(config.unregister()["selected"])
        self.assertFalse(self.manifest.exists() or self.binding.exists())
        self.assertEqual(extra.read_bytes(), b"preserve")
        self.assertEqual(config.active_session(), "")
        self.assertEqual(config.status(), config.unregister())
        self.register()
        self.assertNotEqual(self.name, first)
        self.assertEqual(config.active_session(), "")
        self.toggle(True)
        with mock.patch.dict(os.environ, {"SYNAPSE_AGY_SIDECAR_ID": first}):
            self.assertEqual(config.active_session(), "")
        self.assertEqual(config.active_session(), self.sid)
        self.assertEqual(_snapshot_tree(self.directory)["F:hooks.json"], original["F:hooks.json"])

    def test_changed_manifest_preserved_and_revoked_even_if_restored(self):
        self.register()
        self.toggle(True)
        raw = self.manifest.read_bytes()
        self.manifest.write_bytes(raw + b" ")
        self.assertFalse(config.register(self.sid)["ok"])
        self.assertTrue(config.status()["selected"])
        self.assertEqual(config.active_session(), "")
        result = config.unregister()
        self.assertTrue(result["ok"])
        self.assertFalse(result["enabled"])
        self.assertEqual(self.manifest.read_bytes(), raw + b" ")
        self.manifest.write_bytes(raw)
        self.assertTrue(config.status()["selected"])
        self.assertEqual(config.active_session(), "")

    def test_replaced_file_preserved_even_with_identical_content(self):
        self.register()
        self.toggle(True)
        original = self.manifest.with_suffix(".original")
        self.manifest.rename(original)
        self.manifest.write_bytes(original.read_bytes())
        self.manifest.chmod(0o600)
        self.assertEqual(config.active_session(), "")
        self.assertTrue(config.unregister()["ok"])
        self.assertEqual(self.manifest.read_bytes(), original.read_bytes())

    def test_linked_manifest_target_untouched(self):
        self.register()
        self.toggle(True)
        saved = self.manifest.with_suffix(".saved")
        self.manifest.rename(saved)
        self.manifest.symlink_to(saved)
        snapshot = _snapshot_tree(self.directory)
        self.assertEqual(config.active_session(), "")
        self.assertTrue(config.unregister()["ok"])
        self.assertEqual(_snapshot_tree(self.directory), snapshot)

    def test_binding_damage_no_retarget_or_fallback(self):
        self.register()
        self.toggle(True)
        data = json.loads(self.binding.read_text())
        for raw in ("{", json.dumps(dict(data, sessionId=self.other)), None):
            if raw is None:
                self.binding.unlink()
            else:
                self.binding.write_text(raw)
            self.assertTrue(config.status()["selected"])
            self.assertEqual(config.active_session(), "")
            self.assertFalse(config.register(self.other)["ok"])
            self.assertTrue(self.manifest.exists())

    def test_host_directory_symlink_rejected(self):
        outside = self.host.root / "outside"
        outside.mkdir()
        (self.directory / "sidecars").symlink_to(outside)
        snapshot = _snapshot_tree(self.host.root)
        self.assertFalse(config.register(self.sid)["ok"])
        self.assertEqual(config.active_session(), "")
        self.assertEqual(_snapshot_tree(self.host.root), snapshot)

    def test_publish_race_keeps_foreign_binding_and_rolls_back_own_manifest(self):
        link = os.link

        def intercept(src, dst):
            if Path(dst).name == self.binding.name:
                Path(dst).write_bytes(b"external")
            link(src, dst)

        with mock.patch.object(os, "link", side_effect=intercept):
            self.assertFalse(config.register(self.sid)["ok"])
        self.assertEqual(self.binding.read_bytes(), b"external")
        self.assertEqual(list((self.directory / "sidecars").iterdir()), [])
        self.assertEqual(config.active_session(), "")

    def test_busy_registration_never_looks_unregistered_or_waits_for_unlock(self):
        self.register()
        fd = os.open(self.host.syn_home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            code = "import json; from synapse.agy_sidecar_config import status; print(json.dumps(status()))"
            result = json.loads(subprocess.check_output([sys.executable, "-B", "-c", code], timeout=3))
            self.assertTrue(result["selected"])
            self.assertFalse(result["ok"] or result["enabled"])
        finally:
            os.close(fd)
        self.assertEqual(config.status()["sidecarId"], self.name)

    def test_parallel_sessions_only_one_wins(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            states = list(pool.map(config.register, [self.sid, self.other] * 4))
        winner = config.status()
        self.assertEqual(sum(state["ok"] for state in states), 4)
        self.assertEqual({state["sessionId"] for state in states}, {winner["sessionId"]})
        self.assertEqual(len(list(self.directory.glob("sidecars/*/sidecar.json"))), 1)
        self.assertEqual(config.active_session(), "")

    def test_explicit_host_approval_cannot_be_inherited(self):
        nonce = uuid.uuid4()
        self.name = "agent-synapse-" + nonce.hex[:16]
        self.toggle(True)
        with mock.patch.object(config.uuid, "uuid4", return_value=nonce):
            state = config.register(self.sid)
        self.assertEqual(state["reason"], "prior_host_approval")
        self.assertFalse(state["selected"] or state["enabled"])
        self.assertFalse(self.binding.exists())
        self.assertEqual(list(self.directory.glob("sidecars/*/sidecar.json")), [])

    def test_parallel_profiles_cannot_claim_same_host(self):
        def attempt(index):
            profile = self.host.home / f"profile-{index}"
            script = ("import json,sys; from synapse import agy_sidecar_config as c; "
                      "print(json.dumps(c.register(sys.argv[1])))")
            proc = subprocess.run([sys.executable, "-BS", "-c", script, self.sid if index else self.other],
                                  env={**os.environ, "SYNAPSE_HOME": str(profile)},
                                  capture_output=True, text=True, timeout=10, check=True)
            return json.loads(proc.stdout)

        with ThreadPoolExecutor(max_workers=3) as pool:
            states = list(pool.map(attempt, range(3)))
        self.assertEqual(sum(state["ok"] for state in states), 1)
        self.assertEqual(len(list(self.directory.glob("sidecars/*/sidecar.json"))), 1)
        self.assertEqual(config.status()["reason"], "binding_missing")
        self.assertEqual(config.active_session(), "")

    def test_console_interpreter_can_differ_from_host(self):
        self.register()
        self.toggle(True)
        with mock.patch.object(config.sys, "executable", str(self.host.root / "other-python3")):
            self.assertEqual(config.active_session(), self.sid)
            self.assertTrue(config.unregister()["ok"])
        self.assertFalse(self.manifest.exists())
