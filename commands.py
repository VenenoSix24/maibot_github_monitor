"""/gh 系列手动指令鉴权、参数解析与业务逻辑实现。"""

from __future__ import annotations

import asyncio
import re
from typing import Any

try:
    from .assets import ReleaseAsset, format_file_size, match_auto_upload_assets
    from .config import PLUGIN_VERSION
    from .formatter import (
        DIVIDER,
        format_commits_message,
        format_help_message,
        format_release_message,
        format_unix_time,
    )
    from .github_client import (
        fetch_latest_release_sync,
        fetch_rate_limit_sync,
        fetch_recent_commits_sync,
        parse_repo_spec,
    )
except ImportError:  # pragma: no cover
    from assets import ReleaseAsset, format_file_size, match_auto_upload_assets
    from config import PLUGIN_VERSION
    from formatter import (
        DIVIDER,
        format_commits_message,
        format_help_message,
        format_release_message,
        format_unix_time,
    )
    from github_client import (
        fetch_latest_release_sync,
        fetch_rate_limit_sync,
        fetch_recent_commits_sync,
        parse_repo_spec,
    )


def extract_command_context(kwargs: dict[str, Any]) -> tuple[str, str, str, str]:
    """兼容不同宿主事件结构，提取 (stream_id, user_id, group_id, raw_text)。"""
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


def select_assets_from_arg(
    assets: list[ReleaseAsset],
    selector: str,
) -> tuple[list[ReleaseAsset], str | None]:
    """根据逗号/空格分隔的编号或文件名关键词筛选附件。"""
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


class GitHubCommandHandler:
    """承载全部 /gh 指令的具体处理逻辑。"""

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin

    async def _reply(self, stream_id: str, text: str) -> tuple[bool, str, int]:
        if stream_id:
            await self._plugin.ctx.send.text(text, stream_id)
        return True, text, 2

    def is_authorized(self, user_id: str) -> bool:
        """仅按用户 QQ 白名单鉴权，不按群放行。"""
        cmd_cfg = self._plugin.config.command
        if not cmd_cfg.enable_whitelist:
            return True
        allowed_users = {str(x).strip() for x in cmd_cfg.allowed_user_ids if str(x).strip()}
        return bool(user_id and user_id in allowed_users)

    async def guard_command(self, kwargs: dict[str, Any]) -> tuple[bool, str, str, str]:
        """校验触发者是否在白名单内，未授权时按配置静默忽略或提示。"""
        stream_id, user_id, group_id, raw_text = extract_command_context(kwargs)
        if self.is_authorized(user_id):
            return True, stream_id, group_id, raw_text

        self._plugin.ctx.logger.info(
            "拦截非白名单用户指令: user_id=%s, group_id=%s, stream_id=%s",
            user_id or "-",
            group_id or "-",
            stream_id or "-",
        )
        if stream_id and not self._plugin.config.command.silent_on_unauthorized:
            await self._plugin.ctx.send.text("你没有权限使用 GitHub 监控指令。", stream_id)
        return False, stream_id, group_id, raw_text

    def resolve_target_specs(self, target: str) -> tuple[list[str], str | None]:
        """将编号、关键词或 owner/repo[@branch] 解析为仓库规格列表。"""
        configured = self._plugin._configured_repos()
        query = target.strip()
        if not query:
            if not configured:
                return [], "当前未配置任何 GitHub 仓库。"
            return configured, None

        if "/" in query:
            try:
                repo, branch = parse_repo_spec(query)
                return [f"{repo}@{branch}" if branch else repo], None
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

    async def handle_help(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, _ = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2
        return await self._reply(stream_id, format_help_message())

    async def handle_upload_rule(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+(?:rule|规则)|ghrule)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        if not arg:
            all_rules = self._plugin._all_auto_upload_rules()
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
                    f"⚙️ 自动上传规则（总开关：{'已开启' if self._plugin.config.upload.auto_upload_enabled else '未开启'}）",
                    DIVIDER,
                ]
                for idx, rule in enumerate(all_rules, start=1):
                    lines.append(f"{idx}. {rule}")
                lines.extend([DIVIDER, "提示：/gh rule iloader *.dmg *.exe 新增 | /gh rule del 1 删除"])
                text = "\n".join(lines)
            return await self._reply(stream_id, text)

        parts = arg.split()
        if parts[0].lower() in {"del", "rm", "remove", "delete", "删除"}:
            if len(parts) < 2:
                return await self._reply(stream_id, "用法：/gh rule del <仓库编号|关键词>")
            specs, err = self.resolve_target_specs(parts[1])
            if err:
                return await self._reply(stream_id, err)
            repo, _ = parse_repo_spec(specs[0])
            removed = [k for k in list(self._plugin._dynamic_rules) if k == repo or k.startswith(f"{repo}@")]
            for k in removed:
                del self._plugin._dynamic_rules[k]
            if removed:
                self._plugin._save_dynamic_rules()
                msg = f"✅ 已删除 {repo} 的 {len(removed)} 条快捷自动上传规则。"
            else:
                msg = f"未找到 {repo} 的快捷规则（如在 WebUI 配置文件中写入的请在 WebUI 删除）。"
            return await self._reply(stream_id, msg)

        scope_suffix = ""
        if parts[0].lower() in {"pre", "prerelease", "pre-release"}:
            scope_suffix = "@pre"
            parts = parts[1:]
        elif parts[0].lower() in {"release", "rel"}:
            scope_suffix = "@release"
            parts = parts[1:]

        if len(parts) < 2:
            return await self._reply(
                stream_id,
                "用法：/gh rule [pre|release] <仓库编号|关键词> <通配符...>\n例如：/gh rule iloader *.dmg *.exe",
            )

        specs, err = self.resolve_target_specs(parts[0])
        if err:
            return await self._reply(stream_id, err)

        repo, _ = parse_repo_spec(specs[0])
        pattern = ", ".join(parts[1:])
        key = f"{repo}{scope_suffix}"
        self._plugin._dynamic_rules[key] = pattern
        self._plugin._save_dynamic_rules()

        switch_tip = (
            ""
            if self._plugin.config.upload.auto_upload_enabled
            else "\n⚠️ 注意：WebUI 中「启用自动上传群文件」当前未开启，请开启后生效。"
        )
        msg = (
            f"✅ 已设置自动上传规则：{key} => {pattern}\n"
            f"发 /gh files {'pre ' if scope_suffix == '@pre' else ''}{parts[0]} 可立即预览效果。{switch_tip}"
        )
        return await self._reply(stream_id, msg)

    async def handle_add_repo(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+(?:add|添加)|ghadd)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        parts = arg.split()
        if not parts:
            return await self._reply(
                stream_id,
                "用法：/gh add [pre|release] <owner/repo|GitHub链接> [自动上传规则...]\n"
                "例如：/gh add https://github.com/Leviidev/Husk *.ipa",
            )

        scope_suffix = ""
        if parts[0].lower() in {"pre", "prerelease", "pre-release"}:
            scope_suffix = "@pre"
            parts = parts[1:]
        elif parts[0].lower() in {"release", "rel"}:
            scope_suffix = "@release"
            parts = parts[1:]

        if not parts:
            return await self._reply(stream_id, "请提供仓库名称或 GitHub 链接，例如：/gh add owner/repo *.ipa")

        try:
            repo, branch = parse_repo_spec(parts[0])
        except ValueError as exc:
            return await self._reply(stream_id, str(exc))

        norm_spec = f"{repo}@{branch}" if branch else repo
        spec_key = norm_spec.lower()
        plugin = self._plugin
        existing_keys = {s.lower() for s in plugin._configured_repos()}
        newly_added = spec_key not in existing_keys

        if newly_added:
            # 若曾被 /gh del 屏蔽过，先从屏蔽列表中解除
            plugin._dynamic_repos_removed = [
                r for r in plugin._dynamic_repos_removed if plugin._normalize_spec_display(r).lower() != spec_key
            ]
            static_keys = {plugin._normalize_spec_display(r).lower() for r in plugin.config.github.repos}
            added_keys = {plugin._normalize_spec_display(r).lower() for r in plugin._dynamic_repos_added}
            if spec_key not in static_keys and spec_key not in added_keys:
                plugin._dynamic_repos_added.append(norm_spec)
            plugin._save_dynamic_repos()

        rule_msg = ""
        rule_tokens = parts[1:]
        if rule_tokens:
            pattern = ", ".join(rule_tokens)
            rule_key = f"{repo}{scope_suffix}"
            plugin._dynamic_rules[rule_key] = pattern
            plugin._save_dynamic_rules()
            rule_msg = f"规则：{rule_key} => {pattern}"
        elif not newly_added:
            return await self._reply(
                stream_id,
                f"仓库 {norm_spec} 已在监控列表中（如需绑定上传规则可附带通配符，如 /gh add {norm_spec} *.ipa）。",
            )

        # 即时校验最新 Release / Pre-release，静默初始化基线并预览命中附件
        preview_lines: list[str] = []
        cfg = plugin.config
        state_entry = plugin._state.setdefault(repo, {})
        state_changed = False

        check_modes: list[tuple[bool, str]] = []
        if scope_suffix == "@pre":
            check_modes.append((True, "Pre-release"))
        elif scope_suffix == "@release":
            check_modes.append((False, "Release"))
        else:
            if cfg.github.monitor_releases:
                check_modes.append((False, "Release"))
            if cfg.github.monitor_prereleases:
                check_modes.append((True, "Pre-release"))

        for only_pre, label in check_modes:
            try:
                rel, new_etag, _ = await asyncio.to_thread(
                    fetch_latest_release_sync,
                    repo,
                    token=cfg.github.token,
                    only_prerelease=only_pre,
                    timeout=cfg.github.request_timeout_seconds,
                )
            except Exception as exc:
                preview_lines.append(f"{label}：检查失败（{exc}）")
                continue

            if rel is None:
                preview_lines.append(f"{label}：暂无")
                continue

            tag_key = "prerelease_tag" if only_pre else "release_tag"
            fp_key = "prerelease_fp" if only_pre else "release_fp"
            etag_key = "prerelease_etag" if only_pre else "release_etag"
            body_hash_key = "prerelease_body_hash" if only_pre else "release_body_hash"
            activity_key = "prerelease_activity_at" if only_pre else "release_activity_at"
            if newly_added and not state_entry.get(fp_key):
                state_entry[tag_key] = rel.tag_name
                state_entry[fp_key] = rel.fingerprint()
                state_entry[etag_key] = new_etag or ""
                state_entry[body_hash_key] = rel.body_hash()
                state_entry[activity_key] = rel.latest_activity_iso()
                state_changed = True

            matched, _, _ = match_auto_upload_assets(
                repo,
                rel.assets,
                is_prerelease=rel.prerelease,
                raw_rules=plugin._all_auto_upload_rules(),
                default_scope=cfg.upload.auto_upload_scope,
                exclude_junk=cfg.upload.exclude_junk_files,
                max_file_size_mb=cfg.upload.max_file_size_mb,
                max_files_per_release=cfg.upload.max_auto_files_per_release,
            )
            if matched:
                names = ", ".join(a.name for a in matched)
                preview_lines.append(f"{label}：{rel.tag_name}（命中自动上传：{names}）")
            else:
                preview_lines.append(f"{label}：{rel.tag_name}（附件 {len(rel.assets)} 个，当前无自动上传命中）")

        if state_changed:
            plugin._save_state()

        header = f"✅ 已添加监控仓库：{norm_spec}" if newly_added else f"✅ 已更新仓库规则：{norm_spec}"
        lines = [header]
        if rule_msg:
            lines.append(rule_msg)
        lines.extend(preview_lines)
        return await self._reply(stream_id, "\n".join(lines))

    async def handle_del_repo(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+(?:del|rm|remove|delete|删除)|ghdel)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        if not arg:
            return await self._reply(stream_id, "用法：/gh del <仓库编号|关键词|owner/repo>")

        specs, err = self.resolve_target_specs(arg)
        if err:
            return await self._reply(stream_id, err)

        plugin = self._plugin
        target_spec = plugin._normalize_spec_display(specs[0])
        target_key = target_spec.lower()
        repo, _ = parse_repo_spec(target_spec)

        configured_keys = {s.lower() for s in plugin._configured_repos()}
        if target_key not in configured_keys:
            return await self._reply(stream_id, f"仓库 {target_spec} 不在当前监控列表中。")

        plugin._dynamic_repos_added = [
            r for r in plugin._dynamic_repos_added if plugin._normalize_spec_display(r).lower() != target_key
        ]
        static_keys = {plugin._normalize_spec_display(r).lower() for r in plugin.config.github.repos}
        from_static = target_key in static_keys
        if from_static:
            removed_keys = {plugin._normalize_spec_display(r).lower() for r in plugin._dynamic_repos_removed}
            if target_key not in removed_keys:
                plugin._dynamic_repos_removed.append(target_spec)
        plugin._save_dynamic_repos()

        # 若该仓库已无其他分支仍在监控中，联动清理动态快捷规则
        remaining_repos = {
            parse_repo_spec(s)[0].lower()
            for s in plugin._configured_repos()
            if "/" in s
        }
        removed_rules: list[str] = []
        if repo.lower() not in remaining_repos:
            removed_rules = [
                k for k in list(plugin._dynamic_rules) if k.lower() == repo.lower() or k.lower().startswith(f"{repo.lower()}@")
            ]
            for k in removed_rules:
                del plugin._dynamic_rules[k]
            if removed_rules:
                plugin._save_dynamic_rules()

        msg = f"✅ 已移除监控仓库：{target_spec}"
        if removed_rules:
            msg += f"（同时清理了 {len(removed_rules)} 条快捷规则）"
        if from_static:
            msg += "\n提示：该仓库原本写在 WebUI 配置中，已在本地屏蔽；如需彻底清理可顺手从 WebUI 移除。"
        return await self._reply(stream_id, msg)

    async def handle_list_repos(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, _ = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        specs = self._plugin._configured_repos()
        if not specs:
            return await self._reply(stream_id, "当前尚未配置任何监控仓库。")

        lines = ["📋 已监控的 GitHub 仓库", DIVIDER]
        for idx, spec in enumerate(specs, start=1):
            try:
                repo, branch = parse_repo_spec(spec)
            except ValueError:
                lines.append(f"{idx}. {spec}：⚠️ 格式错误")
                continue
            state_key = f"{repo}@{branch}" if branch else repo
            rel_st = self._plugin._state.get(repo, {})
            com_st = self._plugin._state.get(state_key, {})
            rel_tag = rel_st.get("release_tag") or "-"
            pre_tag = rel_st.get("prerelease_tag") or "-"
            com_sha = (com_st.get("commit_sha") or "")[:7] or "-"
            lines.append(f"{idx}. {spec}")
            lines.append(f"   Release：{rel_tag} | Pre：{pre_tag} | Commit：{com_sha}")
        lines.extend([DIVIDER, "发 /gh help 查看全部指令用法"])
        return await self._reply(stream_id, "\n".join(lines))

    async def handle_self_check(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, _ = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2
        report = await self.build_doctor_report()
        return await self._reply(stream_id, report)

    async def build_doctor_report(self) -> str:
        """生成 /gh doctor 自检报告文本。"""
        plugin = self._plugin
        cfg = plugin.config
        task_alive = plugin._monitor_task is not None and not plugin._monitor_task.done()
        resolved_targets = await plugin._uploader.resolve_target_stream_ids()

        try:
            rl = await asyncio.to_thread(
                fetch_rate_limit_sync,
                token=cfg.github.token,
                timeout=min(10, cfg.github.request_timeout_seconds),
            )
            reset_str = format_unix_time(rl.get("reset"))
            api_status = (
                f"正常（{rl['elapsed_ms']}ms，剩余配额 {rl['remaining']}/{rl['limit']}"
                + (f"，重置：{reset_str}" if reset_str else "")
                + "）"
            )
        except Exception as exc:
            api_status = f"异常（{exc}）"

        specs = plugin._configured_repos()
        modes = []
        if cfg.github.monitor_releases:
            modes.append("Release")
        if cfg.github.monitor_prereleases:
            modes.append("Pre-release")
        if cfg.github.monitor_commits:
            modes.append("Commit")

        wl_users = len([u for u in cfg.command.allowed_user_ids if str(u).strip()])
        limit_mb = cfg.upload.max_file_size_mb
        size_label = f"{limit_mb} MB" if limit_mb > 0 else "不限"
        if plugin._last_poll_at:
            poll_info = f"{format_unix_time(plugin._last_poll_at)}（耗时 {plugin._last_poll_duration_ms or 0}ms）"
            if plugin._last_poll_error:
                poll_info += f" ⚠️ {plugin._last_poll_error}"
        else:
            poll_info = "尚未执行"

        lines = [
            f"🩺 GitHub 监控自检报告 (v{PLUGIN_VERSION})",
            DIVIDER,
            f"插件状态：{'已启用' if cfg.plugin.enabled else '已禁用'} | 后台轮询：{'运行中' if task_alive else '未运行'}",
            f"最近轮询：{poll_info}",
            f"监控模式：{' / '.join(modes) if modes else '全部关闭'}",
            f"检查间隔：{cfg.github.check_interval_seconds} 秒 | Commit 上限：{plugin._get_commit_limit()} 条",
            f"首次初始化推送：{'已开启（建议关闭防刷屏）' if cfg.github.notify_on_first_run else '已关闭'}",
            f"Token：{'已配置' if cfg.github.token.strip() else '未配置（匿名 60 次/小时）'}",
            f"指令白名单：{'仅白名单用户（' + str(wl_users) + ' 人）' if cfg.command.enable_whitelist else '未开启'}",
            f"自动传群文件：{'已开启（' + str(len(plugin._all_auto_upload_rules())) + ' 条规则）' if cfg.upload.auto_upload_enabled else '未开启'} | 传输：{cfg.upload.transfer_mode} | 上限：{size_label}",
            f"AI 更新总结：Release {'开启' if cfg.summary.summarize_releases else '关闭'} | Commit {'开启' if cfg.summary.summarize_commits else '关闭'}"
            + (f" | 最近通道：{plugin._summarizer.last_channel}" if plugin._summarizer.last_channel else "")
            + (f" | ⚠️ 最近失败：{plugin._summarizer.last_error}" if plugin._summarizer.last_error and not plugin._summarizer.last_channel else ""),
            f"推送目标：{len(resolved_targets)} 个可用" if resolved_targets else "推送目标：⚠️ 未配置或解析失败",
            f"GitHub API：{api_status}",
        ]

        # 若配置了群目标文件夹，逐群检查该目录是否可正常解析
        folder_input = cfg.upload.group_folder.strip()
        if folder_input:
            target_groups = await plugin._uploader.resolve_target_group_ids()
            if target_groups:
                folder_parts: list[str] = []
                for gid, _ in target_groups:
                    ok_dir, detail = await plugin._uploader.check_group_folder_status(gid, folder_input)
                    folder_parts.append(f"群 {gid} {'正常' if ok_dir else '⚠️ ' + detail}")
                lines.append("群文件夹检查：" + "；".join(folder_parts))

        # 检查是否存在指向已移出监控列表的无效快捷规则
        configured_repo_names: set[str] = set()
        for spec in specs:
            try:
                r_name, _ = parse_repo_spec(spec)
                configured_repo_names.add(r_name.lower())
            except ValueError:
                continue
        stale_rules = [
            key
            for key in plugin._dynamic_rules
            if key.split("@", 1)[0].strip().lower() not in configured_repo_names
        ]
        if stale_rules:
            lines.append(f"⚠️ 存在 {len(stale_rules)} 条指向未监控仓库的快捷规则：{', '.join(stale_rules)}")

        lines.extend([DIVIDER, "【仓库基线状态】"])
        if not specs:
            lines.append("• 未配置监控仓库")
        else:
            for idx, spec in enumerate(specs, start=1):
                try:
                    repo, branch = parse_repo_spec(spec)
                except ValueError:
                    lines.append(f"{idx}. {spec}：⚠️ 格式错误")
                    continue
                rel_st = plugin._state.get(repo, {})
                com_st = plugin._state.get(f"{repo}@{branch}" if branch else repo, {})
                rel_tag = rel_st.get("release_tag") or "未记录"
                pre_tag = rel_st.get("prerelease_tag") or "未记录"
                com_sha = (com_st.get("commit_sha") or "")[:7] or "未记录"
                lines.append(f"{idx}. {spec}")
                lines.append(f"   Release：{rel_tag} | Pre：{pre_tag} | Commit：{com_sha}")
        return "\n".join(lines)

    async def handle_list_folders(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, group_id, _ = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        target_group_id = await self._plugin._uploader.resolve_group_id_for_stream(stream_id, group_id)
        if not target_group_id:
            return await self._reply(stream_id, "当前会话不是 QQ 群（或无法解析群号），无法查询群文件夹。")

        try:
            folders = await self._plugin._uploader.fetch_group_folders(target_group_id)
        except Exception as exc:
            return await self._reply(stream_id, f"获取群文件夹列表失败：{exc}")

        if not folders:
            return await self._reply(stream_id, "当前群文件根目录下没有任何文件夹。")

        lines = ["📁 当前群文件根目录文件夹", DIVIDER]
        for idx, item in enumerate(folders, start=1):
            lines.append(f"{idx}. {item['folder_name']}")
            lines.append(f"   ID：{item['folder_id']}")
        lines.extend([DIVIDER, "提示：在 WebUI「群文件目标文件夹」直接填中文名称或 ID 均可。"])
        return await self._reply(stream_id, "\n".join(lines))

    async def handle_list_files(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+(?:files|assets)|ghfiles)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        only_prerelease = False
        parts = arg.split()
        if parts and parts[0].lower() in {"pre", "prerelease", "pre-release"}:
            only_prerelease = True
            parts = parts[1:]

        if not parts:
            return await self._reply(stream_id, "请指定仓库编号、关键词或完整名称，例如：/gh files 1 或 /gh files pre 1")

        specs, err = self.resolve_target_specs(parts[0])
        if err:
            return await self._reply(stream_id, err)

        repo, _ = parse_repo_spec(specs[0])
        kind = "Pre-release" if only_prerelease else "正式版 Release"
        try:
            release, _, _ = await asyncio.to_thread(
                fetch_latest_release_sync,
                repo,
                token=self._plugin.config.github.token,
                only_prerelease=only_prerelease,
                timeout=self._plugin.config.github.request_timeout_seconds,
            )
        except Exception as exc:
            return await self._reply(stream_id, f"获取 {repo} 最新 {kind} 附件失败：{exc}")

        if release is None:
            return await self._reply(stream_id, f"仓库 {repo} 暂无 {kind}。")
        if not release.assets:
            return await self._reply(stream_id, f"仓库 {repo} 的 {release.tag_name} 没有任何附件文件。")

        upload_cfg = self._plugin.config.upload
        auto_matched, _, _ = match_auto_upload_assets(
            repo,
            release.assets,
            is_prerelease=release.prerelease,
            raw_rules=self._plugin._all_auto_upload_rules(),
            default_scope=upload_cfg.auto_upload_scope,
            exclude_junk=upload_cfg.exclude_junk_files,
            max_file_size_mb=upload_cfg.max_file_size_mb,
            max_files_per_release=upload_cfg.max_auto_files_per_release,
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
        return await self._reply(stream_id, "\n".join(lines))

    async def handle_download_asset(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, group_id, raw_text = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+dl|ghdl)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        parts = arg.split()
        only_prerelease = False
        if parts and parts[0].lower() in {"pre", "prerelease", "pre-release"}:
            only_prerelease = True
            parts = parts[1:]

        if len(parts) < 2:
            return await self._reply(
                stream_id,
                "用法：/gh dl [pre] <仓库编号|关键词> <文件编号(支持1,2)|关键词>\n例如：/gh dl 1 2 或 /gh dl pre 1 1",
            )

        target_group_id = await self._plugin._uploader.resolve_group_id_for_stream(stream_id, group_id)
        if not target_group_id:
            return await self._reply(stream_id, "当前会话不是 QQ 群（或无法解析群号），无法上传群文件。")

        specs, err = self.resolve_target_specs(parts[0])
        if err:
            return await self._reply(stream_id, err)

        repo, _ = parse_repo_spec(specs[0])
        selector_raw = " ".join(parts[1:]).strip()
        kind = "Pre-release" if only_prerelease else "正式版 Release"
        try:
            release, _, _ = await asyncio.to_thread(
                fetch_latest_release_sync,
                repo,
                token=self._plugin.config.github.token,
                only_prerelease=only_prerelease,
                timeout=self._plugin.config.github.request_timeout_seconds,
            )
        except Exception as exc:
            return await self._reply(stream_id, f"获取 {repo} 最新 {kind} 失败：{exc}")

        if release is None or not release.assets:
            return await self._reply(stream_id, f"仓库 {repo} 最新 {kind} 没有可下载的附件。")

        selected, sel_err = select_assets_from_arg(release.assets, selector_raw)
        if sel_err:
            return await self._reply(stream_id, sel_err)

        commit_sha = await self._plugin._uploader.resolve_fallback_commit_sha(release, assets=selected)
        await self._plugin._uploader.upload_assets_batch(
            release,
            selected,
            group_id=target_group_id,
            stream_id=stream_id,
            commit_sha=commit_sha,
        )
        return True, "ok", 2

    async def handle_manual_check(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self.guard_command(kwargs)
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
            resolved, err = self.resolve_target_specs(arg)
            if err:
                return await self._reply(stream_id, err)
            target_specs = resolved

        result = await self._plugin.check_all_repos(target_specs=target_specs)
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
        return await self._reply(stream_id, summary)

    async def handle_latest_commit(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+commit|ghcommit)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        limit = self._plugin._get_commit_limit()
        repo_arg = ""
        if arg:
            parts = arg.split()
            repo_arg = parts[0]
            if len(parts) >= 2 and parts[1].isdigit():
                limit = max(1, min(20, int(parts[1])))

        specs, err = self.resolve_target_specs(repo_arg)
        if err:
            return await self._reply(stream_id, err)

        sent_any = False
        for raw_spec in specs:
            try:
                repo, branch = parse_repo_spec(raw_spec)
                commits, _, _ = await asyncio.to_thread(
                    fetch_recent_commits_sync,
                    repo,
                    branch=branch,
                    per_page=limit,
                    token=self._plugin.config.github.token,
                    timeout=self._plugin.config.github.request_timeout_seconds,
                )
            except Exception as exc:
                if stream_id:
                    await self._plugin.ctx.send.text(f"查询 {raw_spec} 最新 Commit 失败：{exc}", stream_id)
                continue

            if not commits:
                if stream_id:
                    await self._plugin.ctx.send.text(f"仓库 {raw_spec} 暂无可查询的 Commit。", stream_id)
                continue

            text = format_commits_message(repo, branch, commits[:limit], title="📌 GitHub 最新提交")
            if stream_id:
                await self._plugin.ctx.send.text(text, stream_id)
            sent_any = True

        return True, "ok" if sent_any else "empty", 2

    async def handle_release_query(
        self,
        kwargs: dict[str, Any],
        *,
        only_prerelease: bool,
    ) -> tuple[bool, str, int]:
        ok, stream_id, _, raw_text = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(
            r"^/(?:gh\s+(?:pre-?release|pre|release)|ghrelease|ghpre)\s*",
            "",
            raw_text,
            flags=re.IGNORECASE,
        ).strip()
        specs, err = self.resolve_target_specs(arg)
        if err:
            return await self._reply(stream_id, err)

        seen_repos: set[str] = set()
        label = "Pre-release" if only_prerelease else "正式版 Release"
        for raw_spec in specs:
            try:
                repo, _ = parse_repo_spec(raw_spec)
            except ValueError as exc:
                if stream_id:
                    await self._plugin.ctx.send.text(str(exc), stream_id)
                continue
            if repo in seen_repos:
                continue
            seen_repos.add(repo)

            try:
                release, _, _ = await asyncio.to_thread(
                    fetch_latest_release_sync,
                    repo,
                    token=self._plugin.config.github.token,
                    only_prerelease=only_prerelease,
                    timeout=self._plugin.config.github.request_timeout_seconds,
                )
            except Exception as exc:
                if stream_id:
                    await self._plugin.ctx.send.text(f"查询 {repo} 最新 {label} 失败：{exc}", stream_id)
                continue

            if release is None:
                if stream_id:
                    await self._plugin.ctx.send.text(f"仓库 {repo} 暂无 {label}。", stream_id)
                continue

            title = "🧪 GitHub 最新预发布版本" if only_prerelease else "🚀 GitHub 最新正式版本"
            text = format_release_message(
                release,
                max_body_length=self._plugin.config.github.max_body_length,
                title=title,
            )
            if stream_id:
                await self._plugin.ctx.send.text(text, stream_id)

        return True, "ok", 2

    async def handle_summarize(self, kwargs: dict[str, Any]) -> tuple[bool, str, int]:
        """手动触发 AI 锐评最新 Release / Pre-release / Commit（兼做链路实测指令）。"""
        ok, stream_id, _, raw_text = await self.guard_command(kwargs)
        if not ok:
            return False, "unauthorized", 2

        arg = re.sub(r"^/(?:gh\s+(?:sum|summary|锐评|总结)|ghsum)\s*", "", raw_text, flags=re.IGNORECASE).strip()
        parts = arg.split()
        if not parts:
            return await self._reply(
                stream_id,
                "用法：/gh sum [pre|release|commit] <仓库编号|关键词|owner/repo> [commit条数]\n"
                "例如：/gh sum 1、/gh sum pre LiveContainer、/gh sum commit 1 5",
            )

        mode = "release"
        first = parts[0].lower()
        if first in {"pre", "prerelease", "pre-release"}:
            mode = "prerelease"
            parts = parts[1:]
        elif first in {"release", "rel"}:
            mode = "release"
            parts = parts[1:]
        elif first in {"commit", "commits"}:
            mode = "commit"
            parts = parts[1:]

        if not parts:
            return await self._reply(stream_id, "请指定要锐评的仓库编号、关键词或完整名称。")

        specs, err = self.resolve_target_specs(parts[0])
        if err:
            return await self._reply(stream_id, err)

        repo, branch = parse_repo_spec(specs[0])
        cfg = self._plugin.config

        if mode == "commit":
            limit = self._plugin._get_commit_limit()
            if len(parts) >= 2 and parts[1].isdigit():
                limit = max(1, min(20, int(parts[1])))
            try:
                commits, _, _ = await asyncio.to_thread(
                    fetch_recent_commits_sync,
                    repo,
                    branch=branch,
                    per_page=limit,
                    token=cfg.github.token,
                    timeout=cfg.github.request_timeout_seconds,
                )
            except Exception as exc:
                return await self._reply(stream_id, f"获取 {specs[0]} 最新 Commit 失败：{exc}")
            if not commits:
                return await self._reply(stream_id, f"仓库 {specs[0]} 暂无可总结的 Commit。")

            summary_text, sum_err = await self._plugin._summarizer.summarize_commits(
                repo,
                branch,
                commits[:limit],
                stream_id=stream_id,
            )
            if not summary_text:
                return await self._reply(stream_id, f"生成 Commit 锐评失败：{sum_err}")
            return await self._reply(stream_id, summary_text)

        only_pre = mode == "prerelease"
        label = "Pre-release" if only_pre else "正式版 Release"
        try:
            release, _, _ = await asyncio.to_thread(
                fetch_latest_release_sync,
                repo,
                token=cfg.github.token,
                only_prerelease=only_pre,
                timeout=cfg.github.request_timeout_seconds,
            )
        except Exception as exc:
            return await self._reply(stream_id, f"获取 {repo} 最新 {label} 失败：{exc}")

        if release is None:
            return await self._reply(stream_id, f"仓库 {repo} 暂无 {label}。")

        summary_text, sum_err = await self._plugin._summarizer.summarize_release(
            release,
            stream_id=stream_id,
        )
        if not summary_text:
            return await self._reply(stream_id, f"生成 {label} 锐评失败：{sum_err}")
        return await self._reply(stream_id, summary_text)
