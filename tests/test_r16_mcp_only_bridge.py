"""R16 仅 MCP 桥接与命令兼容专项自动化回归套件（隔离 HOME / SYNAPSE_HOME，零真实宿主触碰）。

覆盖全部 8 家支持宿主真实配置格式（JSON / TOML / JSONC / OpenCode local MCP）、
4 种组合（仅 MCP / 仅 Skill / 两者 / 均无）、旧 Skill 断链/不可读权限 000/损坏/循环链接/外部副本零影响、
配置态 vs 运行态区分与长驻 MCP 重载边界、旧归属账本完整保留与不接管用户自建配置、
升级重装幂等与重启持久、禁用再启用独立、外部/共享/篡改/历史旧 MCP 预览与二次确认保护、
禁止整体删除宿主配置文件，以及旧版 Skill CLI 参数明确弃用零写盘。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from synapse import cli, config as cfg_mod, integrate

REPO_ROOT = Path(__file__).resolve().parent.parent
ALL_8_HOSTS = ("agy", "codex", "claude", "zcode", "opencode", "gemini", "cursor", "windsurf")

LEGACY_SKILL_REL: dict[str, str] = {
    "agy": ".gemini/config/skills/agent-synapse/SKILL.md",
    "codex": ".codex/skills/agent-synapse/SKILL.md",
    "claude": ".claude/skills/agent-synapse/SKILL.md",
    "zcode": ".zcode/skills/agent-synapse/SKILL.md",
    "opencode": ".config/opencode/skills/agent-synapse/SKILL.md",
    "gemini": ".gemini/skills/agent-synapse/SKILL.md",
    "cursor": ".cursor/skills/agent-synapse/SKILL.md",
    "windsurf": ".codeium/windsurf/skills/agent-synapse/SKILL.md",
}


def _snapshot_tree(root: Path) -> dict[str, tuple[str, Optional[int], Optional[bytes]]]:
    """只读采集目录树（包含隐藏文件、软链与 mtime），用于证明零写盘。"""
    snap: dict[str, tuple[str, Optional[int], Optional[bytes]]] = {}
    if not root.exists():
        return snap
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        dp = Path(dirpath)
        rel_d = str(dp.relative_to(root))
        snap[f"D:{rel_d}"] = ("dir", None, None)
        for dn in list(dirnames):
            sub = dp / dn
            if sub.is_symlink():
                snap[f"LD:{sub.relative_to(root)}"] = ("symlink_dir", None, os.readlink(sub).encode("utf-8"))
        for fn in filenames:
            fp = dp / fn
            rel_f = str(fp.relative_to(root))
            if fp.is_symlink():
                snap[f"L:{rel_f}"] = ("symlink", None, os.readlink(fp).encode("utf-8"))
            else:
                st = fp.stat()
                snap[f"F:{rel_f}"] = ("file", st.st_mtime_ns, fp.read_bytes())
    return snap


class TestR16McpOnlyBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-r16-mcponly-")
        self.root = Path(self._td.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(mode=0o700, parents=True)
        self.syn_home = self.fake_home / ".agent-synapse"
        self.syn_home.mkdir(mode=0o700, parents=True)
        self._chmod_restore: list[tuple[Path, int]] = []

        self.trusted_bin = self.fake_home / ".local" / "bin" / "synapse"
        self.trusted_bin.parent.mkdir(parents=True, exist_ok=True)
        self.trusted_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.trusted_bin.chmod(0o755)

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "SYNAPSE_HOME": str(self.syn_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_ISOLATED_HOME_ONLY": "1",
                "OPENCODE_CONFIG": "",
            },
            clear=False,
        )
        self._env_patch.start()
        cfg = cfg_mod.default_config()
        cfg["r16CustomKeep"] = "must-preserve"
        cfg_mod.save_config(cfg)

    def tearDown(self) -> None:
        for path, mode in reversed(self._chmod_restore):
            try:
                if path.exists() or path.is_symlink():
                    os.chmod(path, mode)
            except OSError:
                pass
        self._env_patch.stop()
        self._td.cleanup()

    def _install_marker(self, hid: str) -> None:
        app_map = {
            "agy": "Antigravity.app",
            "codex": "Codex.app",
            "claude": "Claude.app",
            "zcode": "ZCode.app",
            "cursor": "Cursor.app",
            "windsurf": "Windsurf.app",
        }
        if hid in app_map:
            (self.fake_home / "Applications" / app_map[hid]).mkdir(parents=True, exist_ok=True)
            return
        cli_path = self.fake_home / ".local" / "bin" / hid
        cli_path.parent.mkdir(parents=True, exist_ok=True)
        cli_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cli_path.chmod(0o755)

    def _seed_host_config(self, hid: str, *, sole_entry_ready: bool = False) -> Path:
        h = self.fake_home
        if hid == "agy":
            p = h / ".gemini" / "config" / "mcp_config.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            doc = {"mcpServers": {}} if sole_entry_ready else {
                "theme": "dark",
                "mcpServers": {"keep-agy": {"command": "node", "args": ["agy.js"]}},
            }
            p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            return p
        if hid == "codex":
            p = h / ".codex" / "config.toml"
            p.parent.mkdir(parents=True, exist_ok=True)
            txt = "" if sole_entry_ready else '# Codex 注释保留\nmodel = "gpt-5.4"\n\n[mcp_servers.keep-codex]\ncommand = "npx"\nargs = ["k"]\n'
            p.write_text(txt, encoding="utf-8")
            return p
        if hid == "claude":
            (h / ".claude").mkdir(parents=True, exist_ok=True)
            p = h / ".claude.json"
            doc = {"mcpServers": {}} if sole_entry_ready else {
                "oauthAccount": "keep-oauth",
                "mcpServers": {"keep-claude": {"command": "npx", "args": ["c"]}},
            }
            p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            return p
        if hid == "zcode":
            p = h / ".zcode" / "cli" / "config.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            if sole_entry_ready:
                p.write_text('{\n  // sole entry comment\n  "mcp": {\n    "servers": {}\n  }\n}\n', encoding="utf-8")
            else:
                p.write_text(
                    '{\n  // 行注释必须保留\n  "theme": "dark",\n  /* 块注释必须保留 */\n  "mcp": {\n    "servers": {\n      "keep-zcode": {\n        "command": "npx",\n        "args": ["z"],\n      },\n    },\n  },\n}\n',
                    encoding="utf-8",
                )
            return p
        if hid == "opencode":
            p = h / ".config" / "opencode" / "opencode.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            doc = {"mcp": {}} if sole_entry_ready else {
                "$schema": "https://opencode.ai/config.json",
                "mcp": {"keep-oc": {"type": "local", "command": ["oc-tool"], "enabled": True}},
            }
            p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            return p
        if hid == "gemini":
            p = h / ".gemini" / "settings.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            doc = {"mcpServers": {}} if sole_entry_ready else {
                "security": {"auth": "keep"},
                "mcpServers": {"keep-gemini": {"command": "node", "args": ["g.js"]}},
            }
            p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            return p
        if hid == "cursor":
            p = h / ".cursor" / "mcp.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            doc = {"mcpServers": {}} if sole_entry_ready else {
                "mcpServers": {"keep-cursor": {"command": "npx", "args": ["cur"]}},
            }
            p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            return p
        if hid == "windsurf":
            p = h / ".codeium" / "windsurf" / "mcp_config.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            doc = {"mcpServers": {}} if sole_entry_ready else {
                "mcpServers": {"keep-windsurf": {"command": "npx", "args": ["ws"]}},
            }
            p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
            return p
        raise ValueError(hid)

    def _seed_all_8(self, *, sole_entry_ready: bool = False) -> dict[str, Path]:
        out: dict[str, Path] = {}
        for hid in ALL_8_HOSTS:
            self._install_marker(hid)
            out[hid] = self._seed_host_config(hid, sole_entry_ready=sole_entry_ready)
        return out

    def _skill_path(self, hid: str) -> Path:
        return self.fake_home / LEGACY_SKILL_REL[hid]

    def _run_cli_subprocess(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.update({
            "HOME": str(self.fake_home),
            "SYNAPSE_HOME": str(self.syn_home),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_ISOLATED_HOME_ONLY": "1",
            "OPENCODE_CONFIG": "",
            "PYTHONPATH": str(REPO_ROOT),
        })
        return subprocess.run(
            [sys.executable, "-B", "-m", "synapse.cli", *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(REPO_ROOT),
            timeout=20,
        )

    # ------------------------------------------------------------------
    # 1. 全量 8 家真实格式 × 4 种组合（均无 / 仅 Skill / 仅 MCP / 两者）
    # ------------------------------------------------------------------
    def test_all_8_hosts_four_combinations_mcp_only_truth(self) -> None:
        paths = self._seed_all_8()

        # 组合 1：均无（无 MCP、无 Skill）-> 全部 disconnected / ready=False / 0/8
        st_none = integrate.status(home=self.fake_home)
        self.assertEqual(st_none["bridgeMode"], "mcp_only")
        self.assertEqual(st_none["availableHostsCount"], 8)
        self.assertEqual(st_none["bridgedHostsCount"], 0)
        self.assertEqual(st_none["managedConnectedCount"], 0)
        self.assertEqual(st_none["externalConnectedCount"], 0)
        self.assertEqual(st_none["partialCount"], 0)
        self.assertEqual(st_none["conflictCount"], 0)
        self.assertEqual(st_none["readyCount"], 0)
        for h in st_none["hosts"]:
            self.assertEqual(h["bridgeState"], "disconnected")
            self.assertEqual(h["configState"], "unconfigured")
            self.assertEqual(h["runtimeState"], "not_configured")
            self.assertFalse(h["runtimeLoadedVerified"])
            self.assertFalse(h["requiresHostReload"])
            self.assertFalse(h["ready"])
            for dead_key in ("canComplete", "skillSupported", "skillConfigured", "skillOwnership", "hasManagedSkill", "skillsDir"):
                self.assertNotIn(dead_key, h)

        # 组合 2：仅 Skill（8 家全部放旧 Skill 副本，无 MCP）-> 依然全部 disconnected / ready=False / 0/8，preview/remove 不删 Skill
        skill_snapshots: dict[str, bytes] = {}
        for hid in ALL_8_HOSTS:
            sp = self._skill_path(hid)
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(f"# Legacy Skill for {hid}\n", encoding="utf-8")
            skill_snapshots[hid] = sp.read_bytes()

        st_skill_only = integrate.status(home=self.fake_home)
        self.assertEqual(st_skill_only["bridgedHostsCount"], 0)
        self.assertEqual(st_skill_only["partialCount"], 0)
        self.assertEqual(st_skill_only["readyCount"], 0)
        for h in st_skill_only["hosts"]:
            self.assertEqual(h["bridgeState"], "disconnected", h)
            self.assertEqual(h["statusDetail"], "disconnected", h)
            self.assertFalse(h["ready"], h)
            self.assertFalse(h["canCancelManaged"], h)

        for hid in ALL_8_HOSTS:
            prev = integrate.preview_remove(hid, home=self.fake_home)
            self.assertFalse(prev["canProceed"], (hid, prev))
            self.assertEqual(prev["mcpAction"], "absent")
            self.assertEqual(prev["willRemovePaths"], [])
            self.assertEqual(prev["refusedReasons"], ["nothing_to_remove"])
        rm_skill_only = integrate.remove(host="all", home=self.fake_home)
        self.assertTrue(rm_skill_only["ok"])
        for hid in ALL_8_HOSTS:
            self.assertEqual(self._skill_path(hid).read_bytes(), skill_snapshots[hid])

        # 组合 3：两者（先 apply 写入 MCP，同时旧 Skill 仍在）-> 8/8 connected / ready=True，且旧 Skill 逐字节未改
        ap_both = integrate.apply(host="all", home=self.fake_home)
        self.assertTrue(ap_both["ok"], ap_both)
        self.assertEqual(ap_both["bridgeMode"], "mcp_only")
        self.assertTrue(ap_both["mcpOnly"])
        st_both = ap_both["status"]
        self.assertEqual(st_both["bridgedHostsCount"], 8)
        self.assertEqual(st_both["managedConnectedCount"], 8)
        self.assertEqual(st_both["readyCount"], 8)
        self.assertEqual(st_both["partialCount"], 0)
        for hid in ALL_8_HOSTS:
            self.assertEqual(self._skill_path(hid).read_bytes(), skill_snapshots[hid])
            raw = paths[hid].read_text(encoding="utf-8")
            self.assertIn("agent-synapse", raw)
            if hid == "codex":
                self.assertIn("# Codex 注释保留", raw)
                self.assertIn("[mcp_servers.keep-codex]", raw)
            elif hid == "zcode":
                self.assertIn("// 行注释必须保留", raw)
                self.assertIn("/* 块注释必须保留 */", raw)
                self.assertIn('"keep-zcode"', raw)
            elif hid == "opencode":
                doc = json.loads(raw)
                self.assertEqual(doc["mcp"]["agent-synapse"]["type"], "local")
                self.assertEqual(doc["mcp"]["agent-synapse"]["command"][1], "mcp")
                self.assertIn("keep-oc", doc["mcp"])
            elif hid == "claude":
                doc = json.loads(raw)
                self.assertEqual(doc["oauthAccount"], "keep-oauth")

        # 组合 4：仅 MCP（删除所有磁盘旧 Skill，保留有效 MCP）-> 依然 8/8 connected / ready=True / partialCount=0
        for hid in ALL_8_HOSTS:
            shutil.rmtree(self._skill_path(hid).parent)
        self.assertEqual(list(self.fake_home.rglob("SKILL.md")), [])

        st_mcp_only = integrate.status(home=self.fake_home)
        self.assertEqual(st_mcp_only["bridgedHostsCount"], 8)
        self.assertEqual(st_mcp_only["managedConnectedCount"], 8)
        self.assertEqual(st_mcp_only["readyCount"], 8)
        self.assertEqual(st_mcp_only["partialCount"], 0)
        self.assertEqual(st_mcp_only["conflictCount"], 0)
        for h in st_mcp_only["hosts"]:
            self.assertEqual(h["bridgeState"], "connected")
            self.assertEqual(h["configState"], "configured_managed")
            self.assertEqual(h["runtimeState"], "requires_host_reload")
            self.assertFalse(h["runtimeLoadedVerified"])
            self.assertTrue(h["requiresHostReload"])
            self.assertTrue(h["ready"])
            self.assertTrue(h["canCancelManaged"])

        # 取消全部 8 家 -> 0/8 disconnected，邻居配置与注释保留，未创建任何 Skill
        rm_all = integrate.remove(host="all", home=self.fake_home)
        self.assertTrue(rm_all["ok"])
        self.assertEqual(rm_all["status"]["bridgedHostsCount"], 0)
        self.assertEqual(list(self.fake_home.rglob("SKILL.md")), [])
        self.assertIn("// 行注释必须保留", paths["zcode"].read_text(encoding="utf-8"))
        self.assertIn("# Codex 注释保留", paths["codex"].read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # 2. 旧 Skill 断链 / 不可读 000 / 循环软链 / 文件冒充目录 / 损坏二进制 零影响
    # ------------------------------------------------------------------
    def test_hostile_corrupted_unreadable_broken_symlink_skills_zero_impact(self) -> None:
        self._seed_all_8()
        h = self.fake_home

        # agy: 权限 000 不可读目录与不可读 SKILL.md
        agy_sk_dir = h / ".gemini" / "config" / "skills" / "agent-synapse"
        agy_sk_dir.mkdir(parents=True, exist_ok=True)
        agy_sk_md = agy_sk_dir / "SKILL.md"
        agy_sk_md.write_text("# secret unreadable\n", encoding="utf-8")
        os.chmod(agy_sk_md, 0o000)
        os.chmod(agy_sk_dir, 0o000)
        self._chmod_restore.append((agy_sk_dir, 0o700))
        self._chmod_restore.append((agy_sk_md, 0o600))

        # codex: 断链 / 悬空软链 agent-synapse -> /nonexistent
        codex_skills = h / ".codex" / "skills"
        codex_skills.mkdir(parents=True, exist_ok=True)
        codex_dangling = codex_skills / "agent-synapse"
        os.symlink("/nonexistent/r16/broken-skill-target", codex_dangling)

        # claude: 整个 skills 目录本身就是悬空软链
        claude_skills = h / ".claude" / "skills"
        os.symlink("/nonexistent/r16/broken-claude-skills", claude_skills)

        # zcode: 自循环软链
        zcode_skills = h / ".zcode" / "skills"
        zcode_skills.mkdir(parents=True, exist_ok=True)
        zcode_loop = zcode_skills / "agent-synapse"
        os.symlink(str(zcode_loop), zcode_loop)

        # opencode: 普通二进制坏文件冒充 skills 目录
        oc_skills = h / ".config" / "opencode" / "skills"
        oc_skills.write_bytes(b"\x00\xff\xfeCORRUPTED_FILE_NOT_DIR")

        # gemini: 目录冒充 SKILL.md
        gem_bad_md = h / ".gemini" / "skills" / "agent-synapse" / "SKILL.md"
        gem_bad_md.mkdir(parents=True, exist_ok=True)

        # cursor: 含 NUL 与非法 UTF-8 的损坏 SKILL.md
        cur_bad_md = h / ".cursor" / "skills" / "agent-synapse" / "SKILL.md"
        cur_bad_md.parent.mkdir(parents=True, exist_ok=True)
        cur_bad_md.write_bytes(b"\x00\x80\x81\xffBROKEN_SKILL")

        # windsurf: 旧版外部 agent-orchestrator + 用户自建额外文件
        ws_ext = h / ".codeium" / "windsurf" / "skills" / "agent-orchestrator" / "SKILL.md"
        ws_ext.parent.mkdir(parents=True, exist_ok=True)
        ws_ext.write_text("# Agent Synapse legacy bridge\n", encoding="utf-8")

        # status / apply / preview-remove / remove 全部必须成功且 conflictCount=0
        st0 = integrate.status(home=self.fake_home)
        self.assertEqual(st0["conflictCount"], 0, st0)
        self.assertEqual(st0["partialCount"], 0)
        self.assertEqual(st0["bridgedHostsCount"], 0)

        ap = integrate.apply(host="all", home=self.fake_home)
        self.assertTrue(ap["ok"], ap)
        self.assertEqual(ap["status"]["bridgedHostsCount"], 8)
        self.assertEqual(ap["status"]["conflictCount"], 0)

        for hid in ALL_8_HOSTS:
            prev = integrate.preview_remove(hid, home=self.fake_home)
            self.assertTrue(prev["ok"], (hid, prev))
            self.assertTrue(prev["canProceed"], (hid, prev))
            self.assertEqual(prev["mcpAction"], "will_remove_managed")

        rm = integrate.remove(host="all", home=self.fake_home)
        self.assertTrue(rm["ok"], rm)
        self.assertEqual(rm["status"]["bridgedHostsCount"], 0)
        self.assertEqual(rm["status"]["conflictCount"], 0)

        # 所有恶劣 Skill 节点原封不动保留
        self.assertTrue(codex_dangling.is_symlink())
        self.assertEqual(os.readlink(codex_dangling), "/nonexistent/r16/broken-skill-target")
        self.assertTrue(claude_skills.is_symlink())
        self.assertTrue(zcode_loop.is_symlink())
        self.assertEqual(oc_skills.read_bytes(), b"\x00\xff\xfeCORRUPTED_FILE_NOT_DIR")
        self.assertTrue(gem_bad_md.is_dir())
        self.assertEqual(cur_bad_md.read_bytes(), b"\x00\x80\x81\xffBROKEN_SKILL")
        self.assertEqual(ws_ext.read_text(encoding="utf-8"), "# Agent Synapse legacy bridge\n")

    # ------------------------------------------------------------------
    # 3. 旧归属账本保留（不抹去历史记录）且不接管用户自建配置
    # ------------------------------------------------------------------
    def test_old_ledger_history_preserved_and_custom_config_never_adopted(self) -> None:
        paths = self._seed_all_8()
        # 卸载 cursor 保留其在旧账本的历史记录
        shutil.rmtree(self.fake_home / "Applications" / "Cursor.app")

        # 写入 R14 形态的历史账本（含 skillSha256、skillFile、自定义历史字段、及已卸载 cursor 的历史项）
        ledger_path = self.syn_home / "integrations.json"
        r14_ledger = {
            "version": 1,
            "managed": {
                "codex": {
                    "mcpFile": str(paths["codex"].resolve()),
                    "mcpType": "codex_toml",
                    "skillFile": str(self._skill_path("codex")),
                    "skillDir": str(self._skill_path("codex").parent),
                    "skillSha256": "1" * 64,
                    "skillHost": "codex",
                    "skillUpdatedAt": 1700000001,
                    "historicalNote": "preserve-me",
                },
                "cursor": {
                    "mcpFile": str(paths["cursor"].resolve()),
                    "entrySha256": "2" * 64,
                    "skillSha256": "3" * 64,
                },
            },
        }
        ledger_path.write_text(json.dumps(r14_ledger, indent=2) + "\n", encoding="utf-8")

        # 在 agy 放入用户自建 MCP 条目（无账本）
        custom_agy = {
            "mcpServers": {
                "agent-synapse": {"command": "/opt/user/custom-synapse", "args": ["--mine"]},
                "keep-agy": {"command": "node", "args": ["agy.js"]},
            }
        }
        paths["agy"].write_text(json.dumps(custom_agy, indent=2) + "\n", encoding="utf-8")
        agy_before = paths["agy"].read_bytes()

        # apply -> upgrade -> remove -> restore 全流程中历史账本记录不得被抹去，且 agy 自定义项不被接管
        ap1 = integrate.apply(host="codex", home=self.fake_home, command=str(self.trusted_bin))
        self.assertTrue(ap1["ok"])
        ap_agy = integrate.apply(host="agy", home=self.fake_home, command=str(self.trusted_bin))
        self.assertEqual(ap_agy["results"][0]["mcp"], "refused_custom_entry")
        self.assertEqual(paths["agy"].read_bytes(), agy_before)

        rm_cx = integrate.remove(host="codex", home=self.fake_home)
        self.assertTrue(rm_cx["ok"])
        rest_cx = integrate.restore_backup("codex", home=self.fake_home)
        self.assertTrue(rest_cx["ok"])

        ledger_after = json.loads(ledger_path.read_text(encoding="utf-8"))
        self.assertNotIn("agy", ledger_after["managed"])
        self.assertEqual(ledger_after["managed"]["cursor"], r14_ledger["managed"]["cursor"])
        cx_rec = ledger_after["managed"]["codex"]
        self.assertEqual(cx_rec["skillSha256"], "1" * 64)
        self.assertEqual(cx_rec["skillFile"], str(self._skill_path("codex")))
        self.assertEqual(cx_rec["skillHost"], "codex")
        self.assertEqual(cx_rec["skillUpdatedAt"], 1700000001)
        self.assertEqual(cx_rec["historicalNote"], "preserve-me")
        self.assertEqual(len(cx_rec["entrySha256"]), 64)

    # ------------------------------------------------------------------
    # 4. 升级重装幂等、重启持久与真实长驻 MCP 进程重载边界
    # ------------------------------------------------------------------
    def test_upgrade_reinstall_idempotency_restart_and_live_mcp_reload_boundary(self) -> None:
        paths = self._seed_all_8()
        cmd_v1 = str(self.trusted_bin)
        cmd_v2 = str(self.fake_home / ".local" / "bin" / "synapse-v2")

        ap1 = integrate.apply(host="all", home=self.fake_home, command=cmd_v1)
        self.assertTrue(ap1["ok"])
        self.assertTrue(all(r["mcp"] == "updated" and r["reloadRequired"] for r in ap1["results"]))

        # 幂等重跑 v1
        ap1_again = integrate.apply(host="all", home=self.fake_home, command=cmd_v1)
        self.assertTrue(ap1_again["ok"])
        self.assertTrue(all(r["mcp"] == "unchanged" and not r["reloadRequired"] for r in ap1_again["results"]))

        # 升级重装到 v2
        ap2 = integrate.apply(host="all", home=self.fake_home, command=cmd_v2)
        self.assertTrue(ap2["ok"])
        self.assertTrue(all(r["mcp"] == "updated" and r["reloadRequired"] and "backupFile" in r for r in ap2["results"]))
        for hid in ALL_8_HOSTS:
            self.assertIn(cmd_v2, paths[hid].read_text(encoding="utf-8"))
        self.assertEqual(list(self.fake_home.rglob("SKILL.md")), [])

        # 模拟重启：全新 CLI 子进程读取状态，仍准确为 8/8 connected 且明确不宣称运行时已加载
        sub_st = self._run_cli_subprocess(["integrate", "status"])
        self.assertEqual(sub_st.returncode, 0, sub_st.stderr)
        parsed = json.loads(sub_st.stdout)
        self.assertEqual(parsed["bridgeMode"], "mcp_only")
        self.assertEqual(parsed["bridgedHostsCount"], 8)
        self.assertEqual(parsed["partialCount"], 0)
        self.assertEqual(parsed["runtimeVerificationNote"], "config_only_requires_host_reload_or_new_process")
        self.assertTrue(all(h["runtimeLoadedVerified"] is False and h["runtimeState"] == "requires_host_reload" for h in parsed["hosts"]))

        # 真实生产 MCP 子进程重载边界：移除磁盘配置后已启动的 MCP 子进程仍存活，证明配置态 != 运行态
        mcp_env = dict(os.environ)
        mcp_env.update({
            "HOME": str(self.fake_home),
            "SYNAPSE_HOME": str(self.syn_home),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "PYTHONPATH": str(REPO_ROOT),
        })
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=mcp_env,
            cwd=str(REPO_ROOT),
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            init_req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "r16-test", "version": "1"}}}) + "\n"
            proc.stdin.write(init_req.encode("utf-8"))
            proc.stdin.flush()
            init_resp = json.loads(proc.stdout.readline().decode("utf-8"))
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agent-synapse")

            # 在磁盘移除 codex MCP 配置
            rm_cx = integrate.remove(host="codex", home=self.fake_home)
            self.assertTrue(rm_cx["ok"])
            self.assertTrue(rm_cx["results"][0]["reloadRequired"])
            self.assertIn("reloadNotice", rm_cx["results"][0])

            # 已运行的旧 MCP 子进程依然存活并响应 ping，证实必须宿主重载或新进程才生效
            self.assertIsNone(proc.poll())
            ping_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}}) + "\n"
            proc.stdin.write(ping_req.encode("utf-8"))
            proc.stdin.flush()
            ping_resp = json.loads(proc.stdout.readline().decode("utf-8"))
            self.assertEqual(ping_resp["id"], 2)
        finally:
            if proc.stdin:
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    # ------------------------------------------------------------------
    # 5. 路由禁用独立、禁用再启用与损坏/悬空 MCP 区分
    # ------------------------------------------------------------------
    def test_disabled_independence_reenable_and_corrupted_mcp_distinction(self) -> None:
        paths = self._seed_all_8()
        integrate.apply(host="all", home=self.fake_home)

        # 仅禁用 opencode 路由：MCP 仍在，bridgeState 保持 connected，但 disabled=True 且 ready=False
        cli.main(["config", "disable", "--agent", "opencode"])
        st_oc = integrate.status(host="opencode", home=self.fake_home)["hosts"][0]
        self.assertTrue(st_oc["disabled"])
        self.assertTrue(st_oc["mcpConfigured"])
        self.assertEqual(st_oc["bridgeState"], "connected")
        self.assertEqual(st_oc["configState"], "configured_managed")
        self.assertEqual(st_oc["statusDetail"], "disabled_route")
        self.assertFalse(st_oc["ready"])
        self.assertTrue(st_oc["canCancelManaged"])

        # 禁用并移除 MCP -> 再仅启用路由（不自动装 MCP）-> 显式 --apply-mcp 才恢复
        cli.main(["config", "disable", "--agent", "opencode", "--remove-mcp"])
        self.assertNotIn("agent-synapse", paths["opencode"].read_text(encoding="utf-8"))
        st_oc2 = integrate.status(host="opencode", home=self.fake_home)["hosts"][0]
        self.assertEqual(st_oc2["bridgeState"], "disconnected")
        self.assertTrue(st_oc2["disabled"])

        cli.main(["config", "enable", "--agent", "opencode"])
        self.assertNotIn("agent-synapse", paths["opencode"].read_text(encoding="utf-8"))
        cli.main(["config", "enable", "--agent", "opencode", "--apply-mcp"])
        self.assertIn("agent-synapse", paths["opencode"].read_text(encoding="utf-8"))
        st_oc3 = integrate.status(host="opencode", home=self.fake_home)["hosts"][0]
        self.assertEqual(st_oc3["bridgeState"], "connected")
        self.assertTrue(st_oc3["ready"])
        self.assertFalse(st_oc3["disabled"])

        # 悬空软链作为 mcpFile -> 判为 corrupted/conflict，拒绝写入和删除
        paths["cursor"].unlink()
        os.symlink("/nonexistent/r16/dangling-cursor-mcp.json", paths["cursor"])
        st_cur = integrate.status(host="cursor", home=self.fake_home)["hosts"][0]
        self.assertEqual(st_cur["mcpOwnership"], "corrupted")
        self.assertEqual(st_cur["bridgeState"], "conflict")
        self.assertEqual(st_cur["configState"], "corrupted")
        self.assertEqual(st_cur["runtimeState"], "blocked_corrupted")
        self.assertFalse(st_cur["ready"])
        self.assertFalse(st_cur["canCancelManaged"])

        ap_cur = integrate.apply(host="cursor", home=self.fake_home)
        self.assertFalse(ap_cur["ok"])
        self.assertEqual(ap_cur["results"][0]["mcp"], "refused_corrupted_config")
        self.assertTrue(paths["cursor"].is_symlink())

    # ------------------------------------------------------------------
    # 6. 旧版 Skill 参数明确弃用（零写盘）+ --mcp-only 完全兼容
    # ------------------------------------------------------------------
    def test_deprecated_skill_flags_rejected_zero_write_and_mcp_only_compatible(self) -> None:
        self._seed_all_8()
        shutil.rmtree(self.syn_home)
        self.assertFalse(self.syn_home.exists())

        snap_before = _snapshot_tree(self.fake_home)
        deprecated_flags = ("--force-skill", "--skill-only", "--with-skill", "--include-skill")
        for flag in deprecated_flags:
            for subcmd in ("apply", "remove", "status"):
                proc = self._run_cli_subprocess(["integrate", subcmd, "--host", "codex", flag])
                self.assertNotEqual(proc.returncode, 0, (subcmd, flag, proc.stdout, proc.stderr))
                err = json.loads(proc.stderr)
                self.assertEqual(err["error"], "deprecated_skill_option_unsupported", (subcmd, flag, err))
                self.assertIs(err.get("deprecated"), True, err)
                self.assertEqual(_snapshot_tree(self.fake_home), snap_before, f"{subcmd} {flag} 发生了磁盘写入!")

        # Python API force_skill=True 同样立即拒绝且零写盘
        with self.assertRaisesRegex(ValueError, "deprecated_skill_option_unsupported"):
            integrate.apply(host="codex", force_skill=True, home=self.fake_home)
        self.assertEqual(_snapshot_tree(self.fake_home), snap_before)
        self.assertFalse(self.syn_home.exists())

        # 原有 --mcp-only 路径保持完全兼容
        p_ap = self._run_cli_subprocess(["integrate", "apply", "--host", "codex", "--mcp-only"])
        self.assertEqual(p_ap.returncode, 0, p_ap.stderr)
        d_ap = json.loads(p_ap.stdout)
        self.assertTrue(d_ap["ok"])
        self.assertEqual(d_ap["results"][0]["mcp"], "updated")
        self.assertEqual(d_ap["status"]["bridgedHostsCount"], 1)
        self.assertEqual(list(self.fake_home.rglob("SKILL.md")), [])

        p_rm = self._run_cli_subprocess(["integrate", "remove", "--host", "codex", "--mcp-only"])
        self.assertEqual(p_rm.returncode, 0, p_rm.stderr)
        d_rm = json.loads(p_rm.stdout)
        self.assertTrue(d_rm["ok"])
        self.assertEqual(d_rm["results"][0]["mcp"], "removed")
        self.assertEqual(d_rm["status"]["bridgedHostsCount"], 0)

    # ------------------------------------------------------------------
    # 7. 禁止整体删除宿主配置文件 + 外部/篡改/共享/历史旧 MCP 预览与二次确认保护 + 未安装零残留
    # ------------------------------------------------------------------
    def test_never_delete_host_config_file_and_all_removal_protections(self) -> None:
        # (a) 当 agent-synapse 是配置文件中唯一条目时，取消桥接后 8 家配置文件全部必须仍然存在（绝不整文件删除）
        paths = self._seed_all_8(sole_entry_ready=True)
        ap = integrate.apply(host="all", home=self.fake_home)
        self.assertTrue(ap["ok"])
        rm = integrate.remove(host="all", home=self.fake_home)
        self.assertTrue(rm["ok"])
        for hid in ALL_8_HOSTS:
            self.assertTrue(paths[hid].is_file(), f"{hid} 宿主配置文件被整体删除!")
            self.assertNotIn("agent-synapse", paths[hid].read_text(encoding="utf-8"))

        # (b) 外部自定义、用户篡改、共享配置、历史旧 MCP 二次确认与未安装宿主零触碰
        paths = self._seed_all_8(sole_entry_ready=False)

        # 未安装 windsurf 但留有历史配置：preview-legacy / preview-remove / status / apply / remove 均拒绝且零读取改动
        shutil.rmtree(self.fake_home / "Applications" / "Windsurf.app")
        ws_entry = {"command": str(self.trusted_bin), "args": ["mcp"], "env": {"PATH": "/usr/bin"}}
        paths["windsurf"].write_text(
            integrate._jsonc_upsert_path(paths["windsurf"].read_text(encoding="utf-8"), ["mcpServers"], "agent-synapse", ws_entry),
            encoding="utf-8",
        )
        ws_before = (paths["windsurf"].stat().st_mtime_ns, paths["windsurf"].read_bytes())
        prev_leg_uninst = integrate.preview_legacy_mcp_removal("windsurf", home=self.fake_home)
        self.assertFalse(prev_leg_uninst["ok"])
        self.assertEqual(prev_leg_uninst["reason"], "host_not_installed")
        self.assertEqual((paths["windsurf"].stat().st_mtime_ns, paths["windsurf"].read_bytes()), ws_before)

        # zcode: 历史可信旧 MCP（无账本），含敏感 PATH 值，验证双作用域令牌 preview-legacy & preview-remove
        ledger_file = self.syn_home / "integrations.json"
        ledger_file.unlink(missing_ok=True)
        secret_path = "/secret/r16-DO-NOT-LEAK:/usr/bin"
        zc_entry = {"command": str(self.trusted_bin), "args": ["mcp"], "env": {"PATH": secret_path}}
        paths["zcode"].write_text(
            integrate._jsonc_upsert_path(paths["zcode"].read_text(encoding="utf-8"), ["mcp", "servers"], "agent-synapse", zc_entry),
            encoding="utf-8",
        )

        # 无令牌 remove 拒绝
        rm_no_tok = integrate.remove(host="zcode", home=self.fake_home)
        self.assertEqual(rm_no_tok["results"][0]["mcp"], "refused_unverified_provenance")
        self.assertTrue(rm_no_tok["results"][0]["legacyConfirmable"])

        # preview-remove（bridge 作用域）与 preview-legacy（mcp_only 作用域）均零写盘且零泄密
        snap_before_prev = _snapshot_tree(self.fake_home)
        p_br = integrate.preview_remove("zcode", home=self.fake_home)
        p_lg = integrate.preview_legacy_mcp_removal("zcode", home=self.fake_home)
        self.assertEqual(_snapshot_tree(self.fake_home), snap_before_prev)
        self.assertNotIn("r16-DO-NOT-LEAK", json.dumps([p_br, p_lg], ensure_ascii=False))
        tok_br = p_br["legacyPreview"]["confirmToken"]
        tok_lg = p_lg["legacyPreview"]["confirmToken"]
        self.assertTrue(tok_br.startswith("legacy-rm-bridge-"))
        self.assertTrue(tok_lg.startswith("legacy-rm-"))

        # 作用域错配必须拒绝
        with self.assertRaisesRegex(ValueError, "invalid_legacy_confirm_token"):
            integrate.remove(host="zcode", mcp_only=True, home=self.fake_home, confirm_legacy_token=tok_br)
        with self.assertRaisesRegex(ValueError, "legacy_confirm_requires_single_host_mcp_only"):
            integrate.remove(host="zcode", mcp_only=False, home=self.fake_home, confirm_legacy_token=tok_lg)

        # 合法 bridge 令牌确认移除，保留 JSONC 注释与邻居
        rm_ok = integrate.remove(host="zcode", mcp_only=False, home=self.fake_home, confirm_legacy_token=tok_br)
        self.assertTrue(rm_ok["ok"])
        self.assertEqual(rm_ok["results"][0]["mcp"], "removed")
        self.assertTrue(paths["zcode"].is_file())
        self.assertIn("// 行注释必须保留", paths["zcode"].read_text(encoding="utf-8"))
        self.assertIn("/* 块注释必须保留 */", paths["zcode"].read_text(encoding="utf-8"))
        self.assertIn('"keep-zcode"', paths["zcode"].read_text(encoding="utf-8"))

        # (c) 用户篡改（modified_by_user）、多宿主共享（shared_config_in_use）与破损账本（corrupted_ledger）保护
        integrate.apply(host="agy", home=self.fake_home)
        agy_doc = json.loads(paths["agy"].read_text(encoding="utf-8"))
        agy_doc["mcpServers"]["agent-synapse"]["args"] = ["mcp", "--user-edited"]
        paths["agy"].write_text(json.dumps(agy_doc, indent=2) + "\n", encoding="utf-8")
        agy_edited = paths["agy"].read_bytes()

        st_agy = integrate.status(host="agy", home=self.fake_home)["hosts"][0]
        self.assertEqual(st_agy["mcpOwnership"], "modified_by_user")
        self.assertEqual(st_agy["bridgeState"], "connected_external")
        self.assertEqual(st_agy["configState"], "configured_external")
        self.assertFalse(st_agy["canCancelManaged"])
        self.assertTrue(st_agy["ready"])

        prev_agy = integrate.preview_remove("agy", home=self.fake_home)
        self.assertEqual(prev_agy["mcpAction"], "keep_modified_by_user")
        self.assertFalse(prev_agy["canProceed"])
        self.assertIn("refused_modified_by_user", prev_agy["refusedReasons"])

        rm_agy = integrate.remove(host="agy", home=self.fake_home)
        self.assertEqual(rm_agy["results"][0]["mcp"], "refused_modified_by_user")
        self.assertEqual(paths["agy"].read_bytes(), agy_edited)

        # 多宿主共享 MCP 配置保护
        shared_mcp = self.root / "r16-shared-mcp.json"
        shutil.copy2(paths["claude"], shared_mcp)
        orig_specs = integrate._host_specs

        def shared_specs(home: Optional[Path] = None) -> list[dict[str, Any]]:
            specs = orig_specs(home)
            for s in specs:
                if s["id"] in ("claude", "cursor"):
                    s["mcpFile"] = shared_mcp
            return specs

        with mock.patch.object(integrate, "_host_specs", side_effect=shared_specs):
            integrate.apply(host="claude", home=self.fake_home)
            integrate.apply(host="cursor", home=self.fake_home)
            prev_shared = integrate.preview_remove("claude", home=self.fake_home)
            self.assertEqual(prev_shared["mcpAction"], "keep_shared")
            self.assertFalse(prev_shared["canProceed"])
            self.assertIn("refused_shared_config_in_use", prev_shared["refusedReasons"])
            rm_shared = integrate.remove(host="claude", home=self.fake_home)
            self.assertEqual(rm_shared["results"][0]["mcp"], "refused_shared_config_in_use")
            self.assertIn("agent-synapse", shared_mcp.read_text(encoding="utf-8"))

        # 损坏归属账本保护：status / preview-remove / apply / remove 均拒绝且不覆写账本
        broken_ledger = "{r16-corrupted-ledger"
        ledger_file.write_text(broken_ledger, encoding="utf-8")
        st_corrupt = integrate.status(home=self.fake_home)
        self.assertTrue(st_corrupt["ledgerCorrupted"])
        self.assertEqual(st_corrupt["bridgedHostsCount"], 0)
        self.assertEqual(st_corrupt["readyCount"], 0)
        self.assertTrue(all(h["bridgeState"] == "conflict" and h["configState"] == "corrupted_ledger" and h["runtimeState"] == "blocked_corrupted" and not h["ready"] for h in st_corrupt["hosts"]))
        self.assertFalse(integrate.preview_remove("agy", home=self.fake_home)["canProceed"])
        self.assertFalse(integrate.apply(host="codex", home=self.fake_home)["ok"])
        self.assertFalse(integrate.remove(host="codex", home=self.fake_home)["ok"])
        self.assertEqual(ledger_file.read_text(encoding="utf-8"), broken_ledger)

    # ------------------------------------------------------------------
    # 7. P1 Codex TOML 结束注释不结束表：注释前后自定义键、同名冲突、点分键与合法其他表正常撤销
    # ------------------------------------------------------------------
    def test_codex_toml_trailing_comment_table_ownership_and_safe_removal(self) -> None:
        try:
            import tomllib  # type: ignore[import-not-found]
        except ImportError:
            tomllib = None

        self._install_marker("codex")
        cfg_path = self._seed_host_config("codex")

        def reset_codex_with_keep_env(env_line: str) -> str:
            ledger_file = self.syn_home / "integration-ledger.json"
            if ledger_file.exists():
                ledger_file.unlink()
            base_cfg = self._seed_host_config("codex")
            base_cfg.write_text(
                base_cfg.read_text(encoding="utf-8") + f"[mcp_servers.keep-codex.env]\n{env_line}\n",
                encoding="utf-8",
            )
            res_apply = cli.main(["integrate", "apply", "--host", "codex"])
            self.assertEqual(res_apply["results"][0]["mcp"], "updated")
            return base_cfg.read_text(encoding="utf-8")

        # (a) 注释前自定义键 / 注释后无同名自定义键 / 注释后与前表同名冲突键：一律判 modified_by_user 且预览与移除均拒绝、原文件逐字节不变
        for case_name, env_line, placement in (
            ("inside", 'SIZE = "large"', "inside"),
            ("outside", 'SIZE = "large"', "outside"),
            ("outside-duplicate", 'COLOR = "blue"', "outside"),
            ("dotted-outside", 'SIZE = "large"', "dotted"),
        ):
            applied = reset_codex_with_keep_env(env_line)
            if placement == "inside":
                mutated = applied.replace(integrate.TOML_END, 'COLOR = "red"\n' + integrate.TOML_END)
            elif placement == "outside":
                mutated = applied + 'COLOR = "red"\n'
            else:
                mutated = applied + 'extra.COLOR = "red"\n'
            cfg_path.write_text(mutated, encoding="utf-8")
            if tomllib is not None:
                parsed_before = tomllib.loads(mutated)["mcp_servers"]
                if placement == "dotted":
                    self.assertEqual(parsed_before["agent-synapse"]["env"]["extra"]["COLOR"], "red")
                else:
                    self.assertEqual(parsed_before["agent-synapse"]["env"]["COLOR"], "red")

            st = cli.main(["integrate", "status", "--host", "codex"])["hosts"][0]
            prev = cli.main(["integrate", "preview-remove", "--host", "codex"])
            rm = cli.main(["integrate", "remove", "--host", "codex"])
            self.assertEqual(st["mcpOwnership"], "modified_by_user", case_name)
            self.assertEqual(prev["mcpAction"], "keep_modified_by_user", case_name)
            self.assertFalse(prev["canProceed"], case_name)
            self.assertIn("refused_modified_by_user", prev["refusedReasons"], case_name)
            self.assertEqual(rm["results"][0]["mcp"], "refused_modified_by_user", case_name)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), mutated, case_name)
            # 无账本历史旧配置遇到注释后自定义键同样绝不可生成 legacy 确认令牌
            ledger_file = self.syn_home / "integration-ledger.json"
            if ledger_file.exists():
                ledger_file.unlink()
            prev_legacy = cli.main(["integrate", "preview-legacy", "--host", "codex"])
            self.assertFalse(prev_legacy["ok"], case_name)
            self.assertFalse(prev_legacy["legacyConfirmable"], case_name)

        # (b) restore_backup 同样拦截备份后在结束注释下追加的自定义键
        applied_r = reset_codex_with_keep_env('SIZE = "large"')
        mutated_r = applied_r + 'COLOR = "red"\n'
        cfg_path.write_text(mutated_r, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "restore_conflict_post_backup_changes"):
            integrate.restore_backup("codex", home=self.fake_home)
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), mutated_r)

        # (c) 结束注释后跟合法其他表（含注释、点分表名、数组、内联表、多行字符串）必须允许正常预览与撤销，且原其他配置语义完全不变
        applied_ok = reset_codex_with_keep_env('SIZE = "large"')
        trailing_valid = (
            '\n# 用户注释：后续独立表\n'
            '[mcp_servers.other-tool]\n'
            'command = "npx"\n'
            'args = ["other", "--flag"]\n'
            'env = { MODE = "prod", RETRIES = 3 }\n\n'
            '[projects."/tmp/demo"]\n'
            'trust_level = "trusted"\n'
            'note = """\nline1\nline2\n"""\n'
        )
        valid_before = applied_ok + trailing_valid
        cfg_path.write_text(valid_before, encoding="utf-8")
        st_ok = cli.main(["integrate", "status", "--host", "codex"])["hosts"][0]
        prev_ok = cli.main(["integrate", "preview-remove", "--host", "codex"])
        rm_ok = cli.main(["integrate", "remove", "--host", "codex"])
        self.assertEqual(st_ok["mcpOwnership"], "managed_unmodified")
        self.assertEqual(prev_ok["mcpAction"], "will_remove_managed")
        self.assertTrue(prev_ok["canProceed"])
        self.assertTrue(rm_ok["ok"])
        self.assertEqual(rm_ok["results"][0]["mcp"], "removed")
        after_text = cfg_path.read_text(encoding="utf-8")
        self.assertNotIn("agent-synapse", after_text)
        self.assertIn("# 用户注释：后续独立表", after_text)
        parsed_compat, _ = integrate._parse_toml_with_comments(after_text)
        self.assertEqual(parsed_compat["mcp_servers"]["keep-codex"]["env"], {"SIZE": "large"})
        self.assertEqual(parsed_compat["mcp_servers"]["other-tool"]["env"], {"MODE": "prod", "RETRIES": 3})
        self.assertEqual(parsed_compat["projects"]["/tmp/demo"]["trust_level"], "trusted")
        if tomllib is not None:
            parsed_std = tomllib.loads(after_text)
            self.assertEqual(parsed_std, parsed_compat)

        # (d) 纯标准库 TOML 解析器（Python 3.9+）必须拦截原本就含重复键的损坏 TOML
        dup_broken = '[mcp_servers.keep-codex.env]\nCOLOR = "blue"\nCOLOR = "red"\n'
        cfg_path.write_text(dup_broken, encoding="utf-8")
        st_dup = cli.main(["integrate", "status", "--host", "codex"])["hosts"][0]
        self.assertEqual(st_dup["mcpOwnership"], "corrupted")
        self.assertFalse(cli.main(["integrate", "preview-remove", "--host", "codex"])["canProceed"])
        self.assertEqual(cli.main(["integrate", "remove", "--host", "codex"])["results"][0]["mcp"], "refused_corrupted_config")
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), dup_broken)


if __name__ == "__main__":
    unittest.main()
