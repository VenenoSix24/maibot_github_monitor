"""基于 MaiBot 人设与 LLM 能力的更新锐评生成器。

优先复用 ctx.maisaka.reply.generate 继承宿主角色卡与群聊表达风格；
当宿主不支持或调用失败时，自动降级到 ctx.llm.generate（附带 personality.get_current）。
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

try:
    from .assets import is_generic_tag
    from .formatter import markdown_to_plain_text
    from .github_client import (
        CommitInfo,
        ReleaseInfo,
        fetch_recent_commits_sync,
        fetch_repo_overview_sync,
    )
except ImportError:  # pragma: no cover
    from assets import is_generic_tag
    from formatter import markdown_to_plain_text
    from github_client import (
        CommitInfo,
        ReleaseInfo,
        fetch_recent_commits_sync,
        fetch_repo_overview_sync,
    )

REPO_META_CACHE_TTL_SECONDS = 24 * 3600
MAX_SUMMARY_CHARS = 240
MIN_MEANINGFUL_BODY_CHARS = 15
DEFAULT_PROMPT_INSTRUCTION = (
    "用你平时的说话风格和人设，用 1～2 句话简短锐评这次更新的核心变化或重点功能。"
    "严格控制在 80 字以内，不要长篇大论，不要分点罗列，不要使用 Markdown 格式，不要重复版本号和网址。"
)


def clean_summary_text(raw: str, *, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    """清洗模型输出的 Markdown 符号与多余换行，防止超长刷屏。"""
    text = (raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    lines = [re.sub(r"^\s*[-*•]\s+", "", line).strip() for line in text.splitlines() if line.strip()]
    merged = " ".join(lines).strip()
    if len(merged) <= max_chars:
        return merged

    clipped = merged[:max_chars]
    for sep in ("。", "！", "？", "!", "?", "；", ";"):
        pos = clipped.rfind(sep)
        if pos >= max_chars // 2:
            return clipped[: pos + 1].strip()
    return clipped.rstrip("，,、 ") + "…"


class UpdateSummarizer:
    """采集仓库与更新材料，并调用 MaiBot 文本生成能力输出人设化短评。"""

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin
        self._repo_meta_cache: dict[str, tuple[dict[str, Any], float]] = {}
        self.last_channel: str = ""
        self.last_error: str = ""

    def _get_instruction(self) -> str:
        custom = str(getattr(self._plugin.config.summary, "prompt_instruction", "") or "").strip()
        return custom or DEFAULT_PROMPT_INSTRUCTION

    async def _get_repo_overview(self, repo: str) -> dict[str, Any]:
        cached = self._repo_meta_cache.get(repo)
        now = time.monotonic()
        if cached and (now - cached[1]) < REPO_META_CACHE_TTL_SECONDS:
            return cached[0]
        try:
            meta = await asyncio.to_thread(
                fetch_repo_overview_sync,
                repo,
                token=self._plugin.config.github.token,
                timeout=min(10, self._plugin.config.github.request_timeout_seconds),
            )
            self._repo_meta_cache[repo] = (meta, now)
            return meta
        except Exception as exc:
            self._plugin.ctx.logger.warning("获取仓库 %s 简介失败: %s", repo, exc)
            return {}

    async def _fetch_fallback_commits(
        self,
        release: ReleaseInfo,
        *,
        since_iso: str = "",
        limit: int = 8,
    ) -> list[CommitInfo]:
        branch = ""
        commitish = release.target_commitish.strip()
        if commitish and not re.fullmatch(r"[0-9a-fA-F]{7,40}", commitish):
            branch = commitish
        try:
            commits, _, _ = await asyncio.to_thread(
                fetch_recent_commits_sync,
                release.repo,
                branch=branch,
                per_page=limit,
                since=since_iso,
                token=self._plugin.config.github.token,
                timeout=self._plugin.config.github.request_timeout_seconds,
            )
            # 若 since 过滤后为空（例如时钟误差），回退拉取最近 5 条提交供参考
            if not commits and since_iso:
                commits, _, _ = await asyncio.to_thread(
                    fetch_recent_commits_sync,
                    release.repo,
                    branch=branch,
                    per_page=5,
                    token=self._plugin.config.github.token,
                    timeout=self._plugin.config.github.request_timeout_seconds,
                )
            return commits
        except Exception as exc:
            self._plugin.ctx.logger.warning("为 Release 总结拉取补充 Commit 失败 [%s]: %s", release.repo, exc)
            return []

    @staticmethod
    def _format_repo_context(repo: str, meta: dict[str, Any]) -> list[str]:
        lines = [f"仓库：{repo}"]
        if meta.get("description"):
            lines.append(f"仓库简介：{meta['description']}")
        if meta.get("topics"):
            lines.append(f"标签：{', '.join(meta['topics'][:8])}")
        if meta.get("language"):
            lines.append(f"主要语言：{meta['language']}")
        return lines

    @staticmethod
    def _format_commits_block(commits: list[CommitInfo], *, max_items: int = 8) -> str:
        lines: list[str] = []
        for idx, c in enumerate(commits[:max_items], start=1):
            body = (c.full_message or c.message).strip()
            if len(body) > 260:
                body = body[:260].rstrip() + "…"
            lines.append(f"{idx}. [{c.short_sha}] ({c.author}) {body}")
        return "\n".join(lines)

    async def _build_release_reference(
        self,
        release: ReleaseInfo,
        *,
        prev_body_hash: str = "",
        since_iso: str = "",
    ) -> str:
        meta = await self._get_repo_overview(release.repo)
        lines = self._format_repo_context(release.repo, meta)
        kind = "预发布 (Pre-release)" if release.prerelease else "正式版 (Release)"
        lines.append(f"更新类型：{kind}")
        lines.append(f"版本：{release.tag_name}")
        if release.name and release.name != release.tag_name:
            lines.append(f"标题：{release.name}")
        if release.assets:
            asset_names = ", ".join(a.name for a in release.assets[:6])
            lines.append(f"附件：{asset_names}")

        plain_body = markdown_to_plain_text(release.body, max_length=2000)
        generic = is_generic_tag(release.tag_name)
        body_unchanged = bool(prev_body_hash and release.body_hash() == prev_body_hash)
        body_too_short = len(plain_body.strip()) < MIN_MEANINGFUL_BODY_CHARS

        # 滚动构建（nightly）的正文常为固定模板或空白，此时需补充最近 Commit 才能判断真实更新内容
        need_commits = body_too_short or (generic and (body_unchanged or not prev_body_hash))
        if plain_body and not body_unchanged:
            lines.append("发布说明：")
            lines.append(plain_body)
        elif body_unchanged:
            lines.append("发布说明：与上一版模板相同，请以以下新增提交记录为准。")

        if need_commits:
            commits = await self._fetch_fallback_commits(release, since_iso=since_iso, limit=8)
            if commits:
                lines.append("本次构建对应的最近提交记录：")
                lines.append(self._format_commits_block(commits))

        return "\n".join(lines)

    async def _build_commits_reference(
        self,
        repo: str,
        branch: str,
        commits: list[CommitInfo],
    ) -> str:
        meta = await self._get_repo_overview(repo)
        lines = self._format_repo_context(repo, meta)
        if branch:
            lines.append(f"分支：{branch}")
        lines.append(f"更新类型：代码提交（共 {len(commits)} 条）")
        lines.append("提交记录：")
        lines.append(self._format_commits_block(commits, max_items=10))
        return "\n".join(lines)

    async def _try_maisaka_reply(
        self,
        stream_id: str,
        reference: str,
        instruction: str,
    ) -> tuple[str, str]:
        maisaka = getattr(self._plugin.ctx, "maisaka", None)
        reply_cap = getattr(maisaka, "reply", None)
        gen_fn = getattr(reply_cap, "generate", None)
        if not stream_id or gen_fn is None:
            return "", "当前宿主不支持 maisaka.reply.generate 或缺少聊天流"

        cfg = self._plugin.config.summary
        timeout_ms = max(10, int(cfg.timeout_seconds)) * 1000
        try:
            resp = await gen_fn(
                stream_id=stream_id,
                reference=reference,
                format_instruction=instruction,
                model_name=cfg.model_name.strip(),
                timeout_ms=timeout_ms,
            )
        except Exception as exc:
            return "", f"maisaka.reply.generate 调用异常: {exc}"

        if isinstance(resp, dict) and resp.get("success"):
            text = clean_summary_text(str(resp.get("text") or ""))
            if text:
                return text, ""
            return "", "maisaka.reply.generate 返回空文本"
        err = resp.get("error") if isinstance(resp, dict) else str(resp)
        return "", f"maisaka.reply.generate 返回失败: {err}"

    async def _read_persona_system_prompt(self) -> str:
        personality_cap = getattr(self._plugin.ctx, "personality", None)
        get_current = getattr(personality_cap, "get_current", None)
        if get_current is None:
            return ""
        try:
            data = await get_current()
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        parts: list[str] = []
        for key in ("personality", "reply_style", "group_chat_prompt"):
            val = str(data.get(key) or "").strip()
            if val:
                parts.append(val)
        return "\n".join(parts)

    async def _try_llm_fallback(self, reference: str, instruction: str) -> tuple[str, str]:
        llm_cap = getattr(self._plugin.ctx, "llm", None)
        gen_fn = getattr(llm_cap, "generate", None)
        if gen_fn is None:
            return "", "当前宿主不支持 llm.generate"

        persona = await self._read_persona_system_prompt()
        sys_parts = [p for p in (persona, instruction) if p]
        prompt_messages = [
            {"role": "system", "content": "\n\n".join(sys_parts)},
            {"role": "user", "content": f"请根据以下 GitHub 更新信息写一句简短锐评：\n\n{reference}"},
        ]
        cfg = self._plugin.config.summary
        kwargs: dict[str, Any] = {"max_tokens": 220}
        if cfg.model_name.strip():
            kwargs["model_name"] = cfg.model_name.strip()
        else:
            kwargs["task_name"] = "replyer"

        try:
            resp = await asyncio.wait_for(
                gen_fn(prompt=prompt_messages, **kwargs),
                timeout=max(10, int(cfg.timeout_seconds)),
            )
        except Exception as exc:
            return "", f"llm.generate 调用异常: {exc}"

        if isinstance(resp, dict) and resp.get("success"):
            text = clean_summary_text(str(resp.get("response") or ""))
            if text:
                return text, ""
            return "", "llm.generate 返回空文本"
        return "", f"llm.generate 返回失败: {resp}"

    async def _generate_with_persona(self, stream_id: str, reference: str) -> tuple[str, str]:
        instruction = self._get_instruction()

        text, primary_err = await self._try_maisaka_reply(stream_id, reference, instruction)
        if text:
            self.last_channel = "maisaka.reply.generate"
            self.last_error = ""
            return text, ""

        self._plugin.ctx.logger.info("maisaka.reply.generate 不可用，降级到 llm.generate: %s", primary_err)
        text, fallback_err = await self._try_llm_fallback(reference, instruction)
        if text:
            self.last_channel = "llm.generate (fallback)"
            self.last_error = ""
            return text, ""

        err = f"{primary_err}；降级失败：{fallback_err}"
        self.last_error = err
        self._plugin.ctx.logger.warning("生成 AI 更新锐评失败: %s", err)
        return "", err

    async def summarize_release(
        self,
        release: ReleaseInfo,
        *,
        stream_id: str,
        prev_body_hash: str = "",
        since_iso: str = "",
    ) -> tuple[str, str]:
        """为 Release / Pre-release 生成一条符合人设的短评。"""
        reference = await self._build_release_reference(
            release,
            prev_body_hash=prev_body_hash,
            since_iso=since_iso,
        )
        return await self._generate_with_persona(stream_id, reference)

    async def summarize_commits(
        self,
        repo: str,
        branch: str,
        commits: list[CommitInfo],
        *,
        stream_id: str,
    ) -> tuple[str, str]:
        """为 Commit 列表生成一条符合人设的短评。"""
        if not commits:
            return "", "无提交记录"
        reference = await self._build_commits_reference(repo, branch, commits)
        return await self._generate_with_persona(stream_id, reference)
