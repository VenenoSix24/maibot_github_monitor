"""Release 附件解析、版本号/短 Commit 识别补全与自动上传筛选规则。"""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import re
from typing import Iterable

COMPOUND_EXTENSIONS = (
    ".pkg.tar.zst",
    ".pkg.tar.xz",
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
    ".tar.lz4",
    ".tar.lz",
    ".dsym.zip",
    ".app.zip",
)

JUNK_PATTERNS = (
    "*.sha256",
    "*.sha512",
    "*.sha1",
    "*.md5",
    "*.sig",
    "*.asc",
    "*.blockmap",
    "*.pdb",
    "*.dsym*",
    "checksums*",
    "*checksum*",
    "*.sbom*",
    "*.spdx*",
    "*.intoto.jsonl",
)

GENERIC_TAGS = {
    "latest",
    "nightly",
    "dev",
    "canary",
    "edge",
    "continuous",
    "beta",
    "alpha",
    "prerelease",
    "pre-release",
    "snapshot",
    "build",
    "ci",
    "main",
    "master",
}

SEMVER_RE = re.compile(
    r"(?<![A-Za-z0-9])v?\d+\.\d+(?:\.\d+)*(?:[-._]?(?:alpha|beta|rc|pre|dev|nightly)[._-]?\d*)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
SHORT_COMMIT_RE = re.compile(r"(?:^|[-_. +(\[:])([0-9a-f]{7,10})(?=$|[-_. +)\],])", re.IGNORECASE)
INVALID_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\s]+')


@dataclass(slots=True)
class ReleaseAsset:
    """GitHub Release 附件元数据。"""

    name: str
    size: int
    download_url: str
    content_type: str = ""
    download_count: int = 0
    updated_at: str = ""


@dataclass(slots=True)
class AutoUploadRule:
    """单条自动上传筛选规则（支持全局简写 *.ipa 或按仓库 repo => *.ipa）。"""

    repo_selector: str  # "*" 表示全部仓库
    scope: str  # "release" | "prerelease" | "both" | ""
    include_patterns: list[str]
    exclude_patterns: list[str]


def format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    kb = size_bytes / 1024
    if kb < 1024:
        return f"{kb:.1f} KB"
    mb = kb / 1024
    if mb < 1024:
        return f"{mb:.1f} MB"
    return f"{mb / 1024:.2f} GB"


def split_filename_ext(filename: str) -> tuple[str, str]:
    lower = filename.lower()
    for ext in COMPOUND_EXTENSIONS:
        if lower.endswith(ext) and len(filename) > len(ext):
            return filename[: -len(ext)], filename[-len(ext) :]
    dot_idx = filename.rfind(".")
    if dot_idx > 0:
        return filename[:dot_idx], filename[dot_idx:]
    return filename, ""


def sanitize_token(raw: str) -> str:
    cleaned = INVALID_FILENAME_CHARS_RE.sub("-", raw.strip())
    return cleaned.strip("-.")


def is_generic_tag(tag_name: str) -> bool:
    return tag_name.strip().lower() in GENERIC_TAGS


def _extract_hex_commit(text: str) -> str | None:
    for match in SHORT_COMMIT_RE.finditer(text):
        token = match.group(1).lower()
        has_digit = any(ch.isdigit() for ch in token)
        has_hex_alpha = any("a" <= ch <= "f" for ch in token)
        if has_digit and has_hex_alpha:
            return token
    return None


def has_version_or_commit(filename: str, tag_name: str = "") -> bool:
    stem, _ = split_filename_ext(filename)
    if SEMVER_RE.search(stem):
        return True
    if _extract_hex_commit(stem):
        return True

    tag = tag_name.strip()
    if tag and not is_generic_tag(tag):
        candidates = {tag.lower()}
        if tag.lower().startswith("v") and len(tag) >= 3:
            candidates.add(tag[1:].lower())
        stem_lower = stem.lower()
        for cand in candidates:
            if len(cand) >= 3 and cand in stem_lower:
                return True
    return False


def build_upload_filename(
    asset_name: str,
    *,
    tag_name: str,
    release_name: str = "",
    release_body: str = "",
    published_at: str = "",
    commit_sha: str = "",
) -> tuple[str, str | None]:
    """生成适合上传群文件的最终文件名（后缀式自动补全版本或短 Commit）。"""
    safe_orig = INVALID_FILENAME_CHARS_RE.sub("_", asset_name.strip()) or "release_asset"
    if has_version_or_commit(safe_orig, tag_name):
        return safe_orig, None

    tag = tag_name.strip()
    suffix = ""
    if tag and not is_generic_tag(tag):
        suffix = sanitize_token(tag)
    else:
        ver_match = SEMVER_RE.search(release_name or "")
        commit_match = _extract_hex_commit(release_name or "") or _extract_hex_commit(
            (release_body or "")[:400]
        )
        short_sha = commit_sha.strip()[:7] if commit_sha.strip() else ""
        date_ymd = re.sub(r"\D", "", (published_at or "")[:10])

        extra = ""
        if ver_match:
            extra = sanitize_token(ver_match.group(0))
        elif short_sha:
            extra = short_sha
        elif commit_match:
            extra = commit_match
        elif len(date_ymd) == 8:
            extra = date_ymd

        base_tag = sanitize_token(tag) if tag else ""
        if base_tag and extra and extra.lower() not in base_tag.lower():
            suffix = f"{base_tag}-{extra}"
        else:
            suffix = extra or base_tag

    if not suffix:
        return safe_orig, None

    stem, ext = split_filename_ext(safe_orig)
    return f"{stem}-{suffix}{ext}", suffix


def parse_auto_upload_rules(raw_rules: Iterable[str]) -> list[AutoUploadRule]:
    """解析自动上传规则。

    支持两种写法：
    1) 简写全局规则（直接写文件通配符，对所有监控仓库生效）：`*.ipa` 或 `*.ipa, !*debug*`
    2) 指定仓库规则：`LiveContainer@pre => *.ipa, !*debug*`（也兼容单箭头 `->` 或中文 `＝>`）
    """
    parsed: list[AutoUploadRule] = []
    for raw in raw_rules:
        line = str(raw).strip()
        if not line:
            continue

        arrow_match = re.search(r"\s*(?:=>|->|＝>)\s*", line)
        if arrow_match:
            selector = line[: arrow_match.start()].strip()
            right = line[arrow_match.end() :].strip()
        else:
            selector = "*"
            right = line

        scope = ""
        for suffix, mapped in (
            ("@prerelease", "prerelease"),
            ("@pre", "prerelease"),
            ("@release", "release"),
            ("@both", "both"),
        ):
            if selector.lower().endswith(suffix):
                selector = selector[: -len(suffix)].strip() or "*"
                scope = mapped
                break
        if not selector:
            selector = "*"

        includes: list[str] = []
        excludes: list[str] = []
        for token in re.split(r"[,，|]+", right):
            pat = token.strip()
            if not pat:
                continue
            if pat.startswith("!"):
                excl = pat[1:].strip()
                if excl:
                    excludes.append(excl.lower())
            else:
                includes.append(pat.lower())

        if includes:
            parsed.append(
                AutoUploadRule(
                    repo_selector=selector.lower(),
                    scope=scope,
                    include_patterns=includes,
                    exclude_patterns=excludes,
                )
            )
    return parsed


def _rule_matches_repo(selector: str, repo: str) -> bool:
    repo_l = repo.lower()
    short_l = repo_l.split("/", 1)[-1]
    return selector in {"*", "all"} or selector == repo_l or selector == short_l or selector in repo_l


def is_junk_asset(filename: str) -> bool:
    lower = filename.lower()
    return any(fnmatch.fnmatch(lower, pat) for pat in JUNK_PATTERNS)


def match_auto_upload_assets(
    repo: str,
    assets: list[ReleaseAsset],
    *,
    is_prerelease: bool,
    raw_rules: Iterable[str],
    default_scope: str = "both",
    exclude_junk: bool = True,
    max_file_size_mb: int = 100,
    max_files_per_release: int = 3,
) -> tuple[list[ReleaseAsset], list[str], bool]:
    """筛选符合自动上传规则的附件；max_file_size_mb <= 0 表示不限制体积。"""
    rules = parse_auto_upload_rules(raw_rules)
    kind = "prerelease" if is_prerelease else "release"
    applicable = [
        r
        for r in rules
        if _rule_matches_repo(r.repo_selector, repo)
        and (r.scope or default_scope) in ("both", kind)
    ]
    if not applicable:
        return [], [], False

    max_bytes = max_file_size_mb * 1024 * 1024 if max_file_size_mb > 0 else 0
    matched: list[ReleaseAsset] = []
    skipped: list[str] = []

    for asset in assets:
        name_l = asset.name.lower()
        if exclude_junk and is_junk_asset(asset.name):
            continue
        hit = False
        for rule in applicable:
            if any(fnmatch.fnmatch(name_l, p) for p in rule.include_patterns) and not any(
                fnmatch.fnmatch(name_l, p) for p in rule.exclude_patterns
            ):
                hit = True
                break
        if not hit:
            continue
        if max_bytes > 0 and asset.size > max_bytes:
            skipped.append(f"{asset.name}（{format_file_size(asset.size)}，超过上限 {max_file_size_mb} MB）")
            continue
        matched.append(asset)

    if len(matched) > max(1, max_files_per_release):
        return matched, skipped, True
    return matched, skipped, False
