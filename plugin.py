"""MaiBot GitHub Release & Commit 监控插件入口 (v1.11.0)。

负责插件生命周期管理、后台轮询调度、更新检测协调，以及保留 @Command 薄入口以兼容宿主扫描。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, Command, MaiBotPlugin

try:
    from .assets import ReleaseAsset
    from .commands import GitHubCommandHandler
    from .config import (
        CommandSection,
        GitHubMonitorConfig,
        GitHubSection,
        NotifySection,
        PLUGIN_VERSION,
        PluginSection,
        SummarySection,
        UploadSection,
        _coerce_str_list,
    )
    from .formatter import (
        DIVIDER,
        format_commits_message,
        format_iso_time,
        format_release_message,
        format_unix_time,
        markdown_to_plain_text,
        parse_iso_timestamp,
    )
    from .github_client import (
        CommitInfo,
        GitHubRateLimitError,
        ReleaseInfo,
        fetch_latest_release_sync as _fetch_latest_release_sync,
        fetch_recent_commits_sync as _fetch_recent_commits_sync,
        parse_repo_spec,
    )
    from .storage import (
        load_dynamic_repos,
        load_dynamic_rules,
        load_state,
        save_dynamic_repos,
        save_dynamic_rules,
        save_state,
    )
    from .summarizer import UpdateSummarizer
    from .uploader import SnowLumaUploader
except ImportError:  # pragma: no cover
    from assets import ReleaseAsset
    from commands import GitHubCommandHandler
    from config import (
        CommandSection,
        GitHubMonitorConfig,
        GitHubSection,
        NotifySection,
        PLUGIN_VERSION,
        PluginSection,
        SummarySection,
        UploadSection,
        _coerce_str_list,
    )
    from formatter import (
        DIVIDER,
        format_commits_message,
        format_iso_time,
        format_release_message,
        format_unix_time,
        markdown_to_plain_text,
        parse_iso_timestamp,
    )
    from github_client import (
        CommitInfo,
        GitHubRateLimitError,
        ReleaseInfo,
        fetch_latest_release_sync as _fetch_latest_release_sync,
        fetch_recent_commits_sync as _fetch_recent_commits_sync,
        parse_repo_spec,
    )
    from storage import (
        load_dynamic_repos,
        load_dynamic_rules,
        load_state,
        save_dynamic_repos,
        save_dynamic_rules,
        save_state,
    )
    from summarizer import UpdateSummarizer
    from uploader import SnowLumaUploader

__all__ = [
    "PLUGIN_VERSION",
    "DIVIDER",
    "PluginSection",
    "GitHubSection",
    "NotifySection",
    "UploadSection",
    "CommandSection",
    "SummarySection",
    "GitHubMonitorConfig",
    "ReleaseInfo",
    "CommitInfo",
    "GitHubMonitorPlugin",
    "create_plugin",
    "parse_repo_spec",
    "format_iso_time",
    "format_unix_time",
    "parse_iso_timestamp",
    "markdown_to_plain_text",
    "_coerce_str_list",
]

POLL_CONCURRENCY_LIMIT = 4
CLOCK_SKEW_TOLERANCE_SECONDS = 120.0


class GitHubMonitorPlugin(MaiBotPlugin):
    """MaiBot GitHub Release & Commit 监控插件主类。"""

    config_model = GitHubMonitorConfig

    def __init__(self) -> None:
        super().__init__()
        self._monitor_task: asyncio.Task[None] | None = None
        self._state: dict[str, dict[str, str]] = {}
        self._dynamic_rules: dict[str, str] = {}
        self._dynamic_repos_added: list[str] = []
        self._dynamic_repos_removed: list[str] = []
        self._check_lock = asyncio.Lock()
        self._uploader = SnowLumaUploader(self)
        self._summarizer = UpdateSummarizer(self)
        self._commands = GitHubCommandHandler(self)
        self._last_poll_at: float | None = None
        self._last_poll_duration_ms: int | None = None
        self._last_poll_error: str = ""
        self._rate_limit_reset_ts: int | None = None

    # -- 生命周期与配置热更新 -------------------------------------------------

    async def on_load(self) -> None:
        self._state = load_state(self.ctx.paths.data_dir, self.ctx.logger)
        self._dynamic_rules = load_dynamic_rules(self.ctx.paths.data_dir, self.ctx.logger)
        self._dynamic_repos_added, self._dynamic_repos_removed = load_dynamic_repos(
            self.ctx.paths.data_dir, self.ctx.logger
        )
        if self.config.plugin.enabled:
            self._start_monitor_task(initial_delay=5)
        self.ctx.logger.info(
            "GitHub 监控插件 v%s 已加载: enabled=%s, repos=%d, auto_upload=%s, rules=%d",
            PLUGIN_VERSION,
            self.config.plugin.enabled,
            len(self._configured_repos()),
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
                # 显式重建配置对象，兼容 Pydantic v1/v2 并确保热更新字段生效
                validator = getattr(self.config_model, "model_validate", None) or getattr(
                    self.config_model, "parse_obj"
                )
                self.config = validator(config_data)
            except Exception as exc:
                self.ctx.logger.warning("热更新配置校验失败，沿用宿主注入配置: %s", exc)
        self._uploader.clear_folder_cache()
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

    # -- 配置与状态辅助 -------------------------------------------------------

    def _get_commit_limit(self) -> int:
        try:
            return max(1, min(20, int(self.config.github.max_commits_per_push)))
        except (TypeError, ValueError):
            return 5

    @staticmethod
    def _normalize_spec_display(raw: str) -> str:
        text = raw.strip()
        if not text:
            return ""
        try:
            repo, branch = parse_repo_spec(text)
            return f"{repo}@{branch}" if branch else repo
        except ValueError:
            return text

    def _configured_repos(self) -> list[str]:
        removed_keys = {self._normalize_spec_display(r).lower() for r in self._dynamic_repos_removed if r.strip()}
        merged: list[str] = []
        seen: set[str] = set()
        for raw in [*self.config.github.repos, *self._dynamic_repos_added]:
            norm = self._normalize_spec_display(raw)
            if not norm:
                continue
            key = norm.lower()
            if key in removed_keys or key in seen:
                continue
            seen.add(key)
            merged.append(norm)
        return merged

    def _save_dynamic_repos(self) -> None:
        save_dynamic_repos(self.ctx.paths.data_dir, self._dynamic_repos_added, self._dynamic_repos_removed)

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

    def _save_state(self) -> None:
        save_state(self.ctx.paths.data_dir, self._state)

    def _save_dynamic_rules(self) -> None:
        save_dynamic_rules(self.ctx.paths.data_dir, self._dynamic_rules)

    def _commit_state_updates(self, state_key: str, updates: dict[str, str]) -> None:
        """将单条事件的基线变更合并至内存并立即落盘，避免中断导致重复推送。"""
        if not updates:
            return
        self._state.setdefault(state_key, {}).update(updates)
        self._save_state()

    async def _guard_command(self, kwargs: dict[str, Any]) -> tuple[bool, str, str, str]:
        return await self._commands.guard_command(kwargs)

    async def _upload_assets_batch(
        self,
        release: ReleaseInfo,
        assets: list[ReleaseAsset],
        *,
        group_id: str,
        stream_id: str,
        commit_sha: str = "",
    ) -> None:
        await self._uploader.upload_assets_batch(
            release,
            assets,
            group_id=group_id,
            stream_id=stream_id,
            commit_sha=commit_sha,
        )

    # -- @Command 薄入口（留在主类以保证宿主 SDK 扫描兼容） -------------------

    @Command(
        "github_monitor_help",
        description="显示 GitHub 监控插件全部指令帮助（用法：/gh help 或 /gh h）",
        pattern=r"^/(?:gh\s+(?:help|h|帮助)|ghhelp|ghh)$",
        aliases=["/ghhelp", "/ghh"],
    )
    async def handle_help(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_help(kwargs)

    @Command(
        "github_upload_rule",
        description="快捷管理自动上传规则（用法：/gh rule [pre|release] <仓库编号|关键词> <通配符...> 或 /gh rule del <仓库>）",
        pattern=r"^/(?:gh\s+(?:rule|规则)|ghrule)(?:\s+(.+))?$",
        aliases=["/ghrule"],
    )
    async def handle_upload_rule(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_upload_rule(kwargs)

    @Command(
        "github_add_repo",
        description="添加监控仓库并可选绑定自动上传规则（用法：/gh add [pre|release] <仓库|链接> [规则...]）",
        pattern=r"^/(?:gh\s+(?:add|添加)|ghadd)(?:\s+(.+))?$",
        aliases=["/ghadd"],
    )
    async def handle_add_repo(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_add_repo(kwargs)

    @Command(
        "github_del_repo",
        description="移除监控仓库并联动清理其快捷上传规则（用法：/gh del <编号|关键词|仓库>）",
        pattern=r"^/(?:gh\s+(?:del|rm|remove|delete|删除)|ghdel)(?:\s+(.+))?$",
        aliases=["/ghdel"],
    )
    async def handle_del_repo(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_del_repo(kwargs)

    @Command(
        "github_monitor_list",
        description="列出所有已监控的 GitHub 仓库及编号",
        pattern=r"^/(?:gh\s+(?:list|repos|列表)|ghlist)$",
        aliases=["/ghlist"],
    )
    async def handle_list_repos(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_list_repos(kwargs)

    @Command(
        "github_monitor_doctor",
        description="自检插件配置、推送目标、群文件上传配置与 GitHub API 连通性",
        pattern=r"^/(?:gh\s+(?:doctor|status|selfcheck|自检)|ghdoctor|ghstatus)$",
        aliases=["/ghdoctor", "/ghstatus"],
    )
    async def handle_self_check(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_self_check(kwargs)

    @Command(
        "github_group_folders",
        description="查看当前 QQ 群文件的根目录文件夹列表及对应 ID",
        pattern=r"^/(?:gh\s+(?:folders|folder|文件夹)|ghfolders)$",
        aliases=["/ghfolders"],
    )
    async def handle_list_folders(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_list_folders(kwargs)

    @Command(
        "github_release_files",
        description="查看指定仓库最新 Release 或 Pre-release 的附件列表（用法：/gh files [pre] <仓库>）",
        pattern=r"^/(?:gh\s+(?:files|assets)|ghfiles)(?:\s+(.+))?$",
        aliases=["/ghfiles"],
    )
    async def handle_list_files(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_list_files(kwargs)

    @Command(
        "github_download_asset",
        description="下载指定 Release/Pre-release 附件并上传到当前 QQ 群文件（用法：/gh dl [pre] <仓库> <编号|关键词>）",
        pattern=r"^/(?:gh\s+dl|ghdl)(?:\s+(.+))?$",
        aliases=["/ghdl"],
    )
    async def handle_download_asset(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_download_asset(kwargs)

    @Command(
        "github_monitor_check",
        description="手动立即检查全部或指定仓库的更新（用法：/gh check [编号|关键词|owner/repo]）",
        pattern=r"^/(?:(?:release|gh)\s+check|ghcheck)(?:\s+(.+))?$",
        aliases=["/ghcheck"],
    )
    async def handle_manual_check(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_manual_check(kwargs)

    @Command(
        "github_latest_commit",
        description="查询并发送最新 Commit（用法：/gh commit [编号|关键词|owner/repo[@branch]] [条数]）",
        pattern=r"^/(?:gh\s+commit|ghcommit)(?:\s+(.+))?$",
        aliases=["/ghcommit"],
    )
    async def handle_latest_commit(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_latest_commit(kwargs)

    @Command(
        "github_latest_release",
        description="查询并发送最新正式 Release（用法：/gh release [编号|关键词|owner/repo]）",
        pattern=r"^/(?:gh\s+release|ghrelease)(?:\s+(.+))?$",
        aliases=["/ghrelease"],
    )
    async def handle_latest_release(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_release_query(kwargs, only_prerelease=False)

    @Command(
        "github_latest_prerelease",
        description="查询并发送最新 Pre-release（用法：/gh pre [编号|关键词|owner/repo]）",
        pattern=r"^/(?:gh\s+(?:pre-?release|pre)|ghpre)(?:\s+(.+))?$",
        aliases=["/ghpre"],
    )
    async def handle_latest_prerelease(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_release_query(kwargs, only_prerelease=True)

    @Command(
        "github_summarize_update",
        description="调用机器人人设对指定仓库最新 Release/Pre-release/Commit 进行一句简短锐评（用法：/gh sum [pre|commit] <仓库>）",
        pattern=r"^/(?:gh\s+(?:sum|summary|锐评|总结)|ghsum)(?:\s+(.+))?$",
        aliases=["/ghsum"],
    )
    async def handle_summarize(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._commands.handle_summarize(kwargs)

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
                now = time.time()
                if self._rate_limit_reset_ts and now < self._rate_limit_reset_ts:
                    self.ctx.logger.warning(
                        "GitHub API 配额处于冷却期，跳过本轮自动检查（重置时间: %s）",
                        format_unix_time(self._rate_limit_reset_ts),
                    )
                else:
                    await self.check_all_repos()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover
                self._last_poll_error = str(exc)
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

    async def _broadcast_release_summary(
        self,
        release: ReleaseInfo,
        *,
        prev_body_hash: str = "",
        since_iso: str = "",
    ) -> None:
        if not self.config.summary.summarize_releases:
            return
        targets = await self._uploader.resolve_target_stream_ids()
        if not targets:
            return
        summary_text, _ = await self._summarizer.summarize_release(
            release,
            stream_id=targets[0],
            prev_body_hash=prev_body_hash,
            since_iso=since_iso,
        )
        if summary_text:
            await self._sleep_send_interval()
            await self._uploader.broadcast_text(summary_text)

    async def _broadcast_commits_summary(
        self,
        repo: str,
        branch: str,
        commits: list[CommitInfo],
    ) -> None:
        if not self.config.summary.summarize_commits or not commits:
            return
        targets = await self._uploader.resolve_target_stream_ids()
        if not targets:
            return
        summary_text, _ = await self._summarizer.summarize_commits(
            repo,
            branch,
            commits,
            stream_id=targets[0],
        )
        if summary_text:
            await self._sleep_send_interval()
            await self._uploader.broadcast_text(summary_text)

    async def check_all_repos(
        self,
        *,
        target_specs: list[str] | None = None,
    ) -> dict[str, list[Any]]:
        """并发采集更新，按实际时间与同仓库因果顺序（Commit -> Pre-release -> Release）排序并逐条落盘发送。"""
        async with self._check_lock:
            poll_started = time.monotonic()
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

            parsed_specs: list[tuple[str, str]] = []
            for raw_spec in specs:
                try:
                    parsed_specs.append(parse_repo_spec(raw_spec))
                except ValueError as exc:
                    self.ctx.logger.warning("%s", exc)

            if not parsed_specs:
                return {
                    "releases": pushed_releases,
                    "prereleases": pushed_prereleases,
                    "commits": pushed_commits,
                }

            # 按仓库分组，保证每个仓库只查一次 Release/Pre-release，并在有新版本时强制刷新该仓库 Commit 缓存
            repo_branches: dict[str, list[str]] = {}
            for repo, branch in parsed_specs:
                branches = repo_branches.setdefault(repo, [])
                if branch not in branches:
                    branches.append(branch)

            semaphore = asyncio.Semaphore(POLL_CONCURRENCY_LIMIT)
            rate_limited = asyncio.Event()
            rate_limit_note: list[str] = []
            silent_updates: list[tuple[str, dict[str, str]]] = []
            # 待推送事件项: (ts, type_order, seq, repo, kind, payload, state_key, state_updates)
            pending_events: list[tuple[float, int, int, str, str, Any, str, dict[str, str]]] = []

            async def _collect_repo(repo: str, branches: list[str]) -> tuple[
                list[tuple[str, dict[str, str]]],
                list[tuple[float, int, str, str, Any, str, dict[str, str]]],
            ]:
                async with semaphore:
                    if rate_limited.is_set():
                        return [], []
                    local_silent: list[tuple[str, dict[str, str]]] = []
                    local_events: list[tuple[float, int, str, str, Any, str, dict[str, str]]] = []
                    has_new_release = False

                    try:
                        # 先查 Release / Pre-release，再查 Commit，避免“先 304 后发版”造成的跨轮倒序
                        if self.config.github.monitor_prereleases and not rate_limited.is_set():
                            snap = dict(self._state.get(repo, {}))
                            prev_body_hash = snap.get("prerelease_body_hash", "")
                            prev_activity = snap.get("prerelease_activity_at", "")
                            changed, pre = await self._detect_repo_release(repo, snap, only_prerelease=True)
                            if changed:
                                delta = {
                                    k: snap[k]
                                    for k in (
                                        "prerelease_tag",
                                        "prerelease_fp",
                                        "prerelease_etag",
                                        "prerelease_body_hash",
                                        "prerelease_activity_at",
                                    )
                                    if k in snap
                                }
                                if pre is not None:
                                    has_new_release = True
                                    ts = parse_iso_timestamp(pre.latest_activity_iso())
                                    local_events.append(
                                        (ts, 1, repo, "prerelease", (pre, prev_body_hash, prev_activity), repo, delta)
                                    )
                                else:
                                    local_silent.append((repo, delta))

                        if self.config.github.monitor_releases and not rate_limited.is_set():
                            snap = dict(self._state.get(repo, {}))
                            prev_body_hash = snap.get("release_body_hash", "")
                            prev_activity = snap.get("release_activity_at", "")
                            changed, rel = await self._detect_repo_release(repo, snap, only_prerelease=False)
                            if changed:
                                delta = {
                                    k: snap[k]
                                    for k in (
                                        "release_tag",
                                        "release_fp",
                                        "release_etag",
                                        "release_body_hash",
                                        "release_activity_at",
                                    )
                                    if k in snap
                                }
                                if rel is not None:
                                    has_new_release = True
                                    ts = parse_iso_timestamp(rel.latest_activity_iso())
                                    local_events.append(
                                        (ts, 2, repo, "release", (rel, prev_body_hash, prev_activity), repo, delta)
                                    )
                                else:
                                    local_silent.append((repo, delta))

                        if self.config.github.monitor_commits and not rate_limited.is_set():
                            for branch in branches:
                                if rate_limited.is_set():
                                    break
                                state_key = f"{repo}@{branch}" if branch else repo
                                snap = dict(self._state.get(state_key, {}))
                                changed, new_commits = await self._detect_repo_commits(
                                    repo,
                                    branch,
                                    snap,
                                    ignore_etag=has_new_release,
                                )
                                if changed:
                                    delta = {
                                        k: snap[k]
                                        for k in ("commit_sha", "commit_etag")
                                        if k in snap
                                    }
                                    if new_commits:
                                        # 用批内最早提交的 committer 时间排序，避免后续新提交把本批拖到 Release 之后
                                        earliest = new_commits[-1]
                                        ts = parse_iso_timestamp(earliest.committed_date or earliest.date)
                                        local_events.append(
                                            (ts, 0, repo, "commit", (repo, branch, new_commits), state_key, delta)
                                        )
                                    else:
                                        local_silent.append((state_key, delta))
                    except GitHubRateLimitError as exc:
                        if not rate_limited.is_set():
                            rate_limited.set()
                            self._rate_limit_reset_ts = exc.reset_ts
                            reset_text = format_unix_time(exc.reset_ts)
                            msg = f"{exc}" + (f"（重置：{reset_text}）" if reset_text else "")
                            rate_limit_note.append(msg)
                            self.ctx.logger.warning("%s，已跳过本轮其余仓库检查", msg)

                    return local_silent, local_events

            collected = await asyncio.gather(
                *(_collect_repo(repo, branches) for repo, branches in repo_branches.items())
            )
            seq = 0
            for local_silent, local_events in collected:
                silent_updates.extend(local_silent)
                for ts, type_order, repo, kind, payload, state_key, delta in local_events:
                    pending_events.append((ts, type_order, seq, repo, kind, payload, state_key, delta))
                    seq += 1

            # 首次初始化或静默迁移的状态立刻落盘
            if silent_updates:
                for state_key, delta in silent_updates:
                    self._state.setdefault(state_key, {}).update(delta)
                self._save_state()

            # 同仓库同轮次因果约束：若 Commit 最早时间 <= 该仓库 Release 时间 + 时钟容差，确保 Commit 排在 Release 前
            repo_min_release_ts: dict[str, float] = {}
            for ts, _, _, repo, kind, _, _, _ in pending_events:
                if kind in ("prerelease", "release") and ts > 0:
                    prev_min = repo_min_release_ts.get(repo)
                    if prev_min is None or ts < prev_min:
                        repo_min_release_ts[repo] = ts

            def _sort_key(item: tuple[float, int, int, str, str, Any, str, dict[str, str]]) -> tuple[float, int, int]:
                ts, type_order, item_seq, repo, kind, _, _, _ = item
                eff_ts = ts if ts > 0 else float("inf")
                if kind == "commit" and repo in repo_min_release_ts:
                    rel_ts = repo_min_release_ts[repo]
                    if eff_ts <= rel_ts + CLOCK_SKEW_TOLERANCE_SECONDS:
                        eff_ts = min(eff_ts, rel_ts)
                return (eff_ts, type_order, item_seq)

            pending_events.sort(key=_sort_key)

            for idx, (_, _, _, _, kind, payload, state_key, delta) in enumerate(pending_events):
                if idx > 0:
                    await self._sleep_send_interval()

                if kind == "commit":
                    repo, branch, new_commits = payload
                    await self._uploader.broadcast_text(format_commits_message(repo, branch, new_commits))
                    self._commit_state_updates(state_key, delta)
                    await self._broadcast_commits_summary(repo, branch, new_commits)
                    pushed_commits.extend(new_commits)
                elif kind == "prerelease":
                    pre, prev_body_hash, prev_activity = payload
                    await self._uploader.broadcast_text(
                        format_release_message(
                            pre,
                            max_body_length=self.config.github.max_body_length,
                            title="🧪 GitHub 新预发布版本",
                        )
                    )
                    self._commit_state_updates(state_key, delta)
                    await self._uploader.auto_upload_release_assets(pre)
                    await self._broadcast_release_summary(
                        pre, prev_body_hash=prev_body_hash, since_iso=prev_activity
                    )
                    pushed_prereleases.append(pre)
                elif kind == "release":
                    rel, prev_body_hash, prev_activity = payload
                    await self._uploader.broadcast_text(
                        format_release_message(
                            rel,
                            max_body_length=self.config.github.max_body_length,
                            title="🚀 GitHub 新版本发布",
                        )
                    )
                    self._commit_state_updates(state_key, delta)
                    await self._uploader.auto_upload_release_assets(rel)
                    await self._broadcast_release_summary(
                        rel, prev_body_hash=prev_body_hash, since_iso=prev_activity
                    )
                    pushed_releases.append(rel)

            self._last_poll_at = time.time()
            self._last_poll_duration_ms = int((time.monotonic() - poll_started) * 1000)
            if rate_limit_note:
                self._last_poll_error = rate_limit_note[0]
            else:
                self._last_poll_error = ""
                if self._rate_limit_reset_ts and time.time() >= self._rate_limit_reset_ts:
                    self._rate_limit_reset_ts = None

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
        body_hash_key = "prerelease_body_hash" if only_prerelease else "release_body_hash"
        activity_key = "prerelease_activity_at" if only_prerelease else "release_activity_at"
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
        except GitHubRateLimitError:
            raise
        except Exception as exc:
            self.ctx.logger.warning("检查仓库 %s %s 失败: %s", repo, kind, exc)
            return False, None

        if not_modified or release is None:
            return False, None

        current_fp = release.fingerprint()
        # 兼容旧版基线：仅记录了 tag 而未记录指纹时静默迁移，避免误刷屏
        if prev_fp is None and prev_tag == release.tag_name:
            entry[fp_key] = current_fp
            entry[etag_key] = new_etag or ""
            entry[body_hash_key] = release.body_hash()
            entry[activity_key] = release.latest_activity_iso()
            self.ctx.logger.info("静默迁移 %s %s 基线指纹: %s", repo, kind, current_fp)
            return True, None

        is_first_seen = prev_fp is None and prev_tag is None
        is_updated = (prev_fp or prev_tag) != current_fp
        entry[tag_key] = release.tag_name
        entry[fp_key] = current_fp
        entry[etag_key] = new_etag or ""
        entry[body_hash_key] = release.body_hash()
        entry[activity_key] = release.latest_activity_iso()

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
        *,
        ignore_etag: bool = False,
    ) -> tuple[bool, list[CommitInfo]]:
        prev_sha = entry.get("commit_sha") or None
        prev_etag = None if ignore_etag else (entry.get("commit_etag") or None)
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
        except GitHubRateLimitError:
            raise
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


def create_plugin() -> GitHubMonitorPlugin:
    """MaiBot Runner 约定的插件工厂函数。"""
    return GitHubMonitorPlugin()
