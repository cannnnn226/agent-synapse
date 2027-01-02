"""本地低成本、脱敏的任务工作摘要提取器（绝不外发、不存完整对话、不保留凭据与路径）。"""
from __future__ import annotations

import re
from typing import Optional

_SYNAPSE_MARKER_RE = re.compile(r"\[synapse:[0-9a-fA-F]{16,64}\]\s*")
_USER_REQ_TAG_RE = re.compile(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|SYSTEM_MESSAGE)[^>]*>", re.I)
_MD_LINK_RE = re.compile(r"\[([^\]]{1,80})\]\((?:file|https?)://[^)]+\)")
_URL_RE = re.compile(r"\b(?:https?|file)://[^\s<>\"'）)】]+", re.I)

# 敏感凭据与隐私脱敏（命中段连同前置标签一并剔除，避免密钥/密码/令牌/邮箱/手机号进入摘要或磁盘）
_SENSITIVE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+PRIVATE KEY-----"),
    re.compile(r"\b(?:FS|AWS|OPENAI|ANTHROPIC|GEMINI|GITHUB)_[A-Z0-9_]+\s*=\s*[^\s,;，；]+"),
    re.compile(
        r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd|pwd|token|secret)\s*[:=]\s*['\"]?[^\s,;，；'\"）)】]{4,}['\"]?",
        re.I,
    ),
    re.compile(r"(?:使用\s*)?\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b", re.I),
    re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghu|ghs|ghr|glpat|xox[baprs]|apik)[-_]?[A-Za-z0-9_:-]{12,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # 邮箱后紧接中文时 \b 不生效，改用显式 ASCII 负向前瞻/后顾
    re.compile(
        r"(?:账号|邮箱|email)?\s*[:：]?\s*(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])",
        re.I,
    ),
    # 覆盖北美/国际电话（含国家码、括号、连字符、空格）与中国大陆手机号，不误伤版本号（v2.5.1）和日期（2026-12-30）
    re.compile(
        r"(?:手机|手机号|电话|tel|phone)?\s*[:：]?\s*(?:"
        r"(?<!\d)\+\d{1,3}[\s.-]?(?:\(\d{2,4}\)[\s.-]?\d{3,4}[\s.-]?\d{4}|\d{2,4}[\s.-]\d{3,4}[\s.-]\d{4}|1[3-9]\d[\s.-]?\d{4}[\s.-]?\d{4})(?!\d)"
        r"|(?<!\d)\(\d{3}\)[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"
        r"|(?<!\d)\d{3}[\s.-]\d{3}[\s.-]\d{4}(?!\d)"
        r"|(?<!\d)1[3-9]\d{9}(?!\d)"
        r")",
        re.I,
    ),
)

# 临时截图、剪贴板路径与各类本地绝对/相对文件路径
_TEMP_MEDIA_RE = re.compile(
    r"(?:/private)?(?:/var/folders|/tmp)/[^\s,，。；;）)】]+|\bcodex-clipboard-[^\s,，。；;）)】]+|\bmedia_\d+_[0-9a-f]+\.[a-z0-9]+\b",
    re.I,
)
# 保留形如 tmp/.../r5/task.md 中的短轮次标识（仅提取轮次号，绝不保留路径）
_ROUND_DOC_PATH_RE = re.compile(
    r"(?:(?:[A-Za-z0-9._-]+/)+)(r\d+[a-z]?)(?:/([a-z0-9_-]+))?/(?:task|last)\.md\b",
    re.I,
)
_FILE_PATH_RE = re.compile(
    r"(?:~|/Users|/Applications|/System|/Library|/opt|/usr|/etc|/var|/tmp)/[^\s,，。；;）)】]+|"
    r"(?<![A-Za-z0-9._/-])(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.[A-Za-z0-9]{1,10}(?![A-Za-z0-9._-])|"
    r"\b(?:tmp|docs|tests|synapse|native|scripts|skills|knowledge|workbench)/[^\s,，。；;）)】]+",
)
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_LONG_HEX_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{16,64}(?![0-9a-fA-F])")
_SHORT_DISPATCH_ID_RE = re.compile(r"(?:原任务|原派单|派单|任务)\s*#?[0-9a-fA-F]{8}(?![0-9a-fA-F])(?:继续)?[。，,\s]*")
_PID_RE = re.compile(r"[（(]\s*PID\s*\d+[^）)]*[）)]|\bPID\s*\d+\b", re.I)
_BRANCH_COMMIT_RE = re.compile(r"\b(?:main|master|HEAD)@[0-9a-f]{6,12}\b", re.I)
_EMPTY_PAREN_RE = re.compile(r"[（(]\s*[，,、；;：:\s]*[）)]")

# 无意义派单套话与尾注
_BOILERPLATE_SUBS = (
    re.compile(r"^\s*【\s*(?:Synapse\s*派单|Synapse\s*全量回归派单|Synapse\s*回传)\s*】\s*", re.I),
    re.compile(r"^\s*用户指定由本会话"),
    re.compile(r"(?:[，,。；;\s]+)?(?:请现在完整读取并|请立即|立即|最后|再)?(?:读取并)?执行\s+R\d+[A-Z]?(?:\([a-z0-9_-]+\))?(?=[，,。；;\s]|$)", re.I),
    re.compile(r"(?:[，,。；;\s]+)?(?:只在最后回复|仅在本会话回复[^，。；;]*|不要切窗|全程不切窗|不提交推送|不提交、不推送[^，。；;]*|不安装重启|不改全局配置|Do not run commands\.?)", re.I),
    re.compile(r"^\s*(?:Reply with exactly:|请仅回复[:：])\s*", re.I),
)

_EMPTY_ONLY_WORDS = {"执行", "继续", "完成", "任务", "派单", "消息", "测试", "请执行", "立即执行", "接手"}


_SENTENCE_SPLIT_RE = re.compile(r"(?:[。！？!?；;\n]+|\.(?:\s+|$))")


def _replace_round_path(m: re.Match[str]) -> str:
    rnd = m.group(1).upper()
    sub = (m.group(2) or "").strip()
    if sub and sub.lower() not in {"report", "review"}:
        return f"{rnd}({sub})"
    return rnd


def _clean_text(raw: str, *, session_title: Optional[str] = None, preserve_newlines: bool = False) -> str:
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _SYNAPSE_MARKER_RE.sub("", text)
    text = _USER_REQ_TAG_RE.sub("", text)
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if lines and lines[0].lower().startswith("# files mentioned by the user"):
        lines = [ln for ln in lines[1:] if not ln.startswith("```")]
    text = ("\n" if preserve_newlines else " ").join(lines)

    for pat in _SENSITIVE_PATTERNS:
        text = pat.sub("", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _URL_RE.sub("", text)
    text = _TEMP_MEDIA_RE.sub("", text)
    text = _ROUND_DOC_PATH_RE.sub(_replace_round_path, text)
    text = _FILE_PATH_RE.sub("", text)
    text = _UUID_RE.sub("", text)
    text = _LONG_HEX_RE.sub("", text)
    text = _SHORT_DISPATCH_ID_RE.sub("", text)
    text = _PID_RE.sub("", text)
    text = _BRANCH_COMMIT_RE.sub("", text)
    text = re.sub(r"`+", "", text)
    text = re.sub(r"^\s*#+\s*", "", text, flags=re.M if preserve_newlines else 0)

    # 先清理套话；若去掉“执行 R5”后剩余过短（<12字），保留该轮次动宾以区分近似任务
    candidate = text
    for idx, pat in enumerate(_BOILERPLATE_SUBS):
        nxt = pat.sub("", candidate).strip(" \t\n，,。；;：:·-")
        min_keep = 12 if idx == 2 else 1
        if len(nxt) >= min_keep and re.search(r"[\u4e00-\u9fffA-Za-z]", nxt) and nxt not in _EMPTY_ONLY_WORDS:
            candidate = nxt
    text = candidate

    # 去掉与当前会话名重复的词（兼容空格差异，如 AgentSynapse vs Agent Synapse）
    if session_title:
        st = re.sub(r"\s+", "", session_title.strip())
        if len(st) >= 3:
            spaced = r"\s*".join(re.escape(ch) for ch in st)
            candidate_no_sess = re.sub(spaced, "", text, flags=re.I).strip(" \t\n，,。；;：:·-")
            if candidate_no_sess and candidate_no_sess not in _EMPTY_ONLY_WORDS:
                text = candidate_no_sess

    # 清理脱敏后残留的空括号与孤立标点
    text = _EMPTY_PAREN_RE.sub("", text)
    if preserve_newlines:
        cleaned_lines: list[str] = []
        for ln in text.split("\n"):
            ln = re.sub(r"[ \t]+", " ", ln).strip()
            ln = re.sub(r"^[，,。；;：:·\-—\s]+", "", ln)
            ln = re.sub(r"[，,；;：:·\-—\s]+$", "", ln)
            ln = re.sub(r"([，,。；;])\s*([，,。；;])+", r"\1", ln)
            ln = re.sub(r"\s+([，,。；;：:])", r"\1", ln)
            ln = ln.strip(" ，,。；;：:·-")
            if ln:
                cleaned_lines.append(ln)
        return "\n".join(cleaned_lines)

    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^[，,。；;：:·\-—\s]+", "", text)
    text = re.sub(r"[，,；;：:·\-—\s]+$", "", text)
    text = re.sub(r"([，,。；;])\s*([，,。；;])+", r"\1", text)
    text = re.sub(r"\s+([，,。；;：:])", r"\1", text)
    return text.strip(" ，,。；;：:·-")


def _pick_concise_clause(cleaned: str, max_len: int) -> str:
    parts = [p.strip(" \t\n，,。；;：:-") for p in _SENTENCE_SPLIT_RE.split(cleaned) if p.strip(" \t\n，,。；;：:-")]
    if not parts:
        flat = re.sub(r"\s+", " ", cleaned).strip(" ，,。；;：:-")
        return flat[: max_len - 1].rstrip(" ，,。；;：:-") + "…" if len(flat) > max_len else flat
    # 跳过纯自我介绍/背景句，优先选取带明确动作的目标句（如“请核对…”“修复…”）
    action_idx = 0
    if len(parts) > 1 and (len(parts[0]) <= 6 or parts[0].startswith("我是")):
        for i, seg in enumerate(parts):
            if seg.startswith(("请", "修复", "核对", "补齐", "实现", "检查", "验证", "整理", "重构", "执行", "给")):
                action_idx = i
                break
    chosen = parts[action_idx].lstrip("请") if parts[action_idx].startswith("请") and len(parts[action_idx]) > 4 else parts[action_idx]
    # 两行短动作常在「并修复…」处断行，保留同一任务的第二个动作，忽略独立背景句。
    can_merge_next = (
        action_idx + 1 < len(parts)
        and (len(chosen) < 6 or (len(chosen) < 10 and action_idx + 2 < len(parts))
             or (len(chosen) <= 16 and len(parts[action_idx + 1]) <= 16
                 and parts[action_idx + 1].startswith(("并修复", "并补齐", "并检查", "并验证", "并核对", "并更新", "并确认"))))
    )
    if can_merge_next:
        merged = f"{chosen}：{parts[action_idx + 1]}"
        chosen = merged if len(merged) <= max_len + 4 else chosen
    if len(chosen) > max_len:
        return chosen[: max_len - 1].rstrip(" ，,。；;：:-") + "…"
    return chosen


def extract_work_summary(
    raw_text: Optional[str],
    *,
    explicit_title: Optional[str] = None,
    session_title: Optional[str] = None,
    max_display: int = 38,
    max_full: int = 120,
) -> tuple[Optional[str], Optional[str]]:
    """提取脱敏单行工作摘要，返回 (short_display, full_safe_summary)。无有效内容时返回 (None, None)。"""
    has_explicit = bool(explicit_title and explicit_title.strip())
    source = explicit_title if has_explicit else (raw_text or "")
    cleaned = _clean_text(source, session_title=session_title, preserve_newlines=not has_explicit)
    if not cleaned or cleaned in _EMPTY_ONLY_WORDS:
        return None, None
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", cleaned):
        return None, None
    if has_explicit:
        full = cleaned[:max_full].rstrip(" ，,；;：:-")
        if len(cleaned) > max_full:
            full += "…"
    else:
        # 自动摘要绝不把完整多句正文原样落盘到 summaryFull，仅截取核心工作要点
        auto_full_cap = min(max_full, 80)
        full = _pick_concise_clause(cleaned, auto_full_cap)
        if not full or full in _EMPTY_ONLY_WORDS:
            return None, None
    display = _pick_concise_clause(full, max_display)
    if not display or display in _EMPTY_ONLY_WORDS:
        return None, None
    return display, full
