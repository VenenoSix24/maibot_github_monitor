"""GitHub API 数据模型、请求封装与附件流式下载。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

try:
    from .assets import ReleaseAsset, is_generic_tag
    from .config import PLUGIN_VERSION
except ImportError:  # pragma: no cover
    from assets import ReleaseAsset, is_generic_tag
    from config import PLUGIN_VERSION

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9._/-]+$")
GITHUB_API_BASE = "https://api.github.com"
RETRYABLE_HTTP_CODES = {500, 502, 503, 504}


class GitHubRateLimitError(RuntimeError):
    """GitHub API 核心配额耗尽错误，携带配额重置时间戳。"""

    def __init__(self, message: str, *, reset_ts: int | None = None) -> None:
        super().__init__(message)
        self.reset_ts = reset_ts


def _iso_to_ts(raw_iso: str) -> float:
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
        for asset in sorted(self.assets, key=lambda x: x.name):
            parts.append(f"{asset.name}:{asset.size}:{asset.updated_at}")
        digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]
        return f"{self.tag_name}@{digest}"

    def latest_activity_iso(self) -> str:
        """返回 Release 实际最新活动时间（滚动标签优先计入附件更新时间，避免排序落后）。"""
        best_iso = self.published_at
        best_ts = _iso_to_ts(best_iso)
        for asset in self.assets:
            asset_ts = _iso_to_ts(asset.updated_at)
            if asset_ts > best_ts:
                best_ts = asset_ts
                best_iso = asset.updated_at
        return best_iso

    def body_hash(self) -> str:
        """返回 Release 正文短哈希，用于识别滚动标签正文是否保持固定模板未变。"""
        normalized = (self.body or "").strip()
        if not normalized:
            return ""
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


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
    committed_date: str = ""
    full_message: str = ""


GITHUB_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([^/\s]+)/([^/\s#?]+)(?:/tree/([^\s#?]+))?.*$",
    re.IGNORECASE,
)


def parse_repo_spec(raw: str) -> tuple[str, str]:
    """解析 owner/repo[@branch] 或 GitHub 仓库链接并校验格式（自动清理多余空格与 .git 后缀）。"""
    text = raw.strip()
    url_branch = ""
    url_match = GITHUB_URL_RE.match(text)
    if url_match:
        owner = url_match.group(1).strip()
        repo_name = url_match.group(2).strip()
        if repo_name.lower().endswith(".git"):
            repo_name = repo_name[:-4]
        text = f"{owner}/{repo_name}"
        url_branch = (url_match.group(3) or "").strip()

    if "@" in text:
        repo_part, branch = text.split("@", 1)
        branch = branch.strip()
    else:
        repo_part, branch = text, url_branch

    # 容错斜杠两侧误输入的空格（如 "huami1314/ facet"）以及尾部 .git
    if "/" in repo_part:
        owner_part, name_part = repo_part.split("/", 1)
        name_clean = name_part.strip()
        if name_clean.lower().endswith(".git"):
            name_clean = name_clean[:-4]
        repo = f"{owner_part.strip()}/{name_clean}"
    else:
        repo = repo_part.strip()

    if not REPO_PATTERN.fullmatch(repo):
        raise ValueError(f"非法仓库格式，应为 owner/repo 或 owner/repo@branch: {raw!r}")
    if branch and not BRANCH_PATTERN.fullmatch(branch):
        raise ValueError(f"非法分支名称: {branch!r}")
    return repo, branch


def github_get_json(
    endpoint: str,
    *,
    repo_label: str,
    token: str = "",
    etag: str | None = None,
    timeout: int = 15,
    allow_404: bool = True,
    max_retries: int = 1,
) -> tuple[Any | None, str | None, bool]:
    """发送带可选 ETag 的 GitHub GET 请求（遇瞬断/5xx 轻量重试 1 次），返回 (payload, new_etag, not_modified)。"""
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
    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                new_etag = resp.headers.get("ETag") or etag
                payload = json.loads(resp.read().decode("utf-8"))
                return payload, new_etag, False
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return None, etag, True
            if exc.code == 404 and allow_404:
                return None, etag, False
            remaining = exc.headers.get("X-RateLimit-Remaining", "unknown") if exc.headers else "unknown"
            reset_raw = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            reset_ts = int(reset_raw) if reset_raw and str(reset_raw).isdigit() else None
            if exc.code in (403, 429) and str(remaining) == "0":
                raise GitHubRateLimitError(
                    f"GitHub API 配额已耗尽 [{repo_label}] HTTP {exc.code}",
                    reset_ts=reset_ts,
                ) from exc
            if exc.code in RETRYABLE_HTTP_CODES and attempt + 1 < attempts:
                time.sleep(1.0)
                continue
            raise RuntimeError(
                f"GitHub API 请求失败 [{repo_label}] HTTP {exc.code} (rate_remaining={remaining})"
            ) from exc
        except (urllib.error.URLError, TimeoutError):
            if attempt + 1 < attempts:
                time.sleep(1.0)
                continue
            raise
    return None, etag, False


def fetch_rate_limit_sync(*, token: str = "", timeout: int = 10) -> dict[str, Any]:
    """查询 GitHub API 核心配额与响应耗时。"""
    started = time.monotonic()
    payload, _, _ = github_get_json(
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


def fetch_tag_commit_sha_sync(
    repo: str,
    ref_name: str,
    *,
    token: str = "",
    timeout: int = 10,
) -> str:
    """按 tag 或分支名查询对应 commit 短哈希，失败时返回空字符串。"""
    if not ref_name.strip():
        return ""
    encoded = urllib.parse.quote(ref_name.strip(), safe="")
    try:
        payload, _, _ = github_get_json(
            f"{GITHUB_API_BASE}/repos/{repo}/commits/{encoded}",
            repo_label=f"{repo}@{ref_name}",
            token=token,
            timeout=timeout,
        )
        if isinstance(payload, dict) and payload.get("sha"):
            return str(payload["sha"])[:7]
    except Exception:
        return ""
    return ""


def download_file_stream_sync(url: str, dest: Path, *, max_bytes: int, timeout: int = 120) -> int:
    """流式下载文件到临时 .part 路径并在完成后原子替换。"""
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


def parse_release_item(repo: str, item: dict[str, Any]) -> ReleaseInfo:
    """将 GitHub Release JSON 对象转换为 ReleaseInfo。"""
    raw_assets = item.get("assets") if isinstance(item.get("assets"), list) else []
    assets: list[ReleaseAsset] = []
    for asset in raw_assets:
        if not isinstance(asset, dict) or not asset.get("name") or not asset.get("browser_download_url"):
            continue
        assets.append(
            ReleaseAsset(
                name=str(asset["name"]),
                size=int(asset.get("size") or 0),
                download_url=str(asset["browser_download_url"]),
                content_type=str(asset.get("content_type") or ""),
                download_count=int(asset.get("download_count") or 0),
                updated_at=str(asset.get("updated_at") or ""),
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


def fetch_latest_release_sync(
    repo: str,
    *,
    token: str = "",
    only_prerelease: bool = False,
    etag: str | None = None,
    timeout: int = 15,
) -> tuple[ReleaseInfo | None, str | None, bool]:
    """获取仓库最新正式版 Release 或 Pre-release。"""
    endpoint = (
        f"{GITHUB_API_BASE}/repos/{repo}/releases?per_page=20"
        if only_prerelease
        else f"{GITHUB_API_BASE}/repos/{repo}/releases/latest"
    )
    payload, new_etag, not_modified = github_get_json(
        endpoint, repo_label=repo, token=token, etag=etag, timeout=timeout, allow_404=True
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
    return parse_release_item(repo, item), new_etag, False


def fetch_repo_overview_sync(
    repo: str,
    *,
    token: str = "",
    timeout: int = 10,
) -> dict[str, Any]:
    """获取仓库简介、主题标签与默认分支，用于 AI 理解仓库用途。"""
    payload, _, _ = github_get_json(
        f"{GITHUB_API_BASE}/repos/{repo}",
        repo_label=repo,
        token=token,
        timeout=timeout,
        allow_404=True,
    )
    if not isinstance(payload, dict):
        return {}
    topics = payload.get("topics") if isinstance(payload.get("topics"), list) else []
    return {
        "description": str(payload.get("description") or "").strip(),
        "topics": [str(t).strip() for t in topics if str(t).strip()],
        "language": str(payload.get("language") or "").strip(),
        "default_branch": str(payload.get("default_branch") or "").strip(),
    }


def fetch_recent_commits_sync(
    repo: str,
    *,
    branch: str = "",
    per_page: int = 10,
    since: str = "",
    token: str = "",
    etag: str | None = None,
    timeout: int = 15,
) -> tuple[list[CommitInfo], str | None, bool]:
    """获取仓库最近提交列表；仓库或分支不存在时明确抛出 404 错误。"""
    query: dict[str, str] = {"per_page": str(max(1, min(per_page, 30)))}
    if branch:
        query["sha"] = branch
    if since.strip():
        query["since"] = since.strip()
    endpoint = f"{GITHUB_API_BASE}/repos/{repo}/commits?{urllib.parse.urlencode(query)}"
    label = f"{repo}@{branch}" if branch else repo
    payload, new_etag, not_modified = github_get_json(
        endpoint, repo_label=label, token=token, etag=etag, timeout=timeout, allow_404=False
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
        author_date = str(author_obj.get("date") or "")
        committer_date = str(committer_obj.get("date") or "")
        commit_date = author_date or committer_date
        commits.append(
            CommitInfo(
                repo=repo,
                branch=branch,
                sha=sha,
                short_sha=sha[:7],
                message=first_line,
                author=author_name,
                date=commit_date,
                committed_date=committer_date or commit_date,
                full_message=raw_msg,
                html_url=str(entry.get("html_url") or f"https://github.com/{repo}/commit/{sha}"),
            )
        )
    return commits, new_etag, False
