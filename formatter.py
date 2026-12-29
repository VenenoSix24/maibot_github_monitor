"""QQ 群纯文本消息排版、时间格式化与 Markdown 清洗。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

try:
    from .config import PLUGIN_VERSION
    from .github_client import CommitInfo, ReleaseInfo
except ImportError:  # pragma: no cover
    from config import PLUGIN_VERSION
    from github_client import CommitInfo, ReleaseInfo

CN_TZ = timezone(timedelta(hours=8))
DIVIDER = "━━━━━━━━━━━━━━"


def format_iso_time(raw_iso: str) -> str:
    """将 ISO 8601 时间转换为 UTC+8 可读格式。"""
    text = raw_iso.strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M (UTC+8)")
    except ValueError:
        return text


def format_unix_time(ts: int | float | None) -> str:
    """将 Unix 时间戳转换为 UTC+8 可读格式。"""
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=CN_TZ).strftime("%Y-%m-%d %H:%M (UTC+8)")
    except (ValueError, OSError):
        return ""


def parse_iso_timestamp(raw_iso: str) -> float:
    """将 ISO 8601 时间解析为 UTC Unix 时间戳用于事件先后排序，解析失败返回 0.0。"""
    text = (raw_iso or "").strip()
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def markdown_to_plain_text(md_text: str, max_length: int = 600) -> str:
    """移除 Release 正文中的 Markdown / HTML 标记并按最大长度截断。"""
    if not md_text:
        return ""

    text = md_text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(
        r"</?(?:details|summary|div|span|p|sub|sup|b|i|strong|em|code|a|img)[^>]*>",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"^```[^\n]*\n?", "", text, flags=re.MULTILINE)
    text = re.sub(r"^```\s*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", lambda m: f"[图片:{m.group(1)}]" if m.group(1) else "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"~~(.+?)~~", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", text)

    cleaned_lines: list[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        if re.fullmatch(r"[-*_]{3,}", line):
            continue
        heading = re.match(r"^#{1,6}\s+(.+?)\s*#*$", line)
        if heading:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            cleaned_lines.append(f"【{heading.group(1).strip()}】")
            continue
        line = re.sub(r"^>\s?", "", line)
        line = re.sub(r"^[-*+]\s+", "• ", line)
        line = re.sub(r"\s+in\s+https://github\.com/[^/\s]+/[^/\s]+/pull/(\d+)", r" (#\1)", line)
        cleaned_lines.append(line)

    result = "\n".join(cleaned_lines).strip()
    if len(result) <= max_length:
        return result

    clipped = result[:max_length]
    last_nl = clipped.rfind("\n")
    if last_nl >= max_length // 2:
        clipped = clipped[:last_nl]
    return f"{clipped.rstrip()}\n……（内容较长，完整日志请点击下方链接查看）"


def format_release_message(
    release: ReleaseInfo,
    *,
    max_body_length: int = 600,
    title: str = "🚀 GitHub 新版本发布",
) -> str:
    """渲染 Release / Pre-release 群通知纯文本。"""
    version_type = "预发布" if release.prerelease else "正式版"
    lines = [
        title,
        DIVIDER,
        f"仓库：{release.repo}",
        f"版本：{release.tag_name}（{version_type}）",
    ]
    if release.name and release.name != release.tag_name:
        lines.append(f"标题：{release.name}")
    formatted_time = format_iso_time(release.published_at)
    if formatted_time:
        lines.append(f"时间：{formatted_time}")
    if release.assets:
        lines.append(f"附件：{len(release.assets)} 个文件")

    plain_body = markdown_to_plain_text(release.body, max_length=max_body_length)
    if plain_body:
        lines.append(DIVIDER)
        if not plain_body.startswith("【"):
            lines.append("【更新内容】")
        lines.append(plain_body)

    lines.extend(["", "🔗 查看详情：", release.html_url])
    return "\n".join(lines)


def format_commits_message(
    repo: str,
    branch: str,
    commits: list[CommitInfo],
    *,
    title: str = "📌 GitHub 新提交推送",
) -> str:
    """渲染单条或多条 Commit 群通知纯文本。"""
    repo_label = f"{repo} ({branch})" if branch else repo
    lines = [
        title,
        DIVIDER,
        f"仓库：{repo_label}",
    ]
    if len(commits) == 1:
        c = commits[0]
        lines.extend([f"提交：{c.short_sha}", f"作者：{c.author}"])
        formatted_time = format_iso_time(c.date)
        if formatted_time:
            lines.append(f"时间：{formatted_time}")
        lines.extend([DIVIDER, f"内容：{c.message}", "", "🔗 查看提交：", c.html_url])
        return "\n".join(lines)

    lines.extend([f"数量：{len(commits)} 条提交", DIVIDER])
    for idx, c in enumerate(commits, start=1):
        formatted_time = format_iso_time(c.date)
        lines.append(f"{idx}. [{c.short_sha}] {c.message}")
        lines.append(f"   作者：{c.author}")
        if formatted_time:
            lines.append(f"   时间：{formatted_time}")
        if idx < len(commits):
            lines.append("")
    lines.extend(["", "🔗 最新提交：", commits[0].html_url])
    return "\n".join(lines)


def format_help_message() -> str:
    """渲染 /gh help 指令帮助文案。"""
    return "\n".join(
        [
            f"📖 GitHub 监控指令帮助 (v{PLUGIN_VERSION})",
            DIVIDER,
            "【仓库与版本查询】",
            "• /gh list — 查看已监控仓库与编号",
            "• /gh add [pre|release] <仓库|链接> [规则] — 添加监控",
            "• /gh del <编号|词|仓库> — 移除监控并清理规则",
            "• /gh release [编号|词] — 查最新正式版",
            "• /gh pre [编号|词] — 查最新 Pre-release",
            "• /gh commit [编号|词] [条数] — 查最新提交",
            "• /gh sum [pre|commit] <仓库> — AI 锐评最新更新",
            "• /gh check [编号|词] — 手动检查更新",
            "",
            "【附件与群文件】",
            "• /gh files [pre] <仓库> — 看附件列表",
            "• /gh dl [pre] <仓库> <编号> — 上传群文件(支持 1,2)",
            "• /gh rule — 查看自动上传规则",
            "• /gh rule [pre|release] <仓库> <规则> — 绑定规则",
            "• /gh rule del <仓库> — 删除快捷规则",
            "• /gh folders — 查看当前群文件夹名称与 ID",
            "",
            "【自检与帮助】",
            "• /gh doctor — 自检状态、推送目标与配额",
            "• /gh help 或 /gh h — 显示本帮助",
        ]
    )
