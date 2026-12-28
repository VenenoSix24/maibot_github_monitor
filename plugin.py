"""MaiBot GitHub Release & Commit 监控插件 (v1.8.0)。

定时检测指定 GitHub 仓库的正式版 Release、Pre-release（支持 nightly 滚动标签）与 Commit 更新，
支持合并群文件上传提示、/gh help 指令帮助、/gh rule 快捷规则、版本号后缀补全、
严格白名单用户权限与 /gh doctor 自检。
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Literal
import urllib.error
import urllib.parse
import urllib.request

import pydantic
from maibot_sdk import (
    CONFIG_RELOAD_SCOPE_SELF,
    Command,
    Field,
    MaiBotPlugin,
    PluginConfigBase,
)

try:
    from .assets import (
        ReleaseAsset,
        build_upload_filename,
        format_file_size,
        is_generic_tag,
        match_auto_upload_assets,
    )
except ImportError:  # pragma: no cover
    from assets import (
        ReleaseAsset,
        build_upload_filename,
        format_file_size,
        is_generic_tag,
        match_auto_upload_assets,
    )

PLUGIN_VERSION = "1.8.0"
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9._/-]+$")
GITHUB_API_BASE = "https://api.github.com"
STATE_FILENAME = "github_monitor_state.json"
DYNAMIC_RULES_FILENAME = "auto_upload_rules.json"
CN_TZ = timezone(timedelta(hours=8))
DIVIDER = "━━━━━━━━━━━━━━"


def _coerce_str_list(value: Any) -> Any:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[\r\n,，]+", value) if part.strip()]
    if isinstance(value, int):
        return [str(value)]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if item is not None and str(item).strip()]
    return value


def _before_list_validator(*field_names: str):
    fv = getattr(pydantic, "field_validator", None)
    if fv is not None:
        return fv(*field_names, mode="before")
    return pydantic.validator(*field_names, pre=True, allow_reuse=True)


# ---------------------------------------------------------------------------
# 1. 配置模型（自动生成 config.toml 与 WebUI 配置表单）
# ---------------------------------------------------------------------------


class PluginSection(PluginConfigBase):
    """插件基础设置。"""

    __ui_label__ = "插件设置"
    __ui_order__ = 1

    config_version: str = Field(default="1.8.0", description="配置版本")
    enabled: bool = Field(
        default=True,
        description="是否启用 GitHub 监控",
        json_schema_extra={"label": "启用插件"},
    )


class GitHubSection(PluginConfigBase):
    """GitHub 监控配置。"""

    __ui_label__ = "GitHub 监控设置"
    __ui_order__ = 2

    repos: list[str] = Field(
        default_factory=lambda: ["Mai-with-u/MaiBot"],
        description="要监控的仓库列表，支持 owner/repo 或 owner/repo@branch（指定 Commit 分支）",
        json_schema_extra={"label": "监控仓库列表", "placeholder": "Mai-with-u/MaiBot"},
    )
    monitor_releases: bool = Field(
        default=True,
        description="是否监控正式版 Release 更新（仅检测到新版本时推送）",
        json_schema_extra={"label": "监控正式版 Release"},
    )
    monitor_prereleases: bool = Field(
        default=False,
        description="是否独立监控 Pre-release 预发布更新（支持 nightly 等滚动标签）",
        json_schema_extra={"label": "监控 Pre-release"},
    )
    monitor_commits: bool = Field(
        default=True,
        description="是否监控 Commit 提交更新（仅检测到新提交时推送）",
        json_schema_extra={"label": "监控 Commit"},
    )
    token: str = Field(
        default="",
        description="可选 GitHub Token（留空 60 次/小时，填写可提升至 5000 次/小时）",
        json_schema_extra={"label": "GitHub Token", "placeholder": "ghp_...（可选）"},
    )
    check_interval_seconds: int = Field(
        default=300,
        ge=60,
        description="轮询检查间隔（秒），最低 60 秒（无更新时不会推送）",
        json_schema_extra={"label": "检查间隔（秒）", "step": 60},
    )
    request_timeout_seconds: int = Field(
        default=15,
        ge=5,
        le=60,
        description="GitHub API 请求超时时间（秒）",
        json_schema_extra={"label": "请求超时（秒）"},
    )
    notify_on_first_run: bool = Field(
        default=False,
        description="首次记录某个新仓库时是否立即推送当前最新版本/提交（强烈建议关闭以免新增仓库时刷屏）",
        json_schema_extra={"label": "首次初始化时推送"},
    )
    max_body_length: int = Field(
        default=600,
        ge=100,
        le=3000,
        description="Release 更新日志正文最大字符数，超出部分自动截断",
        json_schema_extra={"label": "Release 摘要最大长度"},
    )
    max_commits_per_push: int = Field(
        default=5,
        ge=1,
        le=20,
        description="单次推送或查询最多展示的 Commit 条数",
        json_schema_extra={"label": "单次最多展示 Commit 数"},
    )

    @_before_list_validator("repos")
    @classmethod
    def _norm_repos(cls, v: Any) -> Any:
        return _coerce_str_list(v)


class NotifySection(PluginConfigBase):
    """QQ 群与聊天流推送配置。"""

    __ui_label__ = "消息推送设置"
    __ui_order__ = 3

    stream_ids: list[str] = Field(
        default_factory=list,
        description="通过 WebUI 选择接收定时推送的聊天流（若直接填纯数字群号也会自动解析）",
        json_schema_extra={"label": "推送聊天流", "x-widget": "chat-stream"},
    )
    qq_group_ids: list[str] = Field(
        default_factory=list,
        description="直接填写接收定时推送的 QQ 群号列表（例如 123456789）",
        json_schema_extra={"label": "推送 QQ 群号", "placeholder": "123456789"},
    )
    message_send_interval_seconds: float = Field(
        default=1.5,
        ge=0.0,
        le=30.0,
        description="连续发送多条推送消息以及发完版本通知后上传文件前的间隔时间（秒），避免 QQ 群消息乱序",
        json_schema_extra={"label": "消息发送间隔（秒）", "step": 0.5},
    )

    @_before_list_validator("stream_ids", "qq_group_ids")
    @classmethod
    def _norm_notify_lists(cls, v: Any) -> Any:
        return _coerce_str_list(v)


class UploadSection(PluginConfigBase):
    """Release 附件下载与 QQ 群文件上传配置。"""

    __ui_label__ = "群文件上传设置"
    __ui_order__ = 4

    auto_upload_enabled: bool = Field(
        default=False,
        description="检测到新 Release / Pre-release 时，是否按规则自动上传匹配附件到群文件",
        json_schema_extra={"label": "启用自动上传群文件"},
    )
    notify_uploading: bool = Field(
        default=False,
        description="上传群文件前是否发送「⬇️ 正在上传群文件」提示（默认关闭；上传失败时始终会提示）",
        json_schema_extra={"label": "发送正在上传提示"},
    )
    auto_upload_scope: Literal["release", "prerelease", "both"] = Field(
        default="both",
        description="规则未指定 @release/@pre 时的默认生效范围",
        json_schema_extra={"label": "默认自动上传范围"},
    )
    auto_upload_rules: list[str] = Field(
        default_factory=list,
        description="支持直接写通配符（如 *.ipa）对全部仓库生效，或写 仓库名 => *.dmg, *.exe；也可在群里发 /gh rule iloader *.dmg *.exe 绑定",
        json_schema_extra={"label": "自动上传筛选规则", "placeholder": "iloader => *.dmg, *.exe"},
    )
    exclude_junk_files: bool = Field(
        default=True,
        description="自动排除常见校验与符号文件（.sha256/.md5/.sig/.blockmap/.pdb/checksums 等）",
        json_schema_extra={"label": "自动排除校验/符号文件"},
    )
    max_file_size_mb: int = Field(
        default=100,
        ge=0,
        le=4096,
        description="单文件体积上限（MB），填 0 表示不限制体积（大文件建议使用 url 或 shared_dir 模式）",
        json_schema_extra={"label": "单文件体积上限（MB，0=不限）"},
    )
    max_auto_files_per_release: int = Field(
        default=3,
        ge=1,
        le=10,
        description="单次新版本最多自动上传的文件数，超出上限将中止并提醒检查规则",
        json_schema_extra={"label": "单次最多自动上传文件数"},
    )
    transfer_mode: Literal["url", "shared_dir", "base64"] = Field(
        default="url",
        description="跨容器传给 SnowLuma 的方式：url（直传下载链接，零改 Docker）；shared_dir（共享目录，稳传大文件）；base64（小文件 ≤20MB）",
        json_schema_extra={"label": "文件传输模式"},
    )
    shared_dir: str = Field(
        default="",
        description="shared_dir 模式下 MaiBot 容器内的共享目录路径（例如 /shared-files）",
        json_schema_extra={"label": "MaiBot 共享目录路径", "placeholder": "/shared-files"},
    )
    snowluma_shared_dir: str = Field(
        default="",
        description="shared_dir 模式下 SnowLuma 容器内对应的共享目录路径（留空则与上方相同）",
        json_schema_extra={"label": "SnowLuma 共享目录路径", "placeholder": "/shared-files"},
    )
    group_folder: str = Field(
        default="",
        description="可选：上传到 QQ 群文件的目标文件夹名称（如 自动上传_未归类）或文件夹 ID（留空传到根目录）",
        json_schema_extra={"label": "群文件目标文件夹（名称或 ID）", "placeholder": "自动上传_未归类"},
    )
    download_timeout_seconds: int = Field(
        default=120,
        ge=15,
        le=600,
        description="下载或上传大文件的超时时间（秒）",
        json_schema_extra={"label": "下载/上传超时（秒）"},
    )

    @_before_list_validator("auto_upload_rules")
    @classmethod
    def _norm_rules(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, str):
            return [line.strip() for line in v.splitlines() if line.strip()]
        if isinstance(v, (list, tuple, set)):
            return [str(item).strip() for item in v if item is not None and str(item).strip()]
        return v


class CommandSection(PluginConfigBase):
    """手动指令权限设置（仅允许白名单用户触发）。"""

    __ui_label__ = "指令白名单设置"
    __ui_order__ = 5

    enable_whitelist: bool = Field(
        default=True,
        description="开启后仅允许下方白名单内的 QQ 用户触发所有 /gh 系列指令（建议保持开启）",
        json_schema_extra={"label": "仅允许白名单用户触发"},
    )
    allowed_user_ids: list[str] = Field(
        default_factory=list,
        description="允许触发所有 /gh 指令的 QQ 号列表",
        json_schema_extra={"label": "白名单用户 QQ 号", "placeholder": "10001"},
    )
    silent_on_unauthorized: bool = Field(
        default=True,
        description="非白名单用户触发时静默忽略（关闭则会回复无权限提示）",
        json_schema_extra={"label": "无权限时静默忽略"},
    )

    @_before_list_validator("allowed_user_ids")
    @classmethod
    def _norm_users(cls, v: Any) -> Any:
        return _coerce_str_list(v)


class GitHubMonitorConfig(PluginConfigBase):
    """插件完整配置。"""

    plugin: PluginSection = Field(default_factory=PluginSection)
    github: GitHubSection = Field(default_factory=GitHubSection)
    notify: NotifySection = Field(default_factory=NotifySection)
    upload: UploadSection = Field(default_factory=UploadSection)
    command: CommandSection = Field(default_factory=CommandSection)


# ---------------------------------------------------------------------------
# 2. 数据结构、纯文本排版工具与 GitHub API 请求
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ReleaseInfo:
    """精简后的 GitHub Release 信息（含附件列表）。"""

    repo: str
    tag_name: str
    name: str
    html_url: str
    body: str
    published_at: str
    prerelease: bool
    target_commitish: str = ""
    assets: list[ReleaseAsset] = field(default_factory=list)

    def fingerprint(self) -> str:
        """生成版本指纹：对 nightly 等滚动标签同时纳入标题、发布时间与附件变化。"""
        if not is_generic_tag(self.tag_name):
            return self.tag_name
        parts = [self.tag_name, self.name, self.published_at]
        for a in sorted(self.assets, key=lambda x: x.name):
            parts.append(f"{a.name}:{a.size}:{a.updated_at}")
        digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]
        return f"{self.tag_name}@{digest}"


@dataclass(slots=True)
class CommitInfo:
    """精简后的 GitHub Commit 信息。"""

    repo: str
    branch: str
    sha: str
    short_sha: str
    message: str
    author: str
    date: str
    html_url: str


def parse_repo_spec(raw: str) -> tuple[str, str]:
    text = raw.strip()
    if "@" in text:
        repo, branch = text.split("@", 1)
        repo, branch = repo.strip(), branch.strip()
    else:
        repo, branch = text, ""

    if not REPO_PATTERN.fullmatch(repo):
        raise ValueError(f"非法仓库格式，应为 owner/repo 或 owner/repo@branch: {raw!r}")
    if branch and not BRANCH_PATTERN.fullmatch(branch):
        raise ValueError(f"非法分支名称: {branch!r}")
    return repo, branch


def format_iso_time(raw_iso: str) -> str:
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


def _github_get_json(
    endpoint: str,
    *,
    repo_label: str,
    token: str = "",
    etag: str | None = None,
    timeout: int = 15,
) -> tuple[Any | None, str | None, bool]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"MaiBot-GitHub-Monitor/{PLUGIN_VERSION}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    if etag:
        headers["If-None-Match"] = etag

    req = urllib.request.Request(endpoint, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            new_etag = resp.headers.get("ETag") or etag
            payload = json.loads(resp.read().decode("utf-8"))
            return payload, new_etag, False
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None, etag, True
        if exc.code == 404:
            return None, etag, False
        remaining = exc.headers.get("X-RateLimit-Remaining", "unknown") if exc.headers else "unknown"
        raise RuntimeError(
            f"GitHub API 请求失败 [{repo_label}] HTTP {exc.code} (rate_remaining={remaining})"
        ) from exc


def _fetch_rate_limit_sync(*, token: str = "", timeout: int = 10) -> dict[str, Any]:
    started = time.monotonic()
    payload, _, _ = _github_get_json(
        f"{GITHUB_API_BASE}/rate_limit",
        repo_label="rate_limit",
        token=token,
        timeout=timeout,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    core = ((payload or {}).get("resources") or {}).get("core") or {}
    return {
        "elapsed_ms": elapsed_ms,
        "limit": core.get("limit"),
        "remaining": core.get("remaining"),
        "reset": core.get("reset"),
    }


def _fetch_tag_commit_sha_sync(repo: str, tag_name: str, *, token: str = "", timeout: int = 10) -> str:
    if not tag_name.strip():
        return ""
    encoded = urllib.parse.quote(tag_name.strip(), safe="")
    try:
        payload, _, _ = _github_get_json(
            f"{GITHUB_API_BASE}/repos/{repo}/commits/{encoded}",
            repo_label=f"{repo}@{tag_name}",
            token=token,
            timeout=timeout,
        )
        if isinstance(payload, dict) and payload.get("sha"):
            return str(payload["sha"])[:7]
    except Exception:
        return ""
    return ""


def _download_file_stream_sync(url: str, dest: Path, *, max_bytes: int, timeout: int = 120) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"MaiBot-GitHub-Monitor/{PLUGIN_VERSION}"},
        method="GET",
    )
    total = 0
    tmp_path = dest.with_suffix(dest.suffix + ".part")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp_path.open("wb") as fh:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes > 0 and total > max_bytes:
                    raise ValueError(f"文件体积超过上限 {max_bytes // (1024 * 1024)} MB")
                fh.write(chunk)
        os.replace(tmp_path, dest)
        return total
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _parse_release_item(repo: str, item: dict[str, Any]) -> ReleaseInfo:
    raw_assets = item.get("assets") if isinstance(item.get("assets"), list) else []
    assets: list[ReleaseAsset] = []
    for a in raw_assets:
        if not isinstance(a, dict) or not a.get("name") or not a.get("browser_download_url"):
            continue
        assets.append(
            ReleaseAsset(
                name=str(a["name"]),
                size=int(a.get("size") or 0),
                download_url=str(a["browser_download_url"]),
                content_type=str(a.get("content_type") or ""),
                download_count=int(a.get("download_count") or 0),
                updated_at=str(a.get("updated_at") or ""),
            )
        )
    return ReleaseInfo(
        repo=repo,
        tag_name=str(item["tag_name"]),
        name=str(item.get("name") or item["tag_name"]),
        html_url=str(item.get("html_url") or f"https://github.com/{repo}/releases"),
        body=str(item.get("body") or "").strip(),
        published_at=str(item.get("published_at") or item.get("created_at") or ""),
        prerelease=bool(item.get("prerelease", False)),
        target_commitish=str(item.get("target_commitish") or ""),
        assets=assets,
    )


def _fetch_latest_release_sync(
    repo: str,
    *,
    token: str = "",
    only_prerelease: bool = False,
    etag: str | None = None,
    timeout: int = 15,
) -> tuple[ReleaseInfo | None, str | None, bool]:
    endpoint = (
        f"{GITHUB_API_BASE}/repos/{repo}/releases?per_page=20"
        if only_prerelease
        else f"{GITHUB_API_BASE}/repos/{repo}/releases/latest"
    )
    payload, new_etag, not_modified = _github_get_json(
        endpoint, repo_label=repo, token=token, etag=etag, timeout=timeout
    )
    if not_modified or payload is None:
        return None, new_etag, not_modified

    item: dict[str, Any] | None = None
    if isinstance(payload, list):
        for rel in payload:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            if only_prerelease and not rel.get("prerelease"):
                continue
            item = rel
            break
    elif isinstance(payload, dict) and not payload.get("draft"):
        if not only_prerelease or payload.get("prerelease"):
            item = payload

    if not item or not item.get("tag_name"):
        return None, new_etag, False
    return _parse_release_item(repo, item), new_etag, False


def _fetch_recent_commits_sync(
    repo: str,
    *,
    branch: str = "",
    per_page: int = 10,
    token: str = "",
    etag: str | None = None,
    timeout: int = 15,
) -> tuple[list[CommitInfo], str | None, bool]:
    query: dict[str, str] = {"per_page": str(max(1, min(per_page, 30)))}
    if branch:
        query["sha"] = branch
    endpoint = f"{GITHUB_API_BASE}/repos/{repo}/commits?{urllib.parse.urlencode(query)}"
    label = f"{repo}@{branch}" if branch else repo
    payload, new_etag, not_modified = _github_get_json(
        endpoint, repo_label=label, token=token, etag=etag, timeout=timeout
    )
    if not_modified or not isinstance(payload, list):
        return [], new_etag, not_modified

    commits: list[CommitInfo] = []
    for entry in payload:
        if not isinstance(entry, dict) or not entry.get("sha"):
            continue
        sha = str(entry["sha"])
        commit_obj = entry.get("commit") if isinstance(entry.get("commit"), dict) else {}
        author_obj = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
        committer_obj = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
        gh_author = entry.get("author") if isinstance(entry.get("author"), dict) else {}
        raw_msg = str(commit_obj.get("message") or "").strip()
        first_line = raw_msg.splitlines()[0] if raw_msg else "(无提交说明)"
        author_name = str(gh_author.get("login") or author_obj.get("name") or "unknown")
        commit_date = str(author_obj.get("date") or committer_obj.get("date") or "")
        commits.append(
            CommitInfo(
                repo=repo,
                branch=branch,
                sha=sha,
                short_sha=sha[:7],
                message=first_line,
                author=author_name,
                date=commit_date,
                html_url=str(entry.get("html_url") or f"https://github.com/{repo}/commit/{sha}"),
            )
        )
    return commits, new_etag, False


# ---------------------------------------------------------------------------
# 3. 插件主类
# ---------------------------------------------------------------------------


class GitHubMonitorPlugin(MaiBotPlugin):
    """MaiBot GitHub Release & Commit 监控插件。"""

    config_model = GitHubMonitorConfig

    def __init__(self) -> None:
        super().__init__()
        self._monitor_task: asyncio.Task[None] | None = None
        self._state: dict[str, dict[str, str]] = {}
        self._dynamic_rules: dict[str, str] = {}
        self._check_lock = asyncio.Lock()
        self._active_uploads: set[tuple[str, str]] = set()
        self._folder_cache: dict[tuple[str, str], tuple[str, float]] = {}

    async def on_load(self) -> None:
        self._state = self._load_state()
        self._dynamic_rules = self._load_dynamic_rules()
        if self.config.plugin.enabled:
            self._start_monitor_task(initial_delay=5)
        self.ctx.logger.info(
            "GitHub 监控插件 v%s 已加载: enabled=%s, repos=%d, auto_upload=%s, rules=%d",
            PLUGIN_VERSION,
            self.config.plugin.enabled,
            len(self.config.github.repos),
            self.config.upload.auto_upload_enabled,
            len(self._all_auto_upload_rules()),
        )

    async def on_unload(self) -> None:
        await self._stop_monitor_task()
        self.ctx.logger.info("GitHub 监控插件已卸载")

    async def on_config_update(
        self,
        scope: str,
        config_data: dict[str, object],
        version: str,
    ) -> None:
        if scope != CONFIG_RELOAD_SCOPE_SELF:
            return
        if isinstance(config_data, dict) and config_data:
            try:
                validator = getattr(self.config_model, "model_validate", None) or getattr(
                    self.config_model, "parse_obj"
                )
                self.config = validator(config_data)
            except Exception as exc:
                self.ctx.logger.warning("热更新配置校验失败，沿用宿主注入配置: %s", exc)
        self.ctx.logger.info(
            "检测到插件配置更新 (version=%s, max_commits=%d, transfer_mode=%s)，按周期继续轮询",
            version,
            self._get_commit_limit(),
            self.config.upload.transfer_mode,
        )
        await self._stop_monitor_task()
        if self.config.plugin.enabled:
            # 保存配置后不立即在 5 秒内突发推送，改为等待常规轮询间隔（如需立刻检查可发 /gh check）
            self._start_monitor_task(initial_delay=max(60, self.config.github.check_interval_seconds))

    # -- 配置辅助、严格用户白名单与智能仓库解析 -------------------------------

    def _get_commit_limit(self) -> int:
        try:
            return max(1, min(20, int(self.config.github.max_commits_per_push)))
        except (TypeError, ValueError):
            return 5

    def _configured_repos(self) -> list[str]:
        return [r.strip() for r in self.config.github.repos if r.strip()]

    def _all_auto_upload_rules(self) -> list[str]:
        rules = [r.strip() for r in self.config.upload.auto_upload_rules if r.strip()]
        for key, pattern in self._dynamic_rules.items():
            rules.append(f"{key} => {pattern}")
        return rules

    def _has_configured_targets(self) -> bool:
        return bool(
            [s for s in self.config.notify.stream_ids if str(s).strip()]
            or [g for g in self.config.notify.qq_group_ids if str(g).strip()]
        )

    def _resolve_target_specs(self, target: str) -> tuple[list[str], str | None]:
        configured = self._configured_repos()
        query = target.strip()
        if not query:
            if not configured:
                return [], "当前未配置任何 GitHub 仓库。"
            return configured, None

        if "/" in query:
            try:
                parse_repo_spec(query)
                return [query], None
            except ValueError as exc:
                return [], str(exc)

        if query.isdigit():
            idx = int(query)
            if 1 <= idx <= len(configured):
                return [configured[idx - 1]], None
            return (
                [],
                f"仓库编号 {idx} 超出范围（当前共 {len(configured)} 个监控仓库），请先发 /gh list 查看编号。",
            )

        kw = query.lower()
        exact_matches: list[tuple[int, str]] = []
        partial_matches: list[tuple[int, str]] = []
        for idx, spec in enumerate(configured, start=1):
            repo_part = spec.split("@", 1)[0]
            short_name = repo_part.split("/", 1)[-1].lower()
            if short_name == kw or spec.lower() == kw:
                exact_matches.append((idx, spec))
            elif kw in spec.lower():
                partial_matches.append((idx, spec))

        matches = exact_matches or partial_matches
        if len(matches) == 1:
            return [matches[0][1]], None
        if len(matches) > 1:
            choices = "\n".join(f"{idx}. {spec}" for idx, spec in matches)
            return [], f"关键词「{query}」匹配到多个仓库，请改用编号或完整名称：\n{choices}"
        return (
            [],
            f"未在监控列表中找到包含「{query}」的仓库，可发 /gh list 查看编号，或直接输入完整 owner/repo。",
        )

    @staticmethod
    def _extract_command_context(kwargs: dict[str, Any]) -> tuple[str, str, str, str]:
        stream_id = str(kwargs.get("stream_id") or "").strip()
        user_id = str(kwargs.get("user_id") or kwargs.get("sender_id") or "").strip()
        group_id = str(kwargs.get("group_id") or "").strip()
        raw_text = str(kwargs.get("plain_text") or kwargs.get("text") or "").strip()

        msg = kwargs.get("message")
        base_info: dict[str, Any] = {}
        if isinstance(msg, dict):
            stream_id = stream_id or str(msg.get("stream_id") or "").strip()
            raw_text = raw_text or str(msg.get("plain_text") or "").strip()
            for key in ("message_base_info", "message_info"):
                if isinstance(msg.get(key), dict):
                    base_info = msg[key]
                    break
        elif msg is not None:
            stream_id = stream_id or str(getattr(msg, "stream_id", "") or "").strip()
            raw_text = raw_text or str(getattr(msg, "plain_text", "") or "").strip()
            maybe_info = getattr(msg, "message_base_info", None)
            if isinstance(maybe_info, dict):
                base_info = maybe_info

        if isinstance(kwargs.get("message_base_info"), dict):
            base_info = kwargs["message_base_info"]

        if base_info:
            u_info = base_info.get("user_info")
            g_info = base_info.get("group_info")
            if not user_id and isinstance(u_info, dict):
                user_id = str(u_info.get("user_id") or "").strip()
            if not group_id and isinstance(g_info, dict):
                group_id = str(g_info.get("group_id") or "").strip()
            if not user_id and base_info.get("user_id"):
                user_id = str(base_info["user_id"]).strip()
            if not group_id and base_info.get("group_id"):
                group_id = str(base_info["group_id"]).strip()

        if not group_id and stream_id:
            parts = stream_id.split(":")
            if len(parts) == 3 and parts[2] == "group":
                group_id = parts[1].strip()

        if not raw_text:
            match_obj = kwargs.get("match")
            if match_obj is not None and hasattr(match_obj, "string"):
                raw_text = str(match_obj.string).strip()

        return stream_id, user_id, group_id, raw_text

    def _is_command_authorized(self, user_id: str) -> bool:
        cmd_cfg = self.config.command
        if not cmd_cfg.enable_whitelist:
            return True
        allowed_users = {str(x).strip() for x in cmd_cfg.allowed_user_ids if str(x).strip()}
        return bool(user_id and user_id in allowed_users)

    async def _guard_command(self, kwargs: dict[str, Any]) -> tuple[bool, str, str, str]:
        stream_id, user_id, group_id, raw_text = self._extract_command_context(kwargs)
        if self._is_command_authorized(user_id):
            return True, stream_id, group_id, raw_text

        self.ctx.logger.info(
            "拦截非白名单用户指令: user_id=%s, group_id=%s, stream_id=%s",
            user_id or "-",
            group_id or "-",
            stream_id or "-",
        )
        if stream_id and not self.config.command.silent_on_unauthorized:
            await self.ctx.send.text("你没有权限使用 GitHub 监控指令。", stream_id)
        return False, stream_id, group_id, raw_text

    # -- 手动指令集合 ---------------------------------------------------------

    @Command(
        "github_monitor_help",
        description="显示 GitHub 监控插件全部指令帮助（用法：/gh help 或 /gh h）",
        pattern=r"^/(?:gh\s+(?:help|h|帮助)|ghhelp|ghh)$",
        aliases=["/ghhelp", "/ghh"],
    )
    async def handle_help(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, _, _ = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        text = "\n".join(
            [
                f"📖 GitHub 监控指令帮助 (v{PLUGIN_VERSION})",
                DIVIDER,
                "【仓库与版本查询】",
                "• /gh list — 查看已监控仓库与编号",
                "• /gh release [编号|词] — 查最新正式版",
                "• /gh pre [编号|词] — 查最新 Pre-release",
                "• /gh commit [编号|词] [条数] — 查最新提交",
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
        if stream_id:
            await self.ctx.send.text(text, stream_id)
        return True, text, 2

    @Command(
        "github_upload_rule",
        description="快捷管理自动上传规则（用法：/gh rule [pre|release] <仓库编号|关键词> <通配符...> 或 /gh rule del <仓库>）",
        pattern=r"^/(?:gh\s+(?:rule|规则)|ghrule)(?:\s+(.+))?$",
        aliases=["/ghrule"],
    )
    async def handle_upload_rule(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+(?:rule|规则)|ghrule)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        if not arg:
            all_rules = self._all_auto_upload_rules()
            if not all_rules:
                text = (
                    "当前未配置任何自动上传规则。\n"
                    "快捷添加示例：\n"
                    "• /gh rule iloader *.dmg *.exe\n"
                    "• /gh rule pre 1 *.ipa\n"
                    "• /gh rule del 1"
                )
            else:
                lines = [
                    f"⚙️ 自动上传规则（总开关：{'已开启' if self.config.upload.auto_upload_enabled else '未开启'}）",
                    DIVIDER,
                ]
                for idx, r in enumerate(all_rules, start=1):
                    lines.append(f"{idx}. {r}")
                lines.extend([DIVIDER, "提示：/gh rule iloader *.dmg *.exe 新增 | /gh rule del 1 删除"])
                text = "\n".join(lines)
            if stream_id:
                await self.ctx.send.text(text, stream_id)
            return True, text, 2

        parts = arg.split()
        if parts[0].lower() in {"del", "rm", "remove", "delete", "删除"}:
            if len(parts) < 2:
                msg = "用法：/gh rule del <仓库编号|关键词>"
                if stream_id:
                    await self.ctx.send.text(msg, stream_id)
                return True, msg, 2
            specs, err = self._resolve_target_specs(parts[1])
            if err:
                if stream_id:
                    await self.ctx.send.text(err, stream_id)
                return True, err, 2
            repo, _ = parse_repo_spec(specs[0])
            removed = [k for k in list(self._dynamic_rules) if k == repo or k.startswith(f"{repo}@")]
            for k in removed:
                del self._dynamic_rules[k]
            if removed:
                self._save_dynamic_rules()
                msg = f"✅ 已删除 {repo} 的 {len(removed)} 条快捷自动上传规则。"
            else:
                msg = f"未找到 {repo} 的快捷规则（如在 WebUI 配置文件中写入的请在 WebUI 删除）。"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        scope_suffix = ""
        if parts[0].lower() in {"pre", "prerelease", "pre-release"}:
            scope_suffix = "@pre"
            parts = parts[1:]
        elif parts[0].lower() in {"release", "rel"}:
            scope_suffix = "@release"
            parts = parts[1:]

        if len(parts) < 2:
            msg = "用法：/gh rule [pre|release] <仓库编号|关键词> <通配符...>\n例如：/gh rule iloader *.dmg *.exe"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        specs, err = self._resolve_target_specs(parts[0])
        if err:
            if stream_id:
                await self.ctx.send.text(err, stream_id)
            return True, err, 2

        repo, _ = parse_repo_spec(specs[0])
        pattern = ", ".join(parts[1:])
        key = f"{repo}{scope_suffix}"
        self._dynamic_rules[key] = pattern
        self._save_dynamic_rules()

        switch_tip = (
            ""
            if self.config.upload.auto_upload_enabled
            else "\n⚠️ 注意：WebUI 中「启用自动上传群文件」当前未开启，请开启后生效。"
        )
        msg = (
            f"✅ 已设置自动上传规则：{key} => {pattern}\n"
            f"发 /gh files {'pre ' if scope_suffix == '@pre' else ''}{parts[0]} 可立即预览效果。{switch_tip}"
        )
        if stream_id:
            await self.ctx.send.text(msg, stream_id)
        return True, msg, 2

    @Command(
        "github_monitor_list",
        description="列出所有已监控的 GitHub 仓库及编号",
        pattern=r"^/(?:gh\s+(?:list|repos|列表)|ghlist)$",
        aliases=["/ghlist"],
    )
    async def handle_list_repos(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, _, _ = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        specs = self._configured_repos()
        if not specs:
            text = "当前尚未配置任何监控仓库。"
        else:
            lines = ["📋 已监控的 GitHub 仓库", DIVIDER]
            for idx, spec in enumerate(specs, start=1):
                repo = spec.split("@", 1)[0]
                rel_st = self._state.get(repo, {})
                com_st = self._state.get(spec, {})
                rel_tag = rel_st.get("release_tag") or "-"
                pre_tag = rel_st.get("prerelease_tag") or "-"
                com_sha = (com_st.get("commit_sha") or "")[:7] or "-"
                lines.append(f"{idx}. {spec}")
                lines.append(f"   Release：{rel_tag} | Pre：{pre_tag} | Commit：{com_sha}")
            lines.extend([DIVIDER, "发 /gh help 查看全部指令用法"])
            text = "\n".join(lines)

        if stream_id:
            await self.ctx.send.text(text, stream_id)
        return True, text, 2

    @Command(
        "github_monitor_doctor",
        description="自检插件配置、推送目标、群文件上传配置与 GitHub API 连通性",
        pattern=r"^/(?:gh\s+(?:doctor|status|selfcheck|自检)|ghdoctor|ghstatus)$",
        aliases=["/ghdoctor", "/ghstatus"],
    )
    async def handle_self_check(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, _, _ = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        report = await self.build_doctor_report()
        if stream_id:
            await self.ctx.send.text(report, stream_id)
        return True, report, 2

    async def build_doctor_report(self) -> str:
        task_alive = self._monitor_task is not None and not self._monitor_task.done()
        resolved_targets = await self._resolve_target_stream_ids()

        try:
            rl = await asyncio.to_thread(
                _fetch_rate_limit_sync,
                token=self.config.github.token,
                timeout=min(10, self.config.github.request_timeout_seconds),
            )
            reset_str = format_unix_time(rl.get("reset"))
            api_status = (
                f"正常（{rl['elapsed_ms']}ms，剩余配额 {rl['remaining']}/{rl['limit']}"
                + (f"，重置：{reset_str}" if reset_str else "")
                + "）"
            )
        except Exception as exc:
            api_status = f"异常（{exc}）"

        specs = self._configured_repos()
        modes = []
        if self.config.github.monitor_releases:
            modes.append("Release")
        if self.config.github.monitor_prereleases:
            modes.append("Pre-release")
        if self.config.github.monitor_commits:
            modes.append("Commit")

        wl_users = len([u for u in self.config.command.allowed_user_ids if str(u).strip()])
        limit_mb = self.config.upload.max_file_size_mb
        size_label = f"{limit_mb} MB" if limit_mb > 0 else "不限"
        lines = [
            f"🩺 GitHub 监控自检报告 (v{PLUGIN_VERSION})",
            DIVIDER,
            f"插件状态：{'已启用' if self.config.plugin.enabled else '已禁用'} | 后台轮询：{'运行中' if task_alive else '未运行'}",
            f"监控模式：{' / '.join(modes) if modes else '全部关闭'}",
            f"检查间隔：{self.config.github.check_interval_seconds} 秒 | Commit 上限：{self._get_commit_limit()} 条",
            f"首次初始化推送：{'已开启（建议关闭防刷屏）' if self.config.github.notify_on_first_run else '已关闭'}",
            f"Token：{'已配置' if self.config.github.token.strip() else '未配置（匿名 60 次/小时）'}",
            f"指令白名单：{'仅白名单用户（' + str(wl_users) + ' 人）' if self.config.command.enable_whitelist else '未开启'}",
            f"自动传群文件：{'已开启（' + str(len(self._all_auto_upload_rules())) + ' 条规则）' if self.config.upload.auto_upload_enabled else '未开启'} | 传输：{self.config.upload.transfer_mode} | 上限：{size_label}",
            f"推送目标：{len(resolved_targets)} 个可用" if resolved_targets else "推送目标：⚠️ 未配置或解析失败",
            f"GitHub API：{api_status}",
            DIVIDER,
            "【仓库基线状态】",
        ]
        if not specs:
            lines.append("• 未配置监控仓库")
        else:
            for idx, spec in enumerate(specs, start=1):
                try:
                    repo, branch = parse_repo_spec(spec)
                except ValueError:
                    lines.append(f"{idx}. {spec}：⚠️ 格式错误")
                    continue
                rel_st = self._state.get(repo, {})
                com_st = self._state.get(f"{repo}@{branch}" if branch else repo, {})
                rel_tag = rel_st.get("release_tag") or "未记录"
                pre_tag = rel_st.get("prerelease_tag") or "未记录"
                com_sha = (com_st.get("commit_sha") or "")[:7] or "未记录"
                lines.append(f"{idx}. {spec}")
                lines.append(f"   Release：{rel_tag} | Pre：{pre_tag} | Commit：{com_sha}")
        return "\n".join(lines)

    @Command(
        "github_group_folders",
        description="查看当前 QQ 群文件的根目录文件夹列表及对应 ID",
        pattern=r"^/(?:gh\s+(?:folders|folder|文件夹)|ghfolders)$",
        aliases=["/ghfolders"],
    )
    async def handle_list_folders(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, group_id, _ = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        target_group_id = await self._resolve_group_id_for_stream(stream_id, group_id)
        if not target_group_id:
            msg = "当前会话不是 QQ 群（或无法解析群号），无法查询群文件夹。"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        try:
            folders = await self._fetch_group_folders(target_group_id)
        except Exception as exc:
            msg = f"获取群文件夹列表失败：{exc}"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        if not folders:
            text = "当前群文件根目录下没有任何文件夹。"
        else:
            lines = ["📁 当前群文件根目录文件夹", DIVIDER]
            for idx, item in enumerate(folders, start=1):
                lines.append(f"{idx}. {item['folder_name']}")
                lines.append(f"   ID：{item['folder_id']}")
            lines.extend([DIVIDER, "提示：在 WebUI「群文件目标文件夹」直接填中文名称或 ID 均可。"])
            text = "\n".join(lines)

        if stream_id:
            await self.ctx.send.text(text, stream_id)
        return True, text, 2

    @Command(
        "github_release_files",
        description="查看指定仓库最新 Release 或 Pre-release 的附件列表（用法：/gh files [pre] <仓库>）",
        pattern=r"^/(?:gh\s+(?:files|assets)|ghfiles)(?:\s+(.+))?$",
        aliases=["/ghfiles"],
    )
    async def handle_list_files(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+(?:files|assets)|ghfiles)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        only_prerelease = False
        parts = arg.split()
        if parts and parts[0].lower() in {"pre", "prerelease", "pre-release"}:
            only_prerelease = True
            parts = parts[1:]

        if not parts:
            tip = "请指定仓库编号、关键词或完整名称，例如：/gh files 1 或 /gh files pre 1"
            if stream_id:
                await self.ctx.send.text(tip, stream_id)
            return True, tip, 2

        specs, err = self._resolve_target_specs(parts[0])
        if err:
            if stream_id:
                await self.ctx.send.text(err, stream_id)
            return True, err, 2

        repo, _ = parse_repo_spec(specs[0])
        kind = "Pre-release" if only_prerelease else "正式版 Release"
        try:
            release, _, _ = await asyncio.to_thread(
                _fetch_latest_release_sync,
                repo,
                token=self.config.github.token,
                only_prerelease=only_prerelease,
                timeout=self.config.github.request_timeout_seconds,
            )
        except Exception as exc:
            msg = f"获取 {repo} 最新 {kind} 附件失败：{exc}"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        if release is None:
            msg = f"仓库 {repo} 暂无 {kind}。"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        if not release.assets:
            msg = f"仓库 {repo} 的 {release.tag_name} 没有任何附件文件。"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        auto_matched, _, _ = match_auto_upload_assets(
            repo,
            release.assets,
            is_prerelease=release.prerelease,
            raw_rules=self._all_auto_upload_rules(),
            default_scope=self.config.upload.auto_upload_scope,
            exclude_junk=self.config.upload.exclude_junk_files,
            max_file_size_mb=self.config.upload.max_file_size_mb,
            max_files_per_release=self.config.upload.max_auto_files_per_release,
        )
        matched_names = {a.name for a in auto_matched}

        dl_prefix = f"/gh dl pre {parts[0]}" if only_prerelease else f"/gh dl {parts[0]}"
        lines = [
            f"📦 {repo} {release.tag_name} 附件列表（{'预发布' if release.prerelease else '正式版'}）",
            DIVIDER,
        ]
        for idx, asset in enumerate(release.assets, start=1):
            badge = " ✅ [自动上传]" if asset.name in matched_names else ""
            lines.append(f"{idx}. {asset.name} ({format_file_size(asset.size)}){badge}")
        lines.extend([DIVIDER, f"下载上传示例：{dl_prefix} 1（多选用逗号如 1,2）"])
        text = "\n".join(lines)
        if stream_id:
            await self.ctx.send.text(text, stream_id)
        return True, text, 2

    @Command(
        "github_download_asset",
        description="下载指定 Release/Pre-release 附件并上传到当前 QQ 群文件（用法：/gh dl [pre] <仓库> <编号|关键词>）",
        pattern=r"^/(?:gh\s+dl|ghdl)(?:\s+(.+))?$",
        aliases=["/ghdl"],
    )
    async def handle_download_asset(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, group_id, raw_text = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+dl|ghdl)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        parts = arg.split()
        only_prerelease = False
        if parts and parts[0].lower() in {"pre", "prerelease", "pre-release"}:
            only_prerelease = True
            parts = parts[1:]

        if len(parts) < 2:
            tip = "用法：/gh dl [pre] <仓库编号|关键词> <文件编号(支持1,2)|关键词>\n例如：/gh dl 1 2 或 /gh dl pre 1 1"
            if stream_id:
                await self.ctx.send.text(tip, stream_id)
            return True, tip, 2

        target_group_id = await self._resolve_group_id_for_stream(stream_id, group_id)
        if not target_group_id:
            msg = "当前会话不是 QQ 群（或无法解析群号），无法上传群文件。"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        specs, err = self._resolve_target_specs(parts[0])
        if err:
            if stream_id:
                await self.ctx.send.text(err, stream_id)
            return True, err, 2

        repo, _ = parse_repo_spec(specs[0])
        selector_raw = " ".join(parts[1:]).strip()
        kind = "Pre-release" if only_prerelease else "正式版 Release"
        try:
            release, _, _ = await asyncio.to_thread(
                _fetch_latest_release_sync,
                repo,
                token=self.config.github.token,
                only_prerelease=only_prerelease,
                timeout=self.config.github.request_timeout_seconds,
            )
        except Exception as exc:
            msg = f"获取 {repo} 最新 {kind} 失败：{exc}"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        if release is None or not release.assets:
            msg = f"仓库 {repo} 最新 {kind} 没有可下载的附件。"
            if stream_id:
                await self.ctx.send.text(msg, stream_id)
            return True, msg, 2

        selected, sel_err = self._select_assets_from_arg(release.assets, selector_raw)
        if sel_err:
            if stream_id:
                await self.ctx.send.text(sel_err, stream_id)
            return True, sel_err, 2

        commit_sha = await self._resolve_fallback_commit_sha(release)
        await self._upload_assets_batch(
            release,
            selected,
            group_id=target_group_id,
            stream_id=stream_id,
            commit_sha=commit_sha,
        )
        return True, "ok", 2

    @staticmethod
    def _select_assets_from_arg(
        assets: list[ReleaseAsset],
        selector: str,
    ) -> tuple[list[ReleaseAsset], str | None]:
        tokens = [t.strip() for t in re.split(r"[,，\s]+", selector) if t.strip()]
        if not tokens:
            return [], "请指定要下载的文件编号或文件名关键词。"

        selected: list[ReleaseAsset] = []
        seen_names: set[str] = set()
        for tok in tokens:
            if tok.isdigit():
                idx = int(tok)
                if not (1 <= idx <= len(assets)):
                    return [], f"附件编号 {idx} 超出范围（共 {len(assets)} 个附件）。"
                asset = assets[idx - 1]
                if asset.name not in seen_names:
                    seen_names.add(asset.name)
                    selected.append(asset)
            else:
                kw = tok.lower()
                hits = [a for a in assets if kw in a.name.lower()]
                if not hits:
                    return [], f"未找到包含「{tok}」的附件，请先发 /gh files 查看编号。"
                if len(hits) > 1:
                    choices = "\n".join(f"{assets.index(a) + 1}. {a.name}" for a in hits)
                    return [], f"关键词「{tok}」匹配到多个附件，请改用编号：\n{choices}"
                if hits[0].name not in seen_names:
                    seen_names.add(hits[0].name)
                    selected.append(hits[0])
        return selected, None

    @Command(
        "github_monitor_check",
        description="手动立即检查全部或指定仓库的更新（用法：/gh check [编号|关键词|owner/repo]）",
        pattern=r"^/(?:(?:release|gh)\s+check|ghcheck)(?:\s+(.+))?$",
        aliases=["/ghcheck"],
    )
    async def handle_manual_check(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(
            r"^/(?:(?:release|gh)\s+check|ghcheck)\s*",
            "",
            raw_text,
            flags=re.IGNORECASE,
        ).strip()
        target_specs: list[str] | None = None
        if arg:
            resolved, err = self._resolve_target_specs(arg)
            if err:
                if stream_id:
                    await self.ctx.send.text(err, stream_id)
                return True, err, 2
            target_specs = resolved

        result = await self.check_all_repos(target_specs=target_specs)
        rel_cnt = len(result["releases"])
        pre_cnt = len(result["prereleases"])
        com_cnt = len(result["commits"])
        scope_label = f"仓库 {target_specs[0]}" if target_specs else "监控中的仓库"
        if rel_cnt or pre_cnt or com_cnt:
            summary = (
                f"检查完成（{scope_label}）：发现 {rel_cnt} 个新 Release、{pre_cnt} 个新 Pre-release、"
                f"{com_cnt} 条新 Commit 并已推送。"
            )
        else:
            summary = f"检查完成，{scope_label}暂无新的 Release、Pre-release 或 Commit。"
        if stream_id:
            await self.ctx.send.text(summary, stream_id)
        return True, summary, 2

    @Command(
        "github_latest_commit",
        description="查询并发送最新 Commit（用法：/gh commit [编号|关键词|owner/repo[@branch]] [条数]）",
        pattern=r"^/(?:gh\s+commit|ghcommit)(?:\s+(.+))?$",
        aliases=["/ghcommit"],
    )
    async def handle_latest_commit(self, **kwargs: Any) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+commit|ghcommit)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        limit = self._get_commit_limit()
        repo_arg = ""
        if arg:
            parts = arg.split()
            repo_arg = parts[0]
            if len(parts) >= 2 and parts[1].isdigit():
                limit = max(1, min(20, int(parts[1])))

        specs, err = self._resolve_target_specs(repo_arg)
        if err:
            if stream_id:
                await self.ctx.send.text(err, stream_id)
            return True, err, 2

        sent_any = False
        for raw_spec in specs:
            try:
                repo, branch = parse_repo_spec(raw_spec)
                commits, _, _ = await asyncio.to_thread(
                    _fetch_recent_commits_sync,
                    repo,
                    branch=branch,
                    per_page=limit,
                    token=self.config.github.token,
                    timeout=self.config.github.request_timeout_seconds,
                )
            except Exception as exc:
                if stream_id:
                    await self.ctx.send.text(f"查询 {raw_spec} 最新 Commit 失败：{exc}", stream_id)
                continue

            if not commits:
                if stream_id:
                    await self.ctx.send.text(f"仓库 {raw_spec} 暂无可查询的 Commit。", stream_id)
                continue

            text = self.format_commits_message(repo, branch, commits[:limit], title="📌 GitHub 最新提交")
            if stream_id:
                await self.ctx.send.text(text, stream_id)
            sent_any = True

        return True, "ok" if sent_any else "empty", 2

    @Command(
        "github_latest_release",
        description="查询并发送最新正式 Release（用法：/gh release [编号|关键词|owner/repo]）",
        pattern=r"^/(?:gh\s+release|ghrelease)(?:\s+(.+))?$",
        aliases=["/ghrelease"],
    )
    async def handle_latest_release(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._handle_release_query(kwargs, only_prerelease=False)

    @Command(
        "github_latest_prerelease",
        description="查询并发送最新 Pre-release（用法：/gh pre [编号|关键词|owner/repo]）",
        pattern=r"^/(?:gh\s+(?:pre-?release|pre)|ghpre)(?:\s+(.+))?$",
        aliases=["/ghpre"],
    )
    async def handle_latest_prerelease(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._handle_release_query(kwargs, only_prerelease=True)

    async def _handle_release_query(
        self,
        kwargs: dict[str, Any],
        *,
        only_prerelease: bool,
    ) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self._guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(
            r"^/(?:gh\s+(?:pre-?release|pre|release)|ghrelease|ghpre)\s*",
            "",
            raw_text,
            flags=re.IGNORECASE,
        ).strip()
        specs, err = self._resolve_target_specs(arg)
        if err:
            if stream_id:
                await self.ctx.send.text(err, stream_id)
            return True, err, 2

        seen_repos: set[str] = set()
        label = "Pre-release" if only_prerelease else "正式版 Release"
        for raw_spec in specs:
            try:
                repo, _ = parse_repo_spec(raw_spec)
            except ValueError as exc:
                if stream_id:
                    await self.ctx.send.text(str(exc), stream_id)
                continue
            if repo in seen_repos:
                continue
            seen_repos.add(repo)

            try:
                release, _, _ = await asyncio.to_thread(
                    _fetch_latest_release_sync,
                    repo,
                    token=self.config.github.token,
                    only_prerelease=only_prerelease,
                    timeout=self.config.github.request_timeout_seconds,
                )
            except Exception as exc:
                if stream_id:
                    await self.ctx.send.text(f"查询 {repo} 最新 {label} 失败：{exc}", stream_id)
                continue

            if release is None:
                if stream_id:
                    await self.ctx.send.text(f"仓库 {repo} 暂无 {label}。", stream_id)
                continue

            title = "🧪 GitHub 最新预发布版本" if only_prerelease else "🚀 GitHub 最新正式版本"
            text = self.format_release_message(release, title=title)
            if stream_id:
                await self.ctx.send.text(text, stream_id)

        return True, "ok", 2

    # -- 群文件批量上传核心逻辑（合并提示、成功静默、失败必报） ---------------

    async def _resolve_fallback_commit_sha(self, release: ReleaseInfo) -> str:
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", release.target_commitish.strip()):
            return release.target_commitish.strip()[:7]
        return await asyncio.to_thread(
            _fetch_tag_commit_sha_sync,
            release.repo,
            release.tag_name,
            token=self.config.github.token,
            timeout=min(10, self.config.github.request_timeout_seconds),
        )

    async def _resolve_group_id_for_stream(self, stream_id: str, group_id: str = "") -> str:
        if group_id and group_id.isdigit():
            return group_id
        if stream_id:
            if stream_id.isdigit():
                return stream_id
            parts = stream_id.split(":")
            if len(parts) == 3 and parts[2] == "group" and parts[1].isdigit():
                return parts[1]
            try:
                streams = await self.ctx.chat.get_group_streams(platform="qq")
                for st in streams or []:
                    if not isinstance(st, dict):
                        continue
                    sid = str(st.get("session_id") or st.get("stream_id") or "")
                    if sid == stream_id:
                        gid = str(st.get("group_id") or (st.get("group_info") or {}).get("group_id") or "")
                        if gid.isdigit():
                            return gid
            except Exception as exc:
                self.ctx.logger.warning("查询群聊流列表以反查群号失败: %s", exc)
        return ""

    async def _resolve_target_group_ids(self) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        seen_groups: set[str] = set()
        stream_ids = await self._resolve_target_stream_ids()

        for raw_gid in self.config.notify.qq_group_ids:
            gid = str(raw_gid).strip()
            if gid.isdigit() and gid not in seen_groups:
                seen_groups.add(gid)
                sid = await self._resolve_group_to_stream(gid)
                result.append((gid, sid))

        for sid in stream_ids:
            gid = await self._resolve_group_id_for_stream(sid)
            if gid and gid not in seen_groups:
                seen_groups.add(gid)
                result.append((gid, sid))
        return result

    async def _fetch_group_folders(self, group_id: str) -> list[dict[str, str]]:
        resp = await self.ctx.api.call(
            "adapter.snowluma.action.call_data",
            version="1",
            action_name="get_group_root_files",
            params={"group_id": int(group_id)},
        )
        data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else resp
        raw_folders = data.get("folders") if isinstance(data, dict) and isinstance(data.get("folders"), list) else []
        result: list[dict[str, str]] = []
        for item in raw_folders:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("folder_id") or "").strip()
            fname = str(item.get("folder_name") or "").strip()
            if fid and fname:
                result.append({"folder_id": fid, "folder_name": fname})
        return result

    async def _resolve_group_folder_id(self, group_id: str, folder_input: str) -> str:
        raw = folder_input.strip()
        if not raw or raw.startswith("/"):
            return raw
        cache_key = (group_id, raw)
        cached = self._folder_cache.get(cache_key)
        if cached and (time.monotonic() - cached[1]) < 300:
            return cached[0]
        folders = await self._fetch_group_folders(group_id)
        for item in folders:
            if item["folder_name"] == raw:
                self._folder_cache[cache_key] = (item["folder_id"], time.monotonic())
                return item["folder_id"]
        raise ValueError(
            f"未在群 {group_id} 中找到名为「{raw}」的群文件夹（请确认名称完全一致或发 /gh folders 查看）"
        )

    async def _upload_asset_to_snowluma(
        self,
        asset: ReleaseAsset,
        *,
        group_id: str,
        final_name: str,
    ) -> None:
        limit_mb = int(self.config.upload.max_file_size_mb)
        max_bytes = limit_mb * 1024 * 1024 if limit_mb > 0 else 0
        if max_bytes > 0 and asset.size > max_bytes:
            raise ValueError(f"文件体积 {format_file_size(asset.size)} 超过上限 {limit_mb} MB")

        mode = self.config.upload.transfer_mode
        timeout = int(self.config.upload.download_timeout_seconds)
        temp_local_file: Path | None = None

        try:
            if mode == "url":
                file_param = asset.download_url
            elif mode == "shared_dir":
                local_dir = self.config.upload.shared_dir.strip()
                if not local_dir:
                    raise ValueError("shared_dir 模式下未配置「MaiBot 共享目录路径」")
                remote_dir = self.config.upload.snowluma_shared_dir.strip() or local_dir
                temp_local_file = Path(local_dir) / final_name
                await asyncio.to_thread(
                    _download_file_stream_sync,
                    asset.download_url,
                    temp_local_file,
                    max_bytes=max_bytes,
                    timeout=timeout,
                )
                file_param = f"{remote_dir.rstrip('/')}/{final_name}"
            elif mode == "base64":
                temp_local_file = Path(self.ctx.paths.runtime_dir) / final_name
                await asyncio.to_thread(
                    _download_file_stream_sync,
                    asset.download_url,
                    temp_local_file,
                    max_bytes=max_bytes,
                    timeout=timeout,
                )
                encoded = await asyncio.to_thread(
                    lambda p: base64.b64encode(p.read_bytes()).decode("ascii"),
                    temp_local_file,
                )
                file_param = f"base64://{encoded}"
            else:
                raise ValueError(f"未知的传输模式: {mode}")

            params: dict[str, Any] = {
                "group_id": int(group_id),
                "file": file_param,
                "name": final_name,
            }
            folder = self.config.upload.group_folder.strip()
            if folder:
                params["folder"] = await self._resolve_group_folder_id(group_id, folder)

            await self.ctx.api.call(
                "adapter.snowluma.action.call_data",
                version="1",
                action_name="upload_group_file",
                params=params,
            )
        finally:
            if temp_local_file is not None and temp_local_file.exists():
                temp_local_file.unlink(missing_ok=True)

    async def _upload_assets_batch(
        self,
        release: ReleaseInfo,
        assets: list[ReleaseAsset],
        *,
        group_id: str,
        stream_id: str,
        commit_sha: str = "",
    ) -> None:
        """批量上传同仓库多个附件：合并发 1 条开始提示，上传成功不刷屏，失败必提示。"""
        tasks: list[tuple[ReleaseAsset, str, tuple[str, str]]] = []
        for asset in assets:
            lock_key = (group_id, asset.download_url)
            if lock_key in self._active_uploads:
                continue
            final_name, _ = build_upload_filename(
                asset.name,
                tag_name=release.tag_name,
                release_name=release.name,
                release_body=release.body,
                published_at=release.published_at,
                commit_sha=commit_sha,
            )
            self._active_uploads.add(lock_key)
            tasks.append((asset, final_name, lock_key))

        if not tasks:
            return

        try:
            # 1) 按配置决定是否发送“正在上传”提示（默认关闭）
            if stream_id and self.config.upload.notify_uploading:
                if len(tasks) == 1:
                    asset, final_name, _ = tasks[0]
                    notice = f"⬇️ 正在上传群文件：{final_name} ({format_file_size(asset.size)})…"
                else:
                    lines = [f"⬇️ 正在上传 {len(tasks)} 个群文件："]
                    for idx, (asset, final_name, _) in enumerate(tasks, start=1):
                        lines.append(f"{idx}. {final_name} ({format_file_size(asset.size)})")
                    notice = "\n".join(lines)
                await self.ctx.send.text(notice, stream_id)
                await self._sleep_send_interval()

            # 2) 依次上传，仅收集失败项
            failures: list[str] = []
            for asset, final_name, _ in tasks:
                try:
                    await self._upload_asset_to_snowluma(asset, group_id=group_id, final_name=final_name)
                except Exception as exc:
                    self.ctx.logger.error("上传群文件失败 [%s -> 群 %s]: %s", final_name, group_id, exc)
                    failures.append(f"• {final_name}：{exc}")

            # 3) 成功静默；若有失败则合并发 1 条失败提示
            if failures and stream_id:
                await self.ctx.send.text(
                    "❌ 以下群文件上传失败：\n" + "\n".join(failures),
                    stream_id,
                )
        finally:
            for _, _, lock_key in tasks:
                self._active_uploads.discard(lock_key)

    async def _auto_upload_release_assets(self, release: ReleaseInfo) -> None:
        if not self.config.upload.auto_upload_enabled or not release.assets:
            return

        matched, skipped, aborted_too_many = match_auto_upload_assets(
            release.repo,
            release.assets,
            is_prerelease=release.prerelease,
            raw_rules=self._all_auto_upload_rules(),
            default_scope=self.config.upload.auto_upload_scope,
            exclude_junk=self.config.upload.exclude_junk_files,
            max_file_size_mb=self.config.upload.max_file_size_mb,
            max_files_per_release=self.config.upload.max_auto_files_per_release,
        )
        if aborted_too_many:
            await self._broadcast_text(
                f"⚠️ {release.repo} {release.tag_name} 匹配到 {len(matched)} 个自动上传附件，"
                f"超过单次上限（{self.config.upload.max_auto_files_per_release} 个），已中止自动上传，请收紧筛选规则。"
            )
            return

        if skipped:
            await self._broadcast_text(
                "ℹ️ 以下附件因超过体积上限已跳过：\n" + "\n".join(f"• {s}" for s in skipped)
            )
        if not matched:
            return

        targets = await self._resolve_target_group_ids()
        if not targets:
            self.ctx.logger.warning("自动上传附件时未解析到有效 QQ 群号，跳过上传")
            return

        commit_sha = await self._resolve_fallback_commit_sha(release)
        for gid, sid in targets:
            await self._upload_assets_batch(
                release,
                matched,
                group_id=gid,
                stream_id=sid,
                commit_sha=commit_sha,
            )

    # -- 定时调度与核心检测 ---------------------------------------------------

    def _start_monitor_task(self, *, initial_delay: int = 5) -> None:
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.create_task(
                self._monitor_loop(initial_delay=initial_delay),
                name="github_monitor_loop",
            )

    async def _stop_monitor_task(self) -> None:
        if self._monitor_task is None:
            return
        self._monitor_task.cancel()
        try:
            await self._monitor_task
        except asyncio.CancelledError:
            pass
        finally:
            self._monitor_task = None

    async def _monitor_loop(self, *, initial_delay: int = 5) -> None:
        await asyncio.sleep(max(1, initial_delay))
        while True:
            try:
                await self.check_all_repos()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover
                self.ctx.logger.error("轮询 GitHub 更新异常: %s", exc, exc_info=True)
            await asyncio.sleep(max(60, self.config.github.check_interval_seconds))

    def _get_send_interval(self) -> float:
        try:
            return max(0.0, min(30.0, float(self.config.notify.message_send_interval_seconds)))
        except (TypeError, ValueError):
            return 1.5

    async def _sleep_send_interval(self) -> None:
        delay = self._get_send_interval()
        if delay > 0:
            await asyncio.sleep(delay)

    async def check_all_repos(
        self,
        *,
        target_specs: list[str] | None = None,
    ) -> dict[str, list[Any]]:
        """先采集全部更新，按实际时间（同时间按 Commit -> Pre-release -> Release）排序后依次发送。"""
        async with self._check_lock:
            specs = target_specs if target_specs is not None else self._configured_repos()
            pushed_releases: list[ReleaseInfo] = []
            pushed_prereleases: list[ReleaseInfo] = []
            pushed_commits: list[CommitInfo] = []
            if not specs or not self._has_configured_targets():
                return {
                    "releases": pushed_releases,
                    "prereleases": pushed_prereleases,
                    "commits": pushed_commits,
                }

            state_dirty = False
            checked_release_repos: set[str] = set()
            # pending_events 元素: (timestamp, type_order, seq, event_kind, payload)
            # type_order: 0=commit, 1=prerelease, 2=release（自然因果顺序）
            pending_events: list[tuple[float, int, int, str, Any]] = []
            seq = 0

            for raw_spec in specs:
                try:
                    repo, branch = parse_repo_spec(raw_spec)
                except ValueError as exc:
                    self.ctx.logger.warning("%s", exc)
                    continue

                state_key = f"{repo}@{branch}" if branch else repo
                entry = self._state.setdefault(state_key, {})

                # 1) 采集 Commit 更新
                if self.config.github.monitor_commits:
                    changed, new_commits = await self._detect_repo_commits(repo, branch, entry)
                    state_dirty = state_dirty or changed
                    if new_commits:
                        ts = parse_iso_timestamp(new_commits[0].date)
                        pending_events.append((ts, 0, seq, "commit", (repo, branch, new_commits)))
                        seq += 1

                # 2) 采集 Release / Pre-release 更新
                if repo not in checked_release_repos:
                    checked_release_repos.add(repo)
                    rel_entry = self._state.setdefault(repo, {})

                    if self.config.github.monitor_prereleases:
                        changed, pre = await self._detect_repo_release(
                            repo, rel_entry, only_prerelease=True
                        )
                        state_dirty = state_dirty or changed
                        if pre is not None:
                            ts = parse_iso_timestamp(pre.published_at)
                            pending_events.append((ts, 1, seq, "prerelease", pre))
                            seq += 1

                    if self.config.github.monitor_releases:
                        changed, rel = await self._detect_repo_release(
                            repo, rel_entry, only_prerelease=False
                        )
                        state_dirty = state_dirty or changed
                        if rel is not None:
                            ts = parse_iso_timestamp(rel.published_at)
                            pending_events.append((ts, 2, seq, "release", rel))
                            seq += 1

            # 按事件发生时间升序排列；时间相同或缺失时按 Commit -> Pre-release -> Release 顺序发送
            pending_events.sort(key=lambda item: (item[0] if item[0] > 0 else float("inf"), item[1], item[2]))

            for idx, (_, _, _, kind, payload) in enumerate(pending_events):
                if idx > 0:
                    await self._sleep_send_interval()

                if kind == "commit":
                    repo, branch, new_commits = payload
                    await self._broadcast_text(self.format_commits_message(repo, branch, new_commits))
                    pushed_commits.extend(new_commits)
                elif kind == "prerelease":
                    pre = payload
                    await self._broadcast_text(self.format_release_message(pre, title="🧪 GitHub 新预发布版本"))
                    await self._sleep_send_interval()
                    await self._auto_upload_release_assets(pre)
                    pushed_prereleases.append(pre)
                elif kind == "release":
                    rel = payload
                    await self._broadcast_text(self.format_release_message(rel, title="🚀 GitHub 新版本发布"))
                    await self._sleep_send_interval()
                    await self._auto_upload_release_assets(rel)
                    pushed_releases.append(rel)

            if state_dirty:
                self._save_state()
            return {
                "releases": pushed_releases,
                "prereleases": pushed_prereleases,
                "commits": pushed_commits,
            }

    async def _detect_repo_release(
        self,
        repo: str,
        entry: dict[str, str],
        *,
        only_prerelease: bool,
    ) -> tuple[bool, ReleaseInfo | None]:
        tag_key = "prerelease_tag" if only_prerelease else "release_tag"
        fp_key = "prerelease_fp" if only_prerelease else "release_fp"
        etag_key = "prerelease_etag" if only_prerelease else "release_etag"
        kind = "Pre-release" if only_prerelease else "Release"

        prev_fp = entry.get(fp_key) or None
        prev_tag = entry.get(tag_key) or None
        prev_etag = entry.get(etag_key) or None
        try:
            release, new_etag, not_modified = await asyncio.to_thread(
                _fetch_latest_release_sync,
                repo,
                token=self.config.github.token,
                only_prerelease=only_prerelease,
                etag=prev_etag,
                timeout=self.config.github.request_timeout_seconds,
            )
        except Exception as exc:
            self.ctx.logger.warning("检查仓库 %s %s 失败: %s", repo, kind, exc)
            return False, None

        if not_modified or release is None:
            return False, None

        current_fp = release.fingerprint()
        if prev_fp is None and prev_tag == release.tag_name:
            entry[fp_key] = current_fp
            entry[etag_key] = new_etag or ""
            self.ctx.logger.info("静默迁移 %s %s 基线指纹: %s", repo, kind, current_fp)
            return True, None

        is_first_seen = prev_fp is None and prev_tag is None
        is_updated = (prev_fp or prev_tag) != current_fp
        entry[tag_key] = release.tag_name
        entry[fp_key] = current_fp
        entry[etag_key] = new_etag or ""

        if is_first_seen and not self.config.github.notify_on_first_run:
            self.ctx.logger.info("初始化记录 %s 当前 %s: %s", repo, kind, release.tag_name)
            return True, None

        if is_updated:
            self.ctx.logger.info("检测到新 %s: %s %s", kind, repo, release.tag_name)
            return True, release
        return True, None

    async def _detect_repo_commits(
        self,
        repo: str,
        branch: str,
        entry: dict[str, str],
    ) -> tuple[bool, list[CommitInfo]]:
        prev_sha = entry.get("commit_sha") or None
        prev_etag = entry.get("commit_etag") or None
        limit = self._get_commit_limit()
        try:
            commits, new_etag, not_modified = await asyncio.to_thread(
                _fetch_recent_commits_sync,
                repo,
                branch=branch,
                per_page=max(limit + 1, 10),
                token=self.config.github.token,
                etag=prev_etag,
                timeout=self.config.github.request_timeout_seconds,
            )
        except Exception as exc:
            self.ctx.logger.warning("检查仓库 %s Commit 失败: %s", repo, exc)
            return False, []

        if not_modified or not commits:
            return False, []

        latest = commits[0]
        is_first_seen = prev_sha is None
        entry["commit_sha"] = latest.sha
        entry["commit_etag"] = new_etag or ""

        if is_first_seen and not self.config.github.notify_on_first_run:
            self.ctx.logger.info("初始化记录 %s 当前 Commit: %s", repo, latest.short_sha)
            return True, []

        if prev_sha == latest.sha:
            return True, []

        new_commits: list[CommitInfo] = []
        for item in commits:
            if item.sha == prev_sha:
                break
            new_commits.append(item)
            if len(new_commits) >= limit:
                break

        if not new_commits:
            return True, []

        self.ctx.logger.info(
            "检测到 %s 新增 %d 条 Commit (最新 %s)",
            f"{repo}@{branch}" if branch else repo,
            len(new_commits),
            latest.short_sha,
        )
        return True, new_commits

    # -- QQ 群纯文本消息排版与推送 --------------------------------------------

    def format_release_message(
        self,
        release: ReleaseInfo,
        *,
        title: str = "🚀 GitHub 新版本发布",
    ) -> str:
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

        plain_body = markdown_to_plain_text(release.body, max_length=self.config.github.max_body_length)
        if plain_body:
            lines.append(DIVIDER)
            if not plain_body.startswith("【"):
                lines.append("【更新内容】")
            lines.append(plain_body)

        lines.extend(["", "🔗 查看详情：", release.html_url])
        return "\n".join(lines)

    def format_commits_message(
        self,
        repo: str,
        branch: str,
        commits: list[CommitInfo],
        *,
        title: str = "📌 GitHub 新提交推送",
    ) -> str:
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

    async def _resolve_group_to_stream(self, gid: str) -> str:
        try:
            stream = await self.ctx.chat.get_stream_by_group_id(gid, platform="qq")
            sid = (stream or {}).get("session_id") or (stream or {}).get("stream_id")
            if not sid:
                opened = await self.ctx.chat.open_session(
                    platform="qq",
                    chat_type="group",
                    group_id=gid,
                )
                sid = (opened or {}).get("stream_id") or (opened or {}).get("session_id")
            return str(sid or "").strip()
        except Exception as exc:
            self.ctx.logger.error("解析 QQ 群 %s 聊天流失败: %s", gid, exc)
            return ""

    async def _resolve_target_stream_ids(self) -> list[str]:
        targets: list[str] = []
        seen: set[str] = set()

        def _add(sid: str) -> None:
            sid = sid.strip()
            if sid and sid not in seen:
                seen.add(sid)
                targets.append(sid)

        for raw_sid in self.config.notify.stream_ids:
            sid = str(raw_sid).strip()
            if not sid:
                continue
            if sid.isdigit():
                resolved = await self._resolve_group_to_stream(sid)
                if resolved:
                    _add(resolved)
                else:
                    self.ctx.logger.warning("无法解析 QQ 群 %s 的聊天流 ID", sid)
            else:
                _add(sid)

        for raw_gid in self.config.notify.qq_group_ids:
            gid = str(raw_gid).strip()
            if not gid:
                continue
            resolved = await self._resolve_group_to_stream(gid)
            if resolved:
                _add(resolved)
            else:
                self.ctx.logger.warning("无法解析 QQ 群 %s 的聊天流 ID", gid)
        return targets

    async def _broadcast_text(self, message: str) -> None:
        stream_ids = await self._resolve_target_stream_ids()
        if not stream_ids:
            self.ctx.logger.warning("未配置任何推送目标（stream_ids / qq_group_ids），跳过发送")
            return

        for stream_id in stream_ids:
            try:
                ok = await self.ctx.send.text(message, stream_id)
                if not ok:
                    self.ctx.logger.warning("向聊天流 %s 推送 GitHub 通知失败", stream_id)
            except Exception as exc:
                self.ctx.logger.error("向聊天流 %s 发送消息异常: %s", stream_id, exc)

    # -- 状态与快捷规则原子持久化 ---------------------------------------------

    def _state_file(self) -> Path:
        return Path(self.ctx.paths.data_dir) / STATE_FILENAME

    def _rules_file(self) -> Path:
        return Path(self.ctx.paths.data_dir) / DYNAMIC_RULES_FILENAME

    def _load_state(self) -> dict[str, dict[str, str]]:
        path = self._state_file()
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                result: dict[str, dict[str, str]] = {}
                for key, val in raw.items():
                    if isinstance(val, dict):
                        result[str(key)] = {str(k): str(v) for k, v in val.items() if v is not None}
                return result
        except Exception as exc:
            self.ctx.logger.warning("读取状态文件失败，将重新初始化: %s", exc)
        return {}

    def _save_state(self) -> None:
        path = self._state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)

    def _load_dynamic_rules(self) -> dict[str, str]:
        path = self._rules_file()
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items() if str(k).strip() and str(v).strip()}
        except Exception as exc:
            self.ctx.logger.warning("读取快捷规则文件失败: %s", exc)
        return {}

    def _save_dynamic_rules(self) -> None:
        path = self._rules_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(self._dynamic_rules, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, path)


def create_plugin() -> GitHubMonitorPlugin:
    """MaiBot Runner 约定的插件工厂函数。"""
    return GitHubMonitorPlugin()
