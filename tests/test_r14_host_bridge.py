"""R14/R16 宿主桥接（仅 MCP）单宿主精细控制、归属保护与安全预览隔离测试套件。

全程使用隔离临时 HOME / SYNAPSE_HOME 与模拟宿主目录，零真实宿主配置修改、零焦点打扰、零剪贴板/键鼠触碰。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from synapse import cli, config as cfg_mod, integrate


ALL_8_HOSTS = ("agy", "codex", "claude", "zcode", "opencode", "gemini", "cursor", "windsurf")


def _snapshot_tree(root: Path) -> dict[str, tuple[str, Optional[int], Optional[bytes]]]:
    """记录目录树内全部目录与文件（含隐藏文件）的只读快照，用于证明只读操作零写盘。"""
    snap: dict[str, tuple[str, Optional[int], Optional[bytes]]] = {}
    if not root.exists():
        return snap
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        dp = Path(dirpath)
        rel_d = str(dp.relative_to(root))
        snap[f"D:{rel_d}"] = ("dir", None, None)
        for fn in filenames:
            fp = dp / fn
            rel_f = str(fp.relative_to(root))
            if fp.is_symlink():
                snap[f"L:{rel_f}"] = ("symlink", None, os.readlink(fp).encode("utf-8"))
            else:
                st = fp.stat()
                snap[f"F:{rel_f}"] = ("file", st.st_mtime_ns, fp.read_bytes())
    return snap


class TestR14HostBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-r14-bridge-")
        self.root = Path(self._td.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(mode=0o700, parents=True)
        self.syn_home = self.fake_home / ".agent-synapse"
        self.syn_home.mkdir(mode=0o700, parents=True)

        # 模拟本机受信任的 synapse 可执行入口，用于隔离 CLI 与历史格式校验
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
                "OPENCODE_CONFIG": "",
            },
            clear=False,
        )
        self._env_patch.start()

        cfg = cfg_mod.default_config()
        cfg["unrelatedCustomKey"] = {"keep": "r14-preserve"}
        cfg_mod.save_config(cfg)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()

    def _install_host_marker(self, hid: str) -> Path:
        """在隔离 fake_home 中创建纯本地安装标记（.app 目录或可执行 CLI），绝不靠配置文件推断已安装。"""
        h = self.fake_home
        app_map = {
            "agy": "Antigravity.app",
            "codex": "ChatGPT.app",
            "claude": "Claude.app",
            "zcode": "ZCode.app",
            "cursor": "Cursor.app",
            "windsurf": "Windsurf.app",
        }
        if hid in app_map:
            p = h / "Applications" / app_map[hid]
            p.mkdir(parents=True, exist_ok=True)
            return p
        cli_map = {
            "opencode": "opencode",
            "gemini": "gemini",
        }
        if hid in cli_map:
            p = h / ".local" / "bin" / cli_map[hid]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            p.chmod(0o755)
            return p
        raise ValueError(hid)

    def _uninstall_host_marker(self, hid: str) -> None:
        h = self.fake_home
        for app_name in {
            "agy": ("Antigravity.app",),
            "codex": ("Codex.app", "ChatGPT.app"),
            "claude": ("Claude.app",),
            "zcode": ("ZCode.app",),
            "opencode": ("OpenCode.app",),
            "gemini": (),
            "cursor": ("Cursor.app", "Grok Build.app"),
            "windsurf": ("Windsurf.app", "Devin.app"),
        }[hid]:
            ap = h / "Applications" / app_name
            if ap.exists():
                shutil.rmtree(ap)
        for cli_name in {
            "agy": ("agy",),
            "codex": ("codex",),
            "claude": ("claude",),
            "zcode": ("zcode",),
            "opencode": ("opencode",),
            "gemini": ("gemini",),
            "cursor": ("cursor",),
            "windsurf": ("windsurf",),
        }[hid]:
            bp = h / ".local" / "bin" / cli_name
            bp.unlink(missing_ok=True)

    def _seed_config_only(self, hid: str) -> Path:
        """仅铺设宿主配置文件/残留，不安装本机 .app 或 CLI。"""
        h = self.fake_home
        if hid == "agy":
            p = h / ".gemini" / "config" / "mcp_config.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({"userTheme": "light", "mcpServers": {"keep-agy": {"command": "node", "args": ["a.js"]}}}, indent=2) + "\n",
                encoding="utf-8",
            )
            (h / ".gemini" / "antigravity" / "brain" / "sess-agy-1").mkdir(parents=True, exist_ok=True)
            (h / ".gemini" / "antigravity" / "brain" / "sess-agy-1" / "history.jsonl").write_text('{"keep":1}\n', encoding="utf-8")
            return p
        if hid == "codex":
            p = h / ".codex" / "config.toml"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                '# Codex 顶层注释保留\nmodel = "gpt-5.4"\n\n[mcp_servers.keep-codex]\ncommand = "npx"\nargs = ["other"]\n',
                encoding="utf-8",
            )
            (h / ".codex" / "auth.json").write_text('{"session":"keep-auth"}\n', encoding="utf-8")
            (h / ".codex" / "session_index.jsonl").write_text('{"id":"s1","thread_name":"Keep"}\n', encoding="utf-8")
            return p
        if hid == "claude":
            (h / ".claude").mkdir(parents=True, exist_ok=True)
            p = h / ".claude.json"
            p.write_text(
                json.dumps({"oauthAccount": "keep-login", "mcpServers": {"keep-claude": {"command": "npx", "args": ["c"]}}}, indent=2) + "\n",
                encoding="utf-8",
            )
            (h / ".claude" / "projects" / "demo").mkdir(parents=True, exist_ok=True)
            (h / ".claude" / "projects" / "demo" / "s1.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
            return p
        if hid == "zcode":
            p = h / ".zcode" / "cli" / "config.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                '{\n  // ZCode 注释保留\n  "theme": "dark",\n  /* 块注释保留 */\n  "mcp": {\n    "servers": {\n      "keep-zcode": {\n        "command": "npx",\n        "args": ["z"]\n      }\n    }\n  }\n}\n',
                encoding="utf-8",
            )
            (h / ".zcode" / "cli" / "db").mkdir(parents=True, exist_ok=True)
            (h / ".zcode" / "cli" / "db" / "auth.token").write_text("keep-zcode-login\n", encoding="utf-8")
            return p
        if hid == "opencode":
            p = h / ".config" / "opencode" / "opencode.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps(
                    {
                        "$schema": "https://opencode.ai/config.json",
                        "mcp": {"keep-oc": {"type": "local", "command": ["oc-tool"], "enabled": True}},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            return p
        if hid == "gemini":
            p = h / ".gemini" / "settings.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({"security": {"auth": "keep"}, "mcpServers": {"keep-gemini": {"command": "node", "args": ["g.js"]}}}, indent=2) + "\n",
                encoding="utf-8",
            )
            return p
        if hid == "cursor":
            p = h / ".cursor" / "mcp.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({"mcpServers": {"keep-cursor": {"command": "npx", "args": ["cur"]}}}, indent=2) + "\n",
                encoding="utf-8",
            )
            return p
        if hid == "windsurf":
            p = h / ".codeium" / "windsurf" / "mcp_config.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({"mcpServers": {"keep-windsurf": {"command": "npx", "args": ["ws"]}}}, indent=2) + "\n",
                encoding="utf-8",
            )
            return p
        raise ValueError(hid)

    def _seed_host(self, hid: str) -> Path:
        self._install_host_marker(hid)
        return self._seed_config_only(hid)

    def _seed_all_8(self) -> dict[str, Path]:
        return {hid: self._seed_host(hid) for hid in ALL_8_HOSTS}

    def test_local_installed_only_zero_one_partial_dynamic_refresh_and_zero_residue_touch(self) -> None:
        """覆盖用户最新纠正：0 / 1 / 部分 / 全部安装组合、不靠配置残留推断已安装、未安装零写入、禁止启动外部进程及刷新动态增删。"""
        import subprocess

        # 预先为 cursor / windsurf / gemini 铺设残留配置与损坏文件（但均未安装应用或 CLI）
        cur_res = self._seed_config_only("cursor")
        cur_res.write_text('{"mcpServers":{"agent-synapse":{"command":"/opt/legacy"}}}\n', encoding="utf-8")
        ws_res = self._seed_config_only("windsurf")
        ws_res.write_text("{broken-json-residue\n", encoding="utf-8")
        gem_res = self._seed_config_only("gemini")
        residue_before = {
            "cursor": (cur_res.stat().st_mtime_ns, cur_res.read_bytes()),
            "windsurf": (ws_res.stat().st_mtime_ns, ws_res.read_bytes()),
            "gemini": (gem_res.stat().st_mtime_ns, gem_res.read_bytes()),
        }

        def assert_residues_untouched() -> None:
            for name, path in (("cursor", cur_res), ("windsurf", ws_res), ("gemini", gem_res)):
                self.assertEqual((path.stat().st_mtime_ns, path.read_bytes()), residue_before[name], f"{name} 残留配置被触碰!")

        # 严禁为探测而启动任何真实宿主或外部 Agent CLI
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("forbidden_subprocess_popen")), \
             mock.patch.object(subprocess, "run", side_effect=AssertionError("forbidden_subprocess_run")):
            # 1) 0 家已安装宿主（即使 3 家有残留配置）
            st0 = integrate.status(home=self.fake_home)
            self.assertEqual(st0["supportedHostsCount"], 8)
            self.assertEqual(st0["availableHostsCount"], 0)
            self.assertEqual(st0["totalHostsCount"], 0)
            self.assertEqual(st0["installedCount"], 0)
            self.assertEqual(st0["bridgedHostsCount"], 0)
            self.assertEqual(st0["partialCount"], 0)
            self.assertEqual(st0["conflictCount"], 0)
            self.assertEqual(st0["hosts"], [])

            ap0 = integrate.apply(host="all", home=self.fake_home)
            self.assertTrue(ap0["ok"])
            self.assertEqual(ap0["results"], [])
            assert_residues_untouched()

            # 对未安装宿主显式单点 apply / preview-remove / remove 均拒绝且零写盘
            ap_cur = integrate.apply(host="cursor", home=self.fake_home)
            self.assertFalse(ap_cur["ok"])
            self.assertEqual(ap_cur["results"][0]["skipped"], "host_not_installed")
            prev_cur = integrate.preview_remove("cursor", home=self.fake_home)
            self.assertFalse(prev_cur["canProceed"])
            self.assertEqual(prev_cur["refusedReasons"], ["host_not_installed"])
            rm_cur = integrate.remove(host="cursor", home=self.fake_home)
            self.assertFalse(rm_cur["ok"])
            self.assertEqual(rm_cur["results"][0]["skipped"], "host_not_installed")
            assert_residues_untouched()

            # 2) 1 家已安装（仅安装 claude CLI，不先建配置文件 -> 已安装但未桥接仍可见并能单独桥接）
            self._install_host_marker("claude")
            st1 = integrate.status(home=self.fake_home)
            self.assertEqual(st1["totalHostsCount"], 1)
            self.assertEqual([h["id"] for h in st1["hosts"]], ["claude"])
            self.assertEqual(st1["bridgedHostsCount"], 0)
            self.assertEqual(st1["hosts"][0]["bridgeState"], "disconnected")

            ap1 = integrate.apply(host="claude", home=self.fake_home)
            self.assertTrue(ap1["ok"])
            self.assertEqual(ap1["status"]["totalHostsCount"], 1)
            self.assertEqual(ap1["status"]["bridgedHostsCount"], 1)
            assert_residues_untouched()

            # 3) 部分安装（新增 codex、agy、opencode、zcode；其中 zcode 路由禁用 -> 分母严格为 5）
            for hid in ("codex", "agy", "opencode", "zcode"):
                self._install_host_marker(hid)
            cfg_mod.set_agent_disabled("zcode", True, home=self.fake_home)

            st5 = integrate.status(home=self.fake_home)
            self.assertEqual(st5["totalHostsCount"], 5)
            self.assertEqual(st5["installedCount"], 5)
            self.assertEqual(st5["enabledInstalledCount"], 4)
            self.assertEqual(st5["disabledCount"], 1)
            self.assertEqual(st5["bridgedHostsCount"], 1)
            by5 = {h["id"]: h for h in st5["hosts"]}
            self.assertEqual(set(by5.keys()), {"claude", "codex", "agy", "opencode", "zcode"})
            self.assertTrue(by5["zcode"]["disabled"])
            self.assertEqual(by5["zcode"]["statusDetail"], "disabled_route")
            self.assertNotIn("cursor", by5)
            self.assertNotIn("windsurf", by5)
            self.assertNotIn("gemini", by5)

            # 批量「一键接入全部」仅影响当前已安装且启用集合，不复活 zcode，零触碰未安装残留
            ap_batch = integrate.apply(host="all", home=self.fake_home)
            self.assertTrue(ap_batch["ok"])
            self.assertEqual({r["id"] for r in ap_batch["results"]}, {"claude", "codex", "agy", "opencode", "zcode"})
            res_map = {r["id"]: r for r in ap_batch["results"]}
            self.assertEqual(res_map["zcode"]["skipped"], "agent_disabled")
            self.assertEqual(ap_batch["status"]["totalHostsCount"], 5)
            self.assertEqual(ap_batch["status"]["bridgedHostsCount"], 4)
            assert_residues_untouched()

            # 4) 刷新时卸载 opencode（故意留下其 opencode.json 作为残留）-> 立即从可用集合移除，分母变 4，残留配置毫发无损
            oc_file = self.fake_home / ".config" / "opencode" / "opencode.json"
            oc_before = (oc_file.stat().st_mtime_ns, oc_file.read_bytes())
            self._uninstall_host_marker("opencode")
            st4 = integrate.status(home=self.fake_home)
            self.assertEqual(st4["totalHostsCount"], 4)
            self.assertEqual(st4["bridgedHostsCount"], 3)
            self.assertNotIn("opencode", [h["id"] for h in st4["hosts"]])
            self.assertEqual((oc_file.stat().st_mtime_ns, oc_file.read_bytes()), oc_before)

            # 再次批量 apply / remove 也绝不触碰刚卸载的 opencode 残留或早先的 3 家残留
            ap_after = integrate.apply(host="all", home=self.fake_home)
            self.assertTrue(ap_after["ok"])
            self.assertNotIn("opencode", [r["id"] for r in ap_after["results"]])
            self.assertEqual((oc_file.stat().st_mtime_ns, oc_file.read_bytes()), oc_before)
            assert_residues_untouched()

    def test_status_contract_fields_and_uninstalled_vs_disabled_separation(self) -> None:
        """仅返回本机已安装宿主，路由禁用与未安装严格分开；单宿主查询未安装宿主不静默造垃圾目录。"""
        for hid in ("agy", "codex", "claude", "zcode"):
            self._seed_host(hid)
        cfg_mod.set_agent_disabled("codex", True, home=self.fake_home)
        cfg_mod.set_agent_disabled("cursor", True, home=self.fake_home)

        st = integrate.status(home=self.fake_home)
        self.assertEqual(st["supportedHostsCount"], 8)
        self.assertEqual(st["totalHostsCount"], 4)
        self.assertEqual(len(st["hosts"]), 4)
        self.assertEqual(st["installedCount"], 4)
        self.assertEqual(st["enabledInstalledCount"], 3)
        self.assertEqual(st["disabledCount"], 1)
        self.assertEqual(st["bridgedHostsCount"], 0)
        self.assertEqual(st["managedConnectedCount"], 0)

        by_id = {h["id"]: h for h in st["hosts"]}
        self.assertEqual(set(by_id.keys()), {"agy", "codex", "claude", "zcode"})
        self.assertEqual(st["bridgeMode"], "mcp_only")
        self.assertEqual(st["partialCount"], 0)
        required_keys = {
            "id", "title", "installed", "disabled", "mcpConfigured", "mcpOwnership",
            "mcpSharedWith", "legacyConfirmable", "bridgeState", "configState",
            "runtimeState", "runtimeLoadedVerified", "requiresHostReload",
            "hasManagedMcp", "hasAnyManaged", "canCancelManaged", "statusDetail",
            "mcpFile", "ready",
        }
        forbidden_skill_keys = {
            "skillSupported", "skillConfigured", "skillOwnership", "skillSharedWith",
            "skillName", "hasManagedSkill", "canComplete", "skillsDir",
        }
        for hid in ("agy", "codex", "claude", "zcode"):
            self.assertTrue(required_keys.issubset(by_id[hid].keys()), (hid, by_id[hid]))
            self.assertTrue(forbidden_skill_keys.isdisjoint(by_id[hid].keys()), (hid, by_id[hid]))

        self.assertTrue(by_id["codex"]["installed"])
        self.assertTrue(by_id["codex"]["disabled"])
        self.assertEqual(by_id["codex"]["bridgeState"], "disconnected")
        self.assertEqual(by_id["codex"]["statusDetail"], "disabled_route")

        self.assertTrue(by_id["agy"]["installed"])
        self.assertFalse(by_id["agy"]["disabled"])
        self.assertEqual(by_id["agy"]["statusDetail"], "disconnected")

        # 单宿主查询未安装宿主：如实回报 not_installed，不计入分母
        st_cur = integrate.status(home=self.fake_home, host="cursor")
        self.assertEqual(st_cur["totalHostsCount"], 0)
        self.assertFalse(st_cur["hosts"][0]["installed"])
        self.assertTrue(st_cur["hosts"][0]["disabled"])
        self.assertEqual(st_cur["hosts"][0]["statusDetail"], "not_installed")

        st_gem = integrate.status(home=self.fake_home, host="gemini")
        self.assertFalse(st_gem["hosts"][0]["installed"])
        self.assertEqual(st_gem["hosts"][0]["statusDetail"], "not_installed")

        # 单宿主 apply 未安装宿主（gemini / cursor）不静默造目录
        ap_uninst = integrate.apply(host="gemini", home=self.fake_home)
        self.assertFalse(ap_uninst["ok"])
        self.assertEqual(ap_uninst["results"][0]["skipped"], "host_not_installed")
        self.assertFalse((self.fake_home / ".gemini" / "settings.json").exists())
        self.assertFalse((self.fake_home / ".gemini" / "skills").exists())

    def test_all_8_hosts_single_bridge_and_single_cancel_with_strict_isolation(self) -> None:
        """8 家逐一单独桥接（含幂等重试）与逐一单独取消桥接：互不干扰、保留其他宿主/评论/登录态/会话历史/路由设置。"""
        paths = self._seed_all_8()
        cfg_before = (self.syn_home / "config.json").read_bytes()

        # 逐一桥接 8 家，计数精确从 1/8 递增到 8/8（仅 MCP，绝不写任何 Skill）
        for idx, hid in enumerate(ALL_8_HOSTS, start=1):
            others_before = {k: paths[k].read_bytes() for k in ALL_8_HOSTS if k != hid}
            ap = cli.main(["integrate", "apply", "--host", hid])
            self.assertTrue(ap["ok"], (hid, ap))
            r0 = ap["results"][0]
            self.assertEqual(r0["id"], hid)
            self.assertEqual(r0["mcp"], "updated", (hid, r0))
            self.assertNotIn("skill", r0)
            self.assertTrue(r0["reloadRequired"])

            # 归属账本仅登记 MCP，绝不写入任何 Skill 文件或新建 skillSha256
            ledger = json.loads((self.syn_home / "integrations.json").read_text(encoding="utf-8"))
            rec = ledger["managed"][hid]
            self.assertEqual(len(rec["entrySha256"]), 64)
            self.assertNotIn("skillSha256", rec)
            self.assertEqual(list(self.fake_home.rglob("SKILL.md")), [])

            # 其他 7 家与路由配置零改动
            for ok_id, orig_bytes in others_before.items():
                self.assertEqual(paths[ok_id].read_bytes(), orig_bytes, f"apply {hid} 意外改动了 {ok_id}")
            self.assertEqual((self.syn_home / "config.json").read_bytes(), cfg_before)

            st = ap["status"]
            self.assertEqual(st["totalHostsCount"], 8)
            self.assertEqual(st["bridgedHostsCount"], idx)
            self.assertEqual(st["managedConnectedCount"], idx)
            self.assertEqual(st["partialCount"], 0)
            h_st = next(h for h in st["hosts"] if h["id"] == hid)
            self.assertEqual(h_st["bridgeState"], "connected")
            self.assertEqual(h_st["configState"], "configured_managed")
            self.assertEqual(h_st["runtimeState"], "requires_host_reload")
            self.assertFalse(h_st["runtimeLoadedVerified"])
            self.assertTrue(h_st["hasManagedMcp"])
            self.assertTrue(h_st["hasAnyManaged"])
            self.assertTrue(h_st["canCancelManaged"])
            self.assertEqual(h_st["statusDetail"], "ok")

            # 幂等重跑
            ap2 = cli.main(["integrate", "apply", "--host", hid])
            self.assertTrue(ap2["ok"])
            self.assertEqual(ap2["results"][0]["mcp"], "unchanged")
            self.assertNotIn("skill", ap2["results"][0])
            self.assertFalse(ap2["results"][0]["reloadRequired"])

        # 逐一预览并取消桥接 8 家，计数精确从 7/8 递减到 0/8
        for idx, hid in enumerate(ALL_8_HOSTS, start=1):
            others_before = {k: paths[k].read_bytes() for k in ALL_8_HOSTS if k != hid}
            tree_before_preview = _snapshot_tree(self.fake_home)
            prev = cli.main(["integrate", "preview-remove", "--host", hid])
            self.assertEqual(_snapshot_tree(self.fake_home), tree_before_preview, f"preview-remove {hid} 发生了磁盘写入!")
            self.assertTrue(prev["ok"], (hid, prev))
            self.assertEqual(prev["mcpAction"], "will_remove_managed")
            self.assertNotIn("skillAction", prev)
            self.assertTrue(prev["canProceed"])
            self.assertTrue(prev["reloadRequired"])
            self.assertEqual(len(prev["willRemovePaths"]), 1)
            self.assertEqual(prev["refusedReasons"], [])
            self.assertIsNone(prev["legacyPreview"])

            rm = cli.main(["integrate", "remove", "--host", hid])
            self.assertTrue(rm["ok"], (hid, rm))
            rr = rm["results"][0]
            self.assertEqual(rr["mcp"], "removed", (hid, rr))
            self.assertNotIn("skill", rr)
            self.assertNotIn("skillRemoved", rr)
            self.assertTrue(rr["configRemoved"])
            self.assertTrue(rr["reloadRequired"])

            # 校验原邻居 MCP、注释与非托管内容保留
            raw_after = paths[hid].read_text(encoding="utf-8")
            self.assertNotIn("agent-synapse", raw_after)
            if hid == "codex":
                self.assertIn("# Codex 顶层注释保留", raw_after)
                self.assertIn("[mcp_servers.keep-codex]", raw_after)
            elif hid == "zcode":
                self.assertIn("// ZCode 注释保留", raw_after)
                self.assertIn("/* 块注释保留 */", raw_after)
                self.assertIn('"keep-zcode"', raw_after)

            # 其他 7 家与路由配置零改动
            for ok_id, orig_bytes in others_before.items():
                self.assertEqual(paths[ok_id].read_bytes(), orig_bytes, f"remove {hid} 意外改动了 {ok_id}")
            self.assertEqual((self.syn_home / "config.json").read_bytes(), cfg_before)

            st_after = rm["status"]
            self.assertEqual(st_after["bridgedHostsCount"], 8 - idx)
            self.assertEqual(st_after["managedConnectedCount"], 8 - idx)
            h_after = next(h for h in st_after["hosts"] if h["id"] == hid)
            self.assertEqual(h_after["bridgeState"], "disconnected")
            self.assertFalse(h_after["hasAnyManaged"])
            self.assertFalse(h_after["canCancelManaged"])

            # 幂等二次取消
            rm2 = cli.main(["integrate", "remove", "--host", hid])
            self.assertTrue(rm2["ok"])
            self.assertEqual(rm2["results"][0]["mcp"], "absent")
            self.assertNotIn("skill", rm2["results"][0])
            self.assertFalse(rm2["results"][0]["reloadRequired"])

        # 登录态与会话历史文件毫发无损
        self.assertEqual((self.fake_home / ".codex" / "auth.json").read_text(encoding="utf-8"), '{"session":"keep-auth"}\n')
        self.assertEqual((self.fake_home / ".codex" / "session_index.jsonl").read_text(encoding="utf-8"), '{"id":"s1","thread_name":"Keep"}\n')
        self.assertEqual((self.fake_home / ".gemini" / "antigravity" / "brain" / "sess-agy-1" / "history.jsonl").read_text(encoding="utf-8"), '{"keep":1}\n')
        self.assertEqual((self.fake_home / ".zcode" / "cli" / "db" / "auth.token").read_text(encoding="utf-8"), "keep-zcode-login\n")
        self.assertEqual((self.fake_home / ".claude" / "projects" / "demo" / "s1.jsonl").read_text(encoding="utf-8"), '{"type":"user"}\n')
        self.assertEqual(json.loads((self.syn_home / "config.json").read_text(encoding="utf-8")).get("unrelatedCustomKey"), {"keep": "r14-preserve"})

    def test_partial_completion_and_managed_cleanup_with_custom_entry_preservation(self) -> None:
        """仅 MCP 桥接真源：单独有效 MCP 即 connected（无 partial/missing_skill）；仅有旧 Skill 判 disconnected 且零删除；自定义 MCP 不覆写且不误删。"""
        paths = self._seed_all_8()

        # 1) 仅有有效 MCP（无任何 Skill）-> 直接 connected / ready=True / bridgedHostsCount=1 / partialCount=0
        ap_mcp = integrate.apply(host="agy", mcp_only=True, home=self.fake_home)
        self.assertTrue(ap_mcp["ok"])
        h_conn = next(h for h in ap_mcp["status"]["hosts"] if h["id"] == "agy")
        self.assertEqual(h_conn["bridgeState"], "connected")
        self.assertEqual(h_conn["statusDetail"], "ok")
        self.assertTrue(h_conn["ready"])
        self.assertTrue(h_conn["hasManagedMcp"])
        self.assertTrue(h_conn["canCancelManaged"])
        self.assertEqual(ap_mcp["status"]["bridgedHostsCount"], 1)
        self.assertEqual(ap_mcp["status"]["partialCount"], 0)

        # 再次 apply 幂等无操作且绝不创建 Skill
        ap_idem = integrate.apply(host="agy", home=self.fake_home)
        self.assertTrue(ap_idem["ok"])
        self.assertEqual(ap_idem["results"][0]["mcp"], "unchanged")
        self.assertEqual(list(self.fake_home.rglob("SKILL.md")), [])

        # 2) 磁盘存在旧 Skill 但无 MCP -> disconnected / ready=False / partialCount=0；remove/preview-remove 绝不删旧 Skill
        agy_legacy_skill = self.fake_home / ".gemini" / "config" / "skills" / "agent-synapse" / "SKILL.md"
        agy_legacy_skill.parent.mkdir(parents=True, exist_ok=True)
        agy_legacy_skill.write_text("# Legacy skill untouched\n", encoding="utf-8")
        legacy_bytes = agy_legacy_skill.read_bytes()

        rm_mcp_only = integrate.remove(host="agy", mcp_only=True, home=self.fake_home)
        self.assertTrue(rm_mcp_only["ok"])
        self.assertEqual(agy_legacy_skill.read_bytes(), legacy_bytes)
        h_disc = next(h for h in rm_mcp_only["status"]["hosts"] if h["id"] == "agy")
        self.assertEqual(h_disc["bridgeState"], "disconnected")
        self.assertEqual(h_disc["statusDetail"], "disconnected")
        self.assertFalse(h_disc["ready"])
        self.assertFalse(h_disc["hasManagedMcp"])
        self.assertFalse(h_disc["canCancelManaged"])
        self.assertEqual(rm_mcp_only["status"]["bridgedHostsCount"], 0)
        self.assertEqual(rm_mcp_only["status"]["partialCount"], 0)

        prev_skill_only = integrate.preview_remove("agy", home=self.fake_home)
        self.assertEqual(prev_skill_only["mcpAction"], "absent")
        self.assertFalse(prev_skill_only["canProceed"])
        self.assertFalse(prev_skill_only["reloadRequired"])
        self.assertEqual(prev_skill_only["refusedReasons"], ["nothing_to_remove"])

        rm_skill_only = integrate.remove(host="agy", home=self.fake_home)
        self.assertTrue(rm_skill_only["ok"])
        self.assertEqual(rm_skill_only["results"][0]["mcp"], "absent")
        self.assertFalse(rm_skill_only["results"][0]["reloadRequired"])
        self.assertEqual(agy_legacy_skill.read_bytes(), legacy_bytes)

        # 重新 apply 仅接入 MCP，旧 Skill 完好无损
        ap_re = integrate.apply(host="agy", home=self.fake_home)
        self.assertEqual(ap_re["results"][0]["mcp"], "updated")
        self.assertEqual(next(h for h in ap_re["status"]["hosts"] if h["id"] == "agy")["bridgeState"], "connected")
        self.assertEqual(agy_legacy_skill.read_bytes(), legacy_bytes)

        # 3) 用户自建自定义 MCP：apply 拒绝覆写，status 为 connected_external 且不可取消，preview-remove 与 remove 保守保留
        custom_cursor_doc = {
            "mcpServers": {
                "agent-synapse": {"command": "/opt/custom/my-synapse", "args": ["--user"]},
                "keep-cursor": {"command": "npx", "args": ["cur"]},
            }
        }
        paths["cursor"].write_text(json.dumps(custom_cursor_doc, indent=2) + "\n", encoding="utf-8")
        before_cursor = paths["cursor"].read_text(encoding="utf-8")

        ap_cur = integrate.apply(host="cursor", home=self.fake_home)
        self.assertTrue(ap_cur["ok"])
        self.assertEqual(ap_cur["results"][0]["mcp"], "refused_custom_entry")
        self.assertEqual(paths["cursor"].read_text(encoding="utf-8"), before_cursor)
        h_cur = next(h for h in ap_cur["status"]["hosts"] if h["id"] == "cursor")
        self.assertEqual(h_cur["bridgeState"], "connected_external")
        self.assertTrue(h_cur["ready"])
        self.assertFalse(h_cur["hasManagedMcp"])
        self.assertFalse(h_cur["canCancelManaged"])

        prev_cur = integrate.preview_remove("cursor", home=self.fake_home)
        self.assertEqual(prev_cur["mcpAction"], "keep_unverified")
        self.assertFalse(prev_cur["canProceed"])
        self.assertFalse(prev_cur["reloadRequired"])
        self.assertIn("refused_unverified_provenance", prev_cur["refusedReasons"])

        rm_cur = integrate.remove(host="cursor", home=self.fake_home)
        self.assertEqual(rm_cur["results"][0]["mcp"], "refused_unverified_provenance")
        self.assertEqual(paths["cursor"].read_text(encoding="utf-8"), before_cursor)

    def test_old_ledger_without_skill_provenance_and_modified_skill_protection(self) -> None:
        """旧账本历史记录完整保留，既有或用户修改的旧 Skill 绝不触发冲突/降级、绝不被触碰或删除。"""
        self._seed_host("codex")
        self._seed_host("claude")

        # 1) 旧账本中保留历史 skill* 字段与磁盘旧 Skill：桥接态仅以 MCP 为准，取消仅移除 MCP，旧 Skill 与旧账本历史字段均完整保留
        integrate.apply(host="codex", home=self.fake_home)
        codex_skill = self.fake_home / ".codex" / "skills" / "agent-synapse" / "SKILL.md"
        codex_skill.parent.mkdir(parents=True, exist_ok=True)
        codex_skill.write_text("# Old managed skill from R14\n", encoding="utf-8")
        skill_bytes = codex_skill.read_bytes()

        ledger_path = self.syn_home / "integrations.json"
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        ledger["managed"]["codex"].update({
            "skillSha256": "a" * 64,
            "skillFile": str(codex_skill),
            "skillDir": str(codex_skill.parent),
            "skillHost": "codex",
        })
        ledger_path.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")

        st_codex = integrate.status(host="codex", home=self.fake_home)["hosts"][0]
        self.assertEqual(st_codex["mcpOwnership"], "managed_unmodified")
        self.assertEqual(st_codex["bridgeState"], "connected")
        self.assertTrue(st_codex["hasManagedMcp"])

        prev_codex = integrate.preview_remove("codex", home=self.fake_home)
        self.assertEqual(prev_codex["mcpAction"], "will_remove_managed")
        self.assertEqual(len(prev_codex["willRemovePaths"]), 1)
        self.assertNotIn(str(codex_skill), prev_codex["willRemovePaths"])

        rm_codex = integrate.remove(host="codex", home=self.fake_home)
        self.assertEqual(rm_codex["results"][0]["mcp"], "removed")
        self.assertEqual(codex_skill.read_bytes(), skill_bytes)
        ledger_after = json.loads(ledger_path.read_text(encoding="utf-8"))
        self.assertEqual(ledger_after["managed"]["codex"].get("skillSha256"), "a" * 64)
        self.assertEqual(ledger_after["managed"]["codex"].get("skillFile"), str(codex_skill))

        # 2) 用户修改旧 Skill 内容与目录内新增自建文件：完全忽略，不影响 MCP 接入/状态/移除，且 Skill 零改动
        integrate.apply(host="claude", home=self.fake_home)
        cl_skill = self.fake_home / ".claude" / "skills" / "agent-synapse" / "SKILL.md"
        cl_skill.parent.mkdir(parents=True, exist_ok=True)
        cl_skill.write_text("# User custom note\n", encoding="utf-8")
        edited_bytes = cl_skill.read_bytes()

        st_cl = integrate.status(host="claude", home=self.fake_home)["hosts"][0]
        self.assertEqual(st_cl["bridgeState"], "connected")

        ap_cl = integrate.apply(host="claude", home=self.fake_home)
        self.assertEqual(ap_cl["results"][0]["mcp"], "unchanged")
        self.assertEqual(cl_skill.read_bytes(), edited_bytes)

        prev_cl = integrate.preview_remove("claude", home=self.fake_home)
        self.assertEqual(prev_cl["mcpAction"], "will_remove_managed")
        self.assertEqual(len(prev_cl["willRemovePaths"]), 1)

        rm_cl = integrate.remove(host="claude", home=self.fake_home)
        self.assertEqual(rm_cl["results"][0]["mcp"], "removed")
        self.assertEqual(cl_skill.read_bytes(), edited_bytes)

    def test_shared_mcp_and_shared_skill_dir_protection(self) -> None:
        """共享 MCP 配置保护：单宿主取消绝不误删另一启用中宿主仍在使用的共享 MCP；既有共享 Skill 目录完全不受触碰。"""
        paths = self._seed_all_8()
        shared_mcp = self.root / "shared-mcp.jsonc"
        shutil.copy2(paths["zcode"], shared_mcp)
        shared_skill = self.root / "shared-skills" / "agent-synapse" / "SKILL.md"
        shared_skill.parent.mkdir(parents=True)
        shared_skill.write_text("# Shared user skill untouched\n", encoding="utf-8")
        shared_skill_bytes = shared_skill.read_bytes()

        orig_specs = integrate._host_specs

        def patched_specs(home: Optional[Path] = None) -> list[dict[str, Any]]:
            specs = orig_specs(home)
            for s in specs:
                if s["id"] in ("zcode", "opencode"):
                    s["mcpFile"] = shared_mcp
            return specs

        with mock.patch.object(integrate, "_host_specs", side_effect=patched_specs):
            integrate.apply(host="zcode", home=self.fake_home)
            integrate.apply(host="opencode", home=self.fake_home)
            integrate.apply(host="claude", home=self.fake_home)
            integrate.apply(host="cursor", home=self.fake_home)

            st = {h["id"]: h for h in integrate.status(home=self.fake_home)["hosts"]}
            self.assertEqual(st["zcode"]["mcpSharedWith"], ["opencode"])
            self.assertEqual(st["opencode"]["mcpSharedWith"], ["zcode"])
            self.assertEqual(st["zcode"]["statusDetail"], "shared_config")
            self.assertFalse(st["zcode"]["canCancelManaged"])

            # 预览与移除 zcode：MCP 共享被保护保留，canProceed=False
            prev_zc = integrate.preview_remove("zcode", home=self.fake_home)
            self.assertEqual(prev_zc["mcpAction"], "keep_shared")
            self.assertFalse(prev_zc["canProceed"])
            self.assertIn("refused_shared_config_in_use", prev_zc["refusedReasons"])
            self.assertNotIn(str(shared_mcp), prev_zc["willRemovePaths"])

            rm_zc = integrate.remove(host="zcode", home=self.fake_home)
            self.assertEqual(rm_zc["results"][0]["mcp"], "refused_shared_config_in_use")
            self.assertIn("agent-synapse", shared_mcp.read_text(encoding="utf-8"))

            # 预览与移除 cursor：独立 MCP 非共享可移除，共享 Skill 目录零改动
            prev_cur = integrate.preview_remove("cursor", home=self.fake_home)
            self.assertEqual(prev_cur["mcpAction"], "will_remove_managed")
            self.assertTrue(prev_cur["canProceed"])

            rm_cur = integrate.remove(host="cursor", home=self.fake_home)
            self.assertEqual(rm_cur["results"][0]["mcp"], "removed")
            self.assertEqual(shared_skill.read_bytes(), shared_skill_bytes)

    def test_preview_remove_zero_disk_write_zero_env_leak_and_legacy_confirm_token(self) -> None:
        """preview-remove 零写盘、零环境变量值泄露；历史旧 MCP 需桥接确认令牌移除，错误/过期/跨宿主令牌均拒绝。"""
        p_zc = self._seed_host("zcode")
        p_agy = self._seed_host("agy")
        secret_path = "/secret/token-path-DO-NOT-LEAK-R14:/usr/bin"

        zc_entry = {"command": str(self.trusted_bin), "args": ["mcp"], "env": {"PATH": secret_path}}
        p_zc.write_text(
            integrate._jsonc_upsert_path(p_zc.read_text(encoding="utf-8"), ["mcp", "servers"], "agent-synapse", zc_entry),
            encoding="utf-8",
        )
        agy_entry = {"command": str(self.trusted_bin), "args": ["mcp"], "env": {"PATH": secret_path}}
        p_agy.write_text(
            integrate._jsonc_upsert_path(p_agy.read_text(encoding="utf-8"), ["mcpServers"], "agent-synapse", agy_entry),
            encoding="utf-8",
        )

        # 放一份无账本历史 Skill，同时删除整个 syn_home 以严验 preview-remove 连 .integrate.lock 都不创建
        zc_skill = self.fake_home / ".zcode" / "skills" / "agent-synapse" / "SKILL.md"
        zc_skill.parent.mkdir(parents=True, exist_ok=True)
        zc_skill.write_text("# Legacy unverified skill must stay\n", encoding="utf-8")
        shutil.rmtree(self.syn_home)
        self.assertFalse(self.syn_home.exists())

        before_snap = _snapshot_tree(self.fake_home)
        prev_zc = cli.main(["integrate", "preview-remove", "--host", "zcode"])
        prev_agy = cli.main(["integrate", "preview-remove", "--host", "agy"])
        self.assertEqual(_snapshot_tree(self.fake_home), before_snap, "preview-remove 绝对不允许创建任何文件或目录!")
        self.assertFalse(self.syn_home.exists())

        dumped = json.dumps([prev_zc, prev_agy], ensure_ascii=False)
        self.assertNotIn("DO-NOT-LEAK-R14", dumped)
        self.assertNotIn(secret_path, dumped)

        self.assertTrue(prev_zc["ok"])
        self.assertEqual(prev_zc["mcpAction"], "needs_legacy_confirm")
        self.assertNotIn("skillAction", prev_zc)
        self.assertTrue(prev_zc["canProceed"])
        self.assertTrue(prev_zc["reloadRequired"])
        lp = prev_zc["legacyPreview"]
        self.assertIsNotNone(lp)
        self.assertTrue(lp["confirmToken"].startswith("legacy-rm-bridge-"))
        self.assertEqual(lp["envKeys"], ["PATH"])
        self.assertEqual(lp["command"], str(self.trusted_bin))
        self.assertEqual(lp["args"], ["mcp"])
        self.assertEqual(lp["path"], str(p_zc.resolve()))
        self.assertEqual(len(lp["versionSha256"]), 64)
        self.assertTrue(lp["reloadRequired"])

        tok_zc = lp["confirmToken"]
        tok_agy = prev_agy["legacyPreview"]["confirmToken"]
        zc_orig_bytes = p_zc.read_bytes()

        # 负例 1：错误令牌 / 跨宿主令牌
        bad_rm = integrate.remove(host="zcode", mcp_only=False, home=self.fake_home, confirm_legacy_token="legacy-rm-bridge-" + "0" * 32)
        self.assertFalse(bad_rm["ok"])
        self.assertEqual(bad_rm["results"][0]["mcp"], "refused_confirmation_mismatch")
        self.assertEqual(p_zc.read_bytes(), zc_orig_bytes)

        cross_rm = integrate.remove(host="zcode", mcp_only=False, home=self.fake_home, confirm_legacy_token=tok_agy)
        self.assertFalse(cross_rm["ok"])
        self.assertEqual(cross_rm["results"][0]["mcp"], "refused_confirmation_mismatch")
        self.assertEqual(p_zc.read_bytes(), zc_orig_bytes)

        # 负例 2：批量 host="all" 或 mcp_only 作用域错配直接拒绝
        with self.assertRaisesRegex(ValueError, "legacy_confirm_requires_single_host"):
            integrate.remove(host="all", mcp_only=False, home=self.fake_home, confirm_legacy_token=tok_zc)
        with self.assertRaisesRegex(ValueError, "invalid_legacy_confirm_token"):
            integrate.remove(host="zcode", mcp_only=True, home=self.fake_home, confirm_legacy_token=tok_zc)

        # 负例 3：preview 后文件变动 1 字节 -> 旧令牌立即失效
        p_zc.write_text(p_zc.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        stale_rm = integrate.remove(host="zcode", mcp_only=False, home=self.fake_home, confirm_legacy_token=tok_zc)
        self.assertFalse(stale_rm["ok"])
        self.assertEqual(stale_rm["results"][0]["mcp"], "refused_confirmation_mismatch")
        p_zc.write_bytes(zc_orig_bytes)

        # 正例：合法桥接确认令牌移除历史 MCP，保留注释、邻居与旧 Skill（零触碰）
        ok_rm = cli.main(["integrate", "remove", "--host", "zcode", "--confirm-legacy", tok_zc])
        self.assertTrue(ok_rm["ok"], ok_rm)
        self.assertEqual(ok_rm["results"][0]["mcp"], "removed")
        self.assertNotIn("skill", ok_rm["results"][0])
        self.assertNotIn("agent-synapse", p_zc.read_text(encoding="utf-8"))
        self.assertIn("// ZCode 注释保留", p_zc.read_text(encoding="utf-8"))
        self.assertIn('"keep-zcode"', p_zc.read_text(encoding="utf-8"))
        self.assertTrue(zc_skill.is_file())

    def test_batch_vs_single_disabled_route_corrupted_conflict_and_retry_recovery(self) -> None:
        """批量 apply 与单项互不干扰；路由禁用不被复活；MCP 配置/账本损坏保守拒绝，旧 Skill 目录损坏绝不影响 MCP 桥接。"""
        paths = self._seed_all_8()
        # 让 cursor 卸载（刻意保留其 ~/.cursor/mcp.json 作为残留配置，验证彻底不显示、不写入、零触碰）
        self._uninstall_host_marker("cursor")
        cursor_residue_before = (paths["cursor"].stat().st_mtime_ns, paths["cursor"].read_bytes())
        # 禁用 claude 路由
        cfg_mod.set_agent_disabled("claude", True, home=self.fake_home)
        # 损坏 gemini 配置 JSON
        broken_gemini = '{"mcpServers": {\n'
        paths["gemini"].write_text(broken_gemini, encoding="utf-8")
        # 损坏 windsurf 的旧 SKILL.md（目录冒充文件）：仅 MCP 模式下必须彻底忽略且不影响 windsurf 接入
        bad_ws_skill = self.fake_home / ".codeium" / "windsurf" / "skills" / "agent-synapse" / "SKILL.md"
        bad_ws_skill.mkdir(parents=True, exist_ok=True)

        ap_all = cli.main(["integrate", "apply"])
        self.assertFalse(ap_all["ok"])
        res_by_id = {r["id"]: r for r in ap_all["results"]}
        self.assertNotIn("cursor", res_by_id)
        self.assertEqual((paths["cursor"].stat().st_mtime_ns, paths["cursor"].read_bytes()), cursor_residue_before)
        self.assertEqual(res_by_id["claude"]["skipped"], "agent_disabled")
        self.assertIn("claude", cfg_mod.load_config(home=self.fake_home)["disabledAgents"])
        self.assertEqual(res_by_id["gemini"]["mcp"], "refused_corrupted_config")
        self.assertEqual(paths["gemini"].read_text(encoding="utf-8"), broken_gemini)
        self.assertEqual(res_by_id["windsurf"]["mcp"], "updated")
        self.assertTrue(res_by_id["windsurf"]["ok"])
        self.assertTrue(bad_ws_skill.is_dir())
        for ok_id in ("agy", "codex", "zcode", "opencode", "windsurf"):
            self.assertEqual(res_by_id[ok_id]["mcp"], "updated")
            self.assertNotIn("skill", res_by_id[ok_id])

        st = {h["id"]: h for h in ap_all["status"]["hosts"]}
        self.assertEqual(ap_all["status"]["totalHostsCount"], 7)
        self.assertEqual(ap_all["status"]["bridgedHostsCount"], 5)
        self.assertEqual(ap_all["status"]["conflictCount"], 1)
        self.assertEqual(ap_all["status"]["partialCount"], 0)
        self.assertNotIn("cursor", st)
        self.assertEqual(st["gemini"]["bridgeState"], "conflict")
        self.assertEqual(st["gemini"]["statusDetail"], "corrupted_config")
        self.assertEqual(st["windsurf"]["bridgeState"], "connected")
        self.assertEqual(st["windsurf"]["statusDetail"], "ok")
        self.assertEqual(st["claude"]["statusDetail"], "disabled_route")

        # 单宿主 apply 已禁用宿主绝不越权复活
        ap_cl_blocked = integrate.apply(host="claude", home=self.fake_home)
        self.assertFalse(ap_cl_blocked["ok"])
        self.assertEqual(ap_cl_blocked["results"][0]["skipped"], "agent_disabled_requires_reenable")
        self.assertIn("claude", cfg_mod.load_config(home=self.fake_home)["disabledAgents"])

        # 修复 gemini 配置后重试，精确恢复 connected 且幂等；windsurf 损坏 Skill 目录保留但仍为 connected
        paths["gemini"].write_text(json.dumps({"mcpServers": {"keep-gemini": {"command": "node"}}}, indent=2) + "\n", encoding="utf-8")
        ap_g_ok = integrate.apply(host="gemini", home=self.fake_home)
        self.assertTrue(ap_g_ok["ok"], ap_g_ok)
        self.assertEqual(next(h for h in ap_g_ok["status"]["hosts"] if h["id"] == "gemini")["bridgeState"], "connected")

        ap_w_ok = integrate.apply(host="windsurf", home=self.fake_home)
        self.assertTrue(ap_w_ok["ok"], ap_w_ok)
        self.assertEqual(ap_w_ok["results"][0]["mcp"], "unchanged")
        self.assertEqual(next(h for h in ap_w_ok["status"]["hosts"] if h["id"] == "windsurf")["bridgeState"], "connected")
        self.assertEqual(ap_w_ok["status"]["bridgedHostsCount"], 6)
        self.assertTrue(bad_ws_skill.is_dir())

        # 归属账本损坏时，status / preview-remove / apply / remove 全部保守拒绝且不覆写账本
        ledger_path = self.syn_home / "integrations.json"
        broken_ledger = "{corrupted-ledger"
        ledger_path.write_text(broken_ledger, encoding="utf-8")
        st_bad = integrate.status(home=self.fake_home)
        self.assertTrue(st_bad["ledgerCorrupted"])
        self.assertTrue(all(h["bridgeState"] == "conflict" and h["statusDetail"] == "corrupted_ledger" for h in st_bad["hosts"]))
        self.assertTrue(all(not h["canCancelManaged"] and not h["ready"] for h in st_bad["hosts"]))

        prev_bad = integrate.preview_remove("agy", home=self.fake_home)
        self.assertFalse(prev_bad["ok"])
        self.assertFalse(prev_bad["canProceed"])
        self.assertEqual(prev_bad["refusedReasons"], ["refused_corrupted_ledger"])
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), broken_ledger)


if __name__ == "__main__":
    unittest.main()
