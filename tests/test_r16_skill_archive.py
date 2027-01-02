#!/usr/bin/env python3
"""R16 仓库 Skill 归档、零活跃分发与 install.sh 隔离幂等回归测试。

覆盖范围：
1. 活跃分发路径 `skill/SKILL.md` 与 `skill/` 目录已移除，全仓不存在任何名为 `SKILL.md` 的活跃 Skill；
2. 归档文件 `docs/archive/agent-synapse-skill.md` 存在，字节数（2648）、行数（41）与 SHA-256 与原 `skill/SKILL.md`
   （提交 `6afd074`）严格 100% 逐字节一致；
3. 归档索引 `docs/archive/README.md` 包含历史警示（切勿执行 `synapse run` / `bg-send --allow-flash` 旧示例）、
   来源提交、原路径、SHA-256、本机既有 Skill 零触碰说明与精确恢复步骤；
4. 安装脚本 `install.sh`、构建/辅助脚本、非归档文档及代码不再包含指向活跃 `skill/SKILL.md` 的安装/分发引导
   或 `MCP + Skill` 过时文案，`README.md` 保持 680px 居中窄幅排版并同步 R15fix 说明，`docs/testing-e2e.md` 覆盖完整；
5. 在完全隔离的临时 `HOME` / `SYNAPSE_HOME` / `SYNAPSE_APP_DST` / `SYNAPSE_LINK_DIR` / `SYNAPSE_NOTIFICATION_SINK`
   中实跑真实 `install.sh`（默认安装、`--integrate` 首次接入、二次重复运行幂等、模拟升级重跑）与默认
   `synapse integrate apply`，验证仅写入 MCP、零写入 Skill、保护既有用户配置与 6 份模拟旧 Skill 副本（含
   OpenCode/Gemini/Windsurf 无归属历史副本、用户自建、软链共享与 `agent-orchestrator`）100% 逐字节原样保留。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_ARCHIVE_COMMIT = "6afd074"
EXPECTED_ARCHIVE_BYTES = 2648
EXPECTED_ARCHIVE_LINES = 41
EXPECTED_ARCHIVE_SHA256 = "936f925a2268cd8f4ac845d1c34baa4b4fa9cbd973e11ae868db58fc7fc950bb"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _find_all_skill_md_files(root: Path) -> set[str]:
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fn in filenames:
            if fn == "SKILL.md":
                rel = str((Path(dirpath) / fn).relative_to(root))
                found.add(rel)
    return found


def _create_isolated_host_environment(base_dir: Path) -> dict[str, object]:
    """构建完全隔离的临时 HOME、模拟已装宿主、既有用户配置及 6 份模拟旧 Skill 副本。"""
    iso_home = base_dir / "home"
    syn_home = iso_home / ".agent-synapse"
    iso_apps = iso_home / "Applications"
    iso_bins = iso_home / "host-bins"
    iso_link_dir = iso_home / ".local" / "bin"
    iso_app_dst = iso_apps / "AgentSynapse.app"
    notify_sink = base_dir / "notifications.jsonl"

    for d in (iso_home, syn_home, iso_apps, iso_bins, iso_link_dir):
        d.mkdir(parents=True, exist_ok=True)
    syn_home.chmod(0o700)

    # 模拟本机已安装 4 家宿主（覆盖 TOML、OpenCode mcp、Gemini mcpServers、Windsurf mcpServers）
    for cli_name in ("codex", "opencode", "gemini"):
        cli_path = iso_bins / cli_name
        cli_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cli_path.chmod(0o755)
    (iso_apps / "Windsurf.app").mkdir(parents=True, exist_ok=True)

    # 预埋既有用户配置文件（带邻居 MCP、注释、设置字段、登录态与路由配置）
    codex_dir = iso_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    codex_cfg = codex_dir / "config.toml"
    codex_cfg.write_text(
        "# user top comment preserved\n"
        'model = "o3"\n\n'
        "[mcp_servers.neighbor_tool]\n"
        'command = "/usr/local/bin/neighbor-mcp"\n',
        encoding="utf-8",
    )
    codex_auth = codex_dir / "auth.json"
    codex_auth.write_text('{"token_placeholder": "keep-untouched"}\n', encoding="utf-8")

    opencode_cfg = iso_home / ".config" / "opencode" / "opencode.json"
    opencode_cfg.parent.mkdir(parents=True, exist_ok=True)
    opencode_cfg.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "mcp": {
                    "neighbor-local": {
                        "type": "local",
                        "command": ["neighbor-bin", "mcp"],
                        "enabled": True,
                    }
                },
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    gemini_cfg = iso_home / ".gemini" / "settings.json"
    gemini_cfg.parent.mkdir(parents=True, exist_ok=True)
    gemini_cfg.write_text(
        json.dumps(
            {
                "security": {"auth": {"selectedType": "oauth-personal"}},
                "mcpServers": {"neighbor-gemini": {"command": "neighbor-g", "args": []}},
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    windsurf_cfg = iso_home / ".codeium" / "windsurf" / "mcp_config.json"
    windsurf_cfg.parent.mkdir(parents=True, exist_ok=True)
    windsurf_cfg.write_text(
        json.dumps(
            {"mcpServers": {"neighbor-ws": {"command": "neighbor-ws", "args": []}}},
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    syn_cfg = syn_home / "config.json"
    syn_cfg.write_text(
        json.dumps(
            {
                "agentWakeModes": {"agy": "app", "codex": "app"},
                "agentApps": {"agy": "Antigravity", "codex": "ChatGPT"},
                "customUserKeep": {"flag": "preserve-r16"},
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    # 预埋 6 份模拟旧 Skill 副本（覆盖 OpenCode / Gemini / Windsurf 三份无归属安装副本、用户自建、软链共享与旧桥接）
    shared_skill_dir = iso_home / "shared-skills" / "agent-synapse"
    shared_skill_dir.mkdir(parents=True, exist_ok=True)
    shared_skill_md = shared_skill_dir / "SKILL.md"
    shared_skill_md.write_text("# Shared symlinked user skill\nkeep-bytes-shared\n", encoding="utf-8")

    cursor_skill_link = iso_home / ".cursor" / "skills" / "agent-synapse"
    cursor_skill_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(shared_skill_dir, cursor_skill_link)

    preserved_skills: dict[str, Path] = {
        "opencode_unowned": iso_home / ".config" / "opencode" / "skills" / "agent-synapse" / "SKILL.md",
        "gemini_unowned": iso_home / ".gemini" / "skills" / "agent-synapse" / "SKILL.md",
        "windsurf_unowned": iso_home / ".codeium" / "windsurf" / "skills" / "agent-synapse" / "SKILL.md",
        "claude_custom": iso_home / ".claude" / "skills" / "agent-synapse" / "SKILL.md",
        "agy_legacy_bridge": iso_home / ".gemini" / "antigravity" / "skills" / "agent-orchestrator" / "SKILL.md",
        "shared_target": shared_skill_md,
    }
    for label, path in preserved_skills.items():
        if path != shared_skill_md:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# Simulated legacy skill: {label}\noriginal-content-r16\n", encoding="utf-8")

    skill_hashes = {label: _sha256_file(path) for label, path in preserved_skills.items()}
    protected_user_files = {
        "codex_auth": codex_auth,
        "syn_cfg": syn_cfg,
    }
    protected_user_hashes = {label: _sha256_file(path) for label, path in protected_user_files.items()}

    # 构造影子仓库：原样复制产品仓真实 install.sh，以隔离 build.sh 桩避免编译或触碰真机 /Applications，
    # 并以真实 python3 -m synapse.cli 驱动当前产品仓代码。
    shadow_repo = base_dir / "repo-shadow"
    (shadow_repo / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "install.sh", shadow_repo / "install.sh")

    build_version_file = base_dir / "build-version.txt"
    build_version_file.write_text("v1-initial", encoding="utf-8")

    stub_build = shadow_repo / "build.sh"
    stub_build.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        'DIR="$(cd "$(dirname "$0")" && pwd)"\n'
        'VER="$(cat "${SYNAPSE_STUB_BUILD_VER_FILE}")"\n'
        'mkdir -p "$DIR/dist/AgentSynapse.app/Contents/MacOS"\n'
        'cat > "$DIR/dist/AgentSynapse.app/Contents/MacOS/synapse-gui" <<EOF\n'
        "#!/bin/sh\n"
        'echo "stub-synapse-gui:${VER}"\n'
        "EOF\n"
        'chmod +x "$DIR/dist/AgentSynapse.app/Contents/MacOS/synapse-gui"\n'
        'printf "%s" "$VER" > "$DIR/dist/AgentSynapse.app/Contents/version.txt"\n',
        encoding="utf-8",
    )
    stub_build.chmod(0o755)

    stub_bin_synapse = shadow_repo / "bin" / "synapse"
    stub_bin_synapse.write_text(
        "#!/bin/sh\n"
        f'export PYTHONPATH="{REPO_ROOT}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
        f'exec "{sys.executable}" -B -m synapse.cli "$@"\n',
        encoding="utf-8",
    )
    stub_bin_synapse.chmod(0o755)

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(iso_home),
            "SYNAPSE_HOME": str(syn_home),
            "SYNAPSE_APP_DST": str(iso_app_dst),
            "SYNAPSE_LINK_DIR": str(iso_link_dir),
            "SYNAPSE_APP_DIRS": str(iso_apps),
            "SYNAPSE_HOST_BIN_DIRS": str(iso_bins),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_NOTIFICATION_SINK": str(notify_sink),
            "SYNAPSE_STUB_BUILD_VER_FILE": str(build_version_file),
            "OPENCODE_CONFIG": "",
            "PYTHONPATH": str(REPO_ROOT),
        }
    )

    return {
        "iso_home": iso_home,
        "syn_home": syn_home,
        "iso_app_dst": iso_app_dst,
        "iso_link_dir": iso_link_dir,
        "shadow_repo": shadow_repo,
        "build_version_file": build_version_file,
        "codex_cfg": codex_cfg,
        "opencode_cfg": opencode_cfg,
        "gemini_cfg": gemini_cfg,
        "windsurf_cfg": windsurf_cfg,
        "preserved_skills": preserved_skills,
        "skill_hashes": skill_hashes,
        "cursor_skill_link": cursor_skill_link,
        "shared_skill_dir": shared_skill_dir,
        "protected_user_files": protected_user_files,
        "protected_user_hashes": protected_user_hashes,
        "initial_skill_files": _find_all_skill_md_files(iso_home),
        "env": env,
    }


class TestR16SkillArchiveAndInstallSync(unittest.TestCase):
    def test_01_active_skill_removed_and_no_active_skill_md_in_repo(self) -> None:
        """产品仓不再存在活跃 `skill/SKILL.md` 及 `skill/` 目录，且全仓无任何名为 `SKILL.md` 的文件。"""
        self.assertFalse((REPO_ROOT / "skill" / "SKILL.md").exists(), "skill/SKILL.md must be removed")
        self.assertFalse((REPO_ROOT / "skill").exists(), "skill/ active directory must be removed")

        active_skill_files: list[str] = []
        skip_dirs = {".git", "dist", "__pycache__", ".pytest_cache"}
        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            for fn in filenames:
                if fn == "SKILL.md":
                    active_skill_files.append(str((Path(dirpath) / fn).relative_to(REPO_ROOT)))
        self.assertEqual(
            active_skill_files,
            [],
            f"Found discoverable SKILL.md files in repo: {active_skill_files}",
        )

    def test_02_archive_skill_byte_exact_sha256_and_git_history_match(self) -> None:
        """归档文件 `docs/archive/agent-synapse-skill.md` 与原 `skill/SKILL.md` 严格 100% 字节一致。"""
        archive_path = REPO_ROOT / "docs" / "archive" / "agent-synapse-skill.md"
        self.assertTrue(archive_path.is_file(), "docs/archive/agent-synapse-skill.md must exist")

        data = archive_path.read_bytes()
        self.assertEqual(len(data), EXPECTED_ARCHIVE_BYTES)
        self.assertEqual(len(data.decode("utf-8").splitlines()), EXPECTED_ARCHIVE_LINES)
        self.assertEqual(hashlib.sha256(data).hexdigest(), EXPECTED_ARCHIVE_SHA256)

        # 若仓库具备对应提交的 Git 历史，进一步校验与 git show 原始字节流完全一致
        git_check = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{EXPECTED_ARCHIVE_COMMIT}:skill/SKILL.md"],
            capture_output=True,
        )
        if git_check.returncode == 0:
            git_blob = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "show", f"{EXPECTED_ARCHIVE_COMMIT}:skill/SKILL.md"],
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(data, git_blob, "Archived file must match git history blob byte-for-byte")

    def test_03_archive_index_readme_warnings_metadata_and_restore_steps(self) -> None:
        """`docs/archive/README.md` 必须包含历史归档声明、过时示例警示、完整元数据与恢复步骤。"""
        index_path = REPO_ROOT / "docs" / "archive" / "README.md"
        self.assertTrue(index_path.is_file(), "docs/archive/README.md must exist")
        text = index_path.read_text(encoding="utf-8")

        for required in (
            "历史归档记录",
            "agent-synapse-skill.md",
            "skill/SKILL.md",
            EXPECTED_ARCHIVE_COMMIT,
            str(EXPECTED_ARCHIVE_BYTES),
            EXPECTED_ARCHIVE_SHA256,
            "synapse run",
            "--allow-flash",
            "unsent_prepared_task_not_dispatched_by_synapse",
            "shasum -a 256",
            f"git show {EXPECTED_ARCHIVE_COMMIT}:skill/SKILL.md",
            "cp docs/archive/agent-synapse-skill.md skill/SKILL.md",
        ):
            self.assertIn(required, text, f"docs/archive/README.md missing required token: {required}")

        self.assertIn("切勿", text)
        self.assertIn("不再", text)

    def test_04_install_script_docs_and_repo_zero_active_skill_distribution_refs(self) -> None:
        """核查 install.sh、文档、脚本及非归档源码不再指向活跃 `skill/SKILL.md` 分发或 `MCP + Skill` 旧文案。"""
        install_sh = REPO_ROOT / "install.sh"
        self.assertTrue(install_sh.is_file())
        self.assertTrue(bool(install_sh.stat().st_mode & stat.S_IXUSR), "install.sh must remain executable")

        syntax_res = subprocess.run(["bash", "-n", str(install_sh)], capture_output=True, text=True)
        self.assertEqual(syntax_res.returncode, 0, f"install.sh syntax error: {syntax_res.stderr}")

        install_text = install_sh.read_text(encoding="utf-8")
        for forbidden in ("MCP + Skill", "MCP+Skill", "SKILL.md", "--force-skill", "补齐", "清理已托管"):
            self.assertNotIn(forbidden, install_text, f"install.sh must not contain: {forbidden}")
        self.assertIn("仅 MCP", install_text)
        self.assertIn("integrate apply", install_text)
        self.assertIn("重载 MCP", install_text)

        # 检查所有非归档脚本不含指向活跃 skill/SKILL.md 的分发代码
        script_files = [
            REPO_ROOT / "install.sh",
            REPO_ROOT / "build.sh",
            REPO_ROOT / "bin" / "synapse",
            REPO_ROOT / "scripts" / "run_e2e.sh",
            REPO_ROOT / "scripts" / "setup-local-cert.sh",
        ]
        for sf in script_files:
            content = sf.read_text(encoding="utf-8")
            self.assertNotRegex(
                content,
                r"skill/SKILL\.md|MCP\s*\+\s*Skill|--force-skill",
                f"Active skill distribution reference found in {sf.relative_to(REPO_ROOT)}",
            )

        # 检查 README.md 仅保留已约定的归档入口契约与禁止旧 MCP+Skill 分发引导（不把排版/文案措辞当功能回归）
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for forbidden in ("MCP + Skill", "MCP+Skill", "--force-skill"):
            self.assertNotIn(forbidden, readme_text, f"README.md still has outdated distribution guidance: {forbidden}")
        for required in ("docs/archive/agent-synapse-skill.md", "docs/archive/README.md"):
            self.assertIn(required, readme_text, f"README.md missing archive link: {required}")

        # 检查非归档运行时源码不包含任何活跃 skill/SKILL.md 源路径引用
        active_source_pat = re.compile(r'skill/SKILL\.md|["\']skill["\']\s*/\s*["\']SKILL\.md["\']')
        for py_file in sorted((REPO_ROOT / "synapse").glob("*.py")):
            if py_file.name == "integrate.py":
                continue
            self.assertIsNone(
                active_source_pat.search(py_file.read_text(encoding="utf-8")),
                f"Unexpected active skill source reference in {py_file.relative_to(REPO_ROOT)}",
            )
        for swift_file in sorted((REPO_ROOT / "native" / "Sources").glob("*.swift")):
            self.assertIsNone(
                active_source_pat.search(swift_file.read_text(encoding="utf-8")),
                f"Unexpected active skill source reference in {swift_file.relative_to(REPO_ROOT)}",
            )

    def test_05_install_sh_isolated_fresh_integrate_upgrade_idempotent_and_preserve_skills(self) -> None:
        """在隔离临时 HOME 中实跑真实 install.sh：首次安装、--integrate、二次幂等、升级重跑均零写 Skill 且完整保留既有文件。"""
        with tempfile.TemporaryDirectory(prefix="synapse-r16-install-") as td:
            fx = _create_isolated_host_environment(Path(td))
            env = fx["env"]
            shadow_repo: Path = fx["shadow_repo"]
            iso_home: Path = fx["iso_home"]
            iso_app_dst: Path = fx["iso_app_dst"]
            iso_link_dir: Path = fx["iso_link_dir"]
            codex_cfg: Path = fx["codex_cfg"]
            opencode_cfg: Path = fx["opencode_cfg"]
            gemini_cfg: Path = fx["gemini_cfg"]
            windsurf_cfg: Path = fx["windsurf_cfg"]
            preserved_skills: dict[str, Path] = fx["preserved_skills"]
            skill_hashes: dict[str, str] = fx["skill_hashes"]
            protected_user_files: dict[str, Path] = fx["protected_user_files"]
            protected_user_hashes: dict[str, str] = fx["protected_user_hashes"]
            initial_skill_files: set[str] = fx["initial_skill_files"]

            def assert_skills_and_user_files_untouched(stage: str) -> None:
                self.assertEqual(
                    _find_all_skill_md_files(iso_home),
                    initial_skill_files,
                    f"[{stage}] SKILL.md set changed unexpectedly",
                )
                for label, spath in preserved_skills.items():
                    self.assertTrue(spath.is_file(), f"[{stage}] Preserved skill missing: {label}")
                    self.assertEqual(
                        _sha256_file(spath),
                        skill_hashes[label],
                        f"[{stage}] Preserved skill modified: {label}",
                    )
                cursor_link: Path = fx["cursor_skill_link"]
                self.assertTrue(cursor_link.is_symlink(), f"[{stage}] Cursor symlink skill must remain symlink")
                self.assertEqual(
                    Path(os.readlink(cursor_link)),
                    fx["shared_skill_dir"],
                    f"[{stage}] Cursor symlink target changed",
                )
                # 未预埋 Skill 的已装宿主 codex 绝不得被创建新 Skill
                self.assertFalse(
                    (iso_home / ".codex" / "skills" / "agent-synapse").exists(),
                    f"[{stage}] Must not create new codex skill directory",
                )
                for label, upath in protected_user_files.items():
                    self.assertEqual(
                        _sha256_file(upath),
                        protected_user_hashes[label],
                        f"[{stage}] Protected user file modified: {label}",
                    )

            # 1) 首次默认安装（不带 --integrate）
            r1 = subprocess.run(
                ["bash", str(shadow_repo / "install.sh")],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, f"install.sh failed:\nSTDOUT:\n{r1.stdout}\nSTDERR:\n{r1.stderr}")
            self.assertNotIn("MCP + Skill", r1.stdout)
            self.assertIn("synapse integrate apply", r1.stdout)
            self.assertTrue((iso_app_dst / "Contents" / "MacOS" / "synapse-gui").is_file())
            self.assertEqual((iso_app_dst / "Contents" / "version.txt").read_text(encoding="utf-8"), "v1-initial")
            self.assertTrue((iso_link_dir / "synapse").is_symlink())
            self.assertTrue((iso_link_dir / "synapse-gui").is_symlink())
            assert_skills_and_user_files_untouched("fresh_without_integrate")

            # 2) 首次带 --integrate 安装（仅 MCP 接入）
            r2 = subprocess.run(
                ["bash", str(shadow_repo / "install.sh"), "--integrate"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                r2.returncode,
                0,
                f"install.sh --integrate failed:\nSTDOUT:\n{r2.stdout}\nSTDERR:\n{r2.stderr}",
            )
            self.assertNotIn("MCP + Skill", r2.stdout)
            self.assertIn("仅 MCP", r2.stdout)
            assert_skills_and_user_files_untouched("first_integrate")

            # 校验 4 家已装宿主均已接入 MCP 且原有邻居/注释/字段完整保留
            codex_after_1 = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("# user top comment preserved", codex_after_1)
            self.assertIn("[mcp_servers.neighbor_tool]", codex_after_1)
            self.assertIn("[mcp_servers.agent-synapse]", codex_after_1)

            opencode_after_1 = json.loads(opencode_cfg.read_text(encoding="utf-8"))
            self.assertEqual(opencode_after_1.get("$schema"), "https://opencode.ai/config.json")
            self.assertIn("neighbor-local", opencode_after_1.get("mcp", {}))
            self.assertIn("agent-synapse", opencode_after_1.get("mcp", {}))

            gemini_after_1 = json.loads(gemini_cfg.read_text(encoding="utf-8"))
            self.assertEqual(gemini_after_1["security"]["auth"]["selectedType"], "oauth-personal")
            self.assertIn("neighbor-gemini", gemini_after_1["mcpServers"])
            self.assertIn("agent-synapse", gemini_after_1["mcpServers"])

            windsurf_after_1 = json.loads(windsurf_cfg.read_text(encoding="utf-8"))
            self.assertIn("neighbor-ws", windsurf_after_1["mcpServers"])
            self.assertIn("agent-synapse", windsurf_after_1["mcpServers"])

            mcp_snapshot_1 = {
                "codex": codex_cfg.read_bytes(),
                "opencode": opencode_cfg.read_bytes(),
                "gemini": gemini_cfg.read_bytes(),
                "windsurf": windsurf_cfg.read_bytes(),
            }

            # 3) 二次运行 install.sh --integrate（严格幂等）
            r3 = subprocess.run(
                ["bash", str(shadow_repo / "install.sh"), "--integrate"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                r3.returncode,
                0,
                f"second install.sh --integrate failed:\nSTDOUT:\n{r3.stdout}\nSTDERR:\n{r3.stderr}",
            )
            assert_skills_and_user_files_untouched("second_integrate_idempotent")
            self.assertEqual(codex_cfg.read_bytes(), mcp_snapshot_1["codex"], "codex config must be idempotent")
            self.assertEqual(opencode_cfg.read_bytes(), mcp_snapshot_1["opencode"], "opencode config must be idempotent")
            self.assertEqual(gemini_cfg.read_bytes(), mcp_snapshot_1["gemini"], "gemini config must be idempotent")
            self.assertEqual(windsurf_cfg.read_bytes(), mcp_snapshot_1["windsurf"], "windsurf config must be idempotent")

            # 4) 模拟升级重跑（新构建版本替换 App 包，MCP 保持完整、零写回 Skill）
            fx["build_version_file"].write_text("v2-upgraded", encoding="utf-8")
            r4 = subprocess.run(
                ["bash", str(shadow_repo / "install.sh"), "--integrate"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                r4.returncode,
                0,
                f"upgrade install.sh --integrate failed:\nSTDOUT:\n{r4.stdout}\nSTDERR:\n{r4.stderr}",
            )
            self.assertEqual((iso_app_dst / "Contents" / "version.txt").read_text(encoding="utf-8"), "v2-upgraded")
            assert_skills_and_user_files_untouched("upgrade_rerun")
            self.assertEqual(codex_cfg.read_bytes(), mcp_snapshot_1["codex"])
            self.assertEqual(opencode_cfg.read_bytes(), mcp_snapshot_1["opencode"])
            self.assertEqual(gemini_cfg.read_bytes(), mcp_snapshot_1["gemini"])
            self.assertEqual(windsurf_cfg.read_bytes(), mcp_snapshot_1["windsurf"])

    def test_06_default_integrate_apply_writes_zero_skills_and_preserves_existing(self) -> None:
        """在移除活跃 `skill/SKILL.md` 后，直接执行默认 `synapse integrate apply` 也不写入或改动任何 Skill。"""
        with tempfile.TemporaryDirectory(prefix="synapse-r16-default-apply-") as td:
            fx = _create_isolated_host_environment(Path(td))
            env = fx["env"]
            iso_home: Path = fx["iso_home"]
            preserved_skills: dict[str, Path] = fx["preserved_skills"]
            skill_hashes: dict[str, str] = fx["skill_hashes"]
            initial_skill_files: set[str] = fx["initial_skill_files"]

            res = subprocess.run(
                [sys.executable, "-B", "-m", "synapse.cli", "integrate", "apply"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"synapse integrate apply failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
            )
            payload = json.loads(res.stdout)
            self.assertIn("results", payload)

            # MCP 正常写入，且零新建/修改/删除任何 SKILL.md
            self.assertIn("[mcp_servers.agent-synapse]", fx["codex_cfg"].read_text(encoding="utf-8"))
            self.assertEqual(_find_all_skill_md_files(iso_home), initial_skill_files)
            for label, spath in preserved_skills.items():
                self.assertEqual(_sha256_file(spath), skill_hashes[label], f"Skill mutated on default apply: {label}")
            self.assertFalse((iso_home / ".codex" / "skills" / "agent-synapse").exists())


if __name__ == "__main__":
    unittest.main()
