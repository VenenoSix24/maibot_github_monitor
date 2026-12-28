"""SnowLuma 适配器交互：聊天流解析、广播消息与 QQ 群文件上传。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import re
import time
from typing import Any
import uuid

try:
    from .assets import (
        ReleaseAsset,
        build_upload_filename,
        extract_commit_sha_from_text,
        format_file_size,
        has_version_or_commit,
        is_generic_tag,
        match_auto_upload_assets,
    )
    from .github_client import (
        ReleaseInfo,
        download_file_stream_sync,
        fetch_tag_commit_sha_sync,
    )
except ImportError:  # pragma: no cover
    from assets import (
        ReleaseAsset,
        build_upload_filename,
        extract_commit_sha_from_text,
        format_file_size,
        has_version_or_commit,
        is_generic_tag,
        match_auto_upload_assets,
    )
    from github_client import (
        ReleaseInfo,
        download_file_stream_sync,
        fetch_tag_commit_sha_sync,
    )

BASE64_MAX_BYTES = 20 * 1024 * 1024


class UploadTimeoutUnverifiedError(RuntimeError):
    """RPC 超时后轮询群文件仍未确认是否完成。"""


def _assert_snowluma_ok(resp: Any, action_name: str) -> dict[str, Any]:
    """校验 SnowLuma / OneBot 返回体状态，防止业务失败被静默吞掉。"""
    if not isinstance(resp, dict):
        return {}
    status = str(resp.get("status") or "").strip().lower()
    retcode = resp.get("retcode")
    failed_status = status in {"failed", "error"}
    failed_retcode = retcode is not None and str(retcode) not in {"0", ""}
    if failed_status or failed_retcode:
        detail = str(resp.get("wording") or resp.get("message") or resp.get("msg") or "").strip()
        code_part = f"retcode={retcode}" if retcode is not None else f"status={status}"
        raise RuntimeError(f"{action_name} 失败（{code_part}" + (f": {detail}" if detail else "") + "）")
    return resp


def _is_timeout_error(exc: Exception) -> bool:
    """识别 Runner cap.call 30s 超时或标准异步超时异常。"""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    msg = str(exc)
    return "E_TIMEOUT" in msg or "超时" in msg or "timed out" in msg.lower()


class SnowLumaUploader:
    """封装 QQ 群/聊天流解析、消息广播与 SnowLuma 群文件上传流程。"""

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin
        self._active_uploads: set[tuple[str, str]] = set()
        self._folder_cache: dict[tuple[str, str], tuple[str, float]] = {}
        # RPC 超时后核查群文件的重试次数与间隔（秒），方便单测覆盖
        self._timeout_verify_attempts = 3
        self._timeout_verify_interval = 5.0

    def clear_folder_cache(self, group_id: str | None = None) -> None:
        """清理群文件夹 ID 缓存（热更新配置或上传目录报错时调用）。"""
        if group_id is None:
            self._folder_cache.clear()
            return
        for key in [k for k in self._folder_cache if k[0] == group_id]:
            self._folder_cache.pop(key, None)

    async def resolve_group_to_stream(self, gid: str) -> str:
        """将 QQ 群号解析为 MaiBot 聊天流 ID。"""
        ctx = self._plugin.ctx
        try:
            stream = await ctx.chat.get_stream_by_group_id(gid, platform="qq")
            sid = (stream or {}).get("session_id") or (stream or {}).get("stream_id")
            if not sid:
                opened = await ctx.chat.open_session(
                    platform="qq",
                    chat_type="group",
                    group_id=gid,
                )
                sid = (opened or {}).get("stream_id") or (opened or {}).get("session_id")
            return str(sid or "").strip()
        except Exception as exc:
            ctx.logger.error("解析 QQ 群 %s 聊天流失败: %s", gid, exc)
            return ""

    async def resolve_target_stream_ids(self) -> list[str]:
        """汇总去重后的推送目标聊天流 ID（兼容误填纯数字群号）。"""
        cfg = self._plugin.config.notify
        ctx = self._plugin.ctx
        targets: list[str] = []
        seen: set[str] = set()

        def _add(sid: str) -> None:
            sid = sid.strip()
            if sid and sid not in seen:
                seen.add(sid)
                targets.append(sid)

        for raw_sid in cfg.stream_ids:
            sid = str(raw_sid).strip()
            if not sid:
                continue
            if sid.isdigit():
                resolved = await self.resolve_group_to_stream(sid)
                if resolved:
                    _add(resolved)
                else:
                    ctx.logger.warning("无法解析 QQ 群 %s 的聊天流 ID", sid)
            else:
                _add(sid)

        for raw_gid in cfg.qq_group_ids:
            gid = str(raw_gid).strip()
            if not gid:
                continue
            resolved = await self.resolve_group_to_stream(gid)
            if resolved:
                _add(resolved)
            else:
                ctx.logger.warning("无法解析 QQ 群 %s 的聊天流 ID", gid)
        return targets

    async def broadcast_text(self, message: str) -> None:
        """向全部已配置推送目标广播纯文本消息。"""
        ctx = self._plugin.ctx
        stream_ids = await self.resolve_target_stream_ids()
        if not stream_ids:
            ctx.logger.warning("未配置任何推送目标（stream_ids / qq_group_ids），跳过发送")
            return

        for stream_id in stream_ids:
            try:
                ok = await ctx.send.text(message, stream_id)
                if not ok:
                    ctx.logger.warning("向聊天流 %s 推送 GitHub 通知失败", stream_id)
            except Exception as exc:
                ctx.logger.error("向聊天流 %s 发送消息异常: %s", stream_id, exc)

    async def resolve_group_id_for_stream(self, stream_id: str, group_id: str = "") -> str:
        """从指令上下文或聊天流反查 QQ 群号。"""
        if group_id and group_id.isdigit():
            return group_id
        if stream_id:
            if stream_id.isdigit():
                return stream_id
            parts = stream_id.split(":")
            if len(parts) == 3 and parts[2] == "group" and parts[1].isdigit():
                return parts[1]
            try:
                streams = await self._plugin.ctx.chat.get_group_streams(platform="qq")
                for st in streams or []:
                    if not isinstance(st, dict):
                        continue
                    sid = str(st.get("session_id") or st.get("stream_id") or "")
                    if sid == stream_id:
                        gid = str(st.get("group_id") or (st.get("group_info") or {}).get("group_id") or "")
                        if gid.isdigit():
                            return gid
            except Exception as exc:
                self._plugin.ctx.logger.warning("查询群聊流列表以反查群号失败: %s", exc)
        return ""

    async def resolve_target_group_ids(self) -> list[tuple[str, str]]:
        """解析全部推送目标对应的 (group_id, stream_id) 列表。"""
        result: list[tuple[str, str]] = []
        seen_groups: set[str] = set()
        stream_ids = await self.resolve_target_stream_ids()

        for raw_gid in self._plugin.config.notify.qq_group_ids:
            gid = str(raw_gid).strip()
            if gid.isdigit() and gid not in seen_groups:
                seen_groups.add(gid)
                sid = await self.resolve_group_to_stream(gid)
                result.append((gid, sid))

        for sid in stream_ids:
            gid = await self.resolve_group_id_for_stream(sid)
            if gid and gid not in seen_groups:
                seen_groups.add(gid)
                result.append((gid, sid))
        return result

    async def fetch_group_folders(self, group_id: str) -> list[dict[str, str]]:
        """通过 SnowLuma WS 适配器查询群根目录文件夹列表。"""
        resp = await self._plugin.ctx.api.call(
            "adapter.snowluma.action.call_data",
            version="1",
            action_name="get_group_root_files",
            params={"group_id": int(group_id)},
        )
        checked = _assert_snowluma_ok(resp, "get_group_root_files")
        data = checked.get("data") if isinstance(checked.get("data"), dict) else checked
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

    async def fetch_group_file_names(self, group_id: str, folder_id: str = "") -> set[str]:
        """查询群文件根目录或指定文件夹内的文件名集合，用于超时后核实上传结果。"""
        if folder_id:
            action_name = "get_group_files_by_folder"
            params: dict[str, Any] = {"group_id": int(group_id), "folder_id": folder_id}
        else:
            action_name = "get_group_root_files"
            params = {"group_id": int(group_id)}
        resp = await self._plugin.ctx.api.call(
            "adapter.snowluma.action.call_data",
            version="1",
            action_name=action_name,
            params=params,
        )
        checked = _assert_snowluma_ok(resp, action_name)
        data = checked.get("data") if isinstance(checked.get("data"), dict) else checked
        raw_files = data.get("files") if isinstance(data, dict) and isinstance(data.get("files"), list) else []
        names: set[str] = set()
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("file_name") or item.get("name") or "").strip()
            if fname:
                names.add(fname)
        return names

    async def _verify_uploaded_after_timeout(
        self,
        group_id: str,
        final_name: str,
        folder_id: str = "",
    ) -> bool:
        """RPC 30s 超时后短轮询群文件列表，确认 SnowLuma 后台是否已完成上传。"""
        for _ in range(max(1, self._timeout_verify_attempts)):
            if self._timeout_verify_interval > 0:
                await asyncio.sleep(self._timeout_verify_interval)
            try:
                existing = await self.fetch_group_file_names(group_id, folder_id=folder_id)
                if final_name in existing:
                    return True
            except Exception as exc:
                self._plugin.ctx.logger.warning(
                    "超时后核查群文件列表失败 [群 %s, %s]: %s", group_id, final_name, exc
                )
        return False

    async def resolve_group_folder_id(self, group_id: str, folder_input: str) -> str:
        """将群文件夹名称解析为 folder_id（带 5 分钟缓存）；以 / 开头视为直接 ID。"""
        raw = folder_input.strip()
        if not raw or raw.startswith("/"):
            return raw
        cache_key = (group_id, raw)
        cached = self._folder_cache.get(cache_key)
        if cached and (time.monotonic() - cached[1]) < 300:
            return cached[0]
        folders = await self.fetch_group_folders(group_id)
        for item in folders:
            if item["folder_name"] == raw:
                self._folder_cache[cache_key] = (item["folder_id"], time.monotonic())
                return item["folder_id"]
        raise ValueError(
            f"未在群 {group_id} 中找到名为「{raw}」的群文件夹（请确认名称完全一致或发 /gh folders 查看）"
        )

    async def check_group_folder_status(self, group_id: str, folder_input: str) -> tuple[bool, str]:
        """供 /gh doctor 诊断指定群的目标文件夹是否可用。"""
        raw = folder_input.strip()
        if not raw:
            return True, "根目录"
        if raw.startswith("/"):
            return True, f"指定 ID ({raw})"
        try:
            folder_id = await self.resolve_group_folder_id(group_id, raw)
            return True, f"{raw} ({folder_id})"
        except Exception as exc:
            return False, str(exc)

    async def resolve_fallback_commit_sha(
        self,
        release: ReleaseInfo,
        assets: list[ReleaseAsset] | None = None,
    ) -> str:
        """仅在滚动标签且正文未包含 Commit SHA、且存在需要补全后缀的附件时查询回退 SHA。"""
        if not is_generic_tag(release.tag_name):
            return ""
        target_assets = assets if assets is not None else release.assets
        if not any(not has_version_or_commit(a.name, release.tag_name) for a in target_assets):
            return ""
        if extract_commit_sha_from_text(release.name) or extract_commit_sha_from_text(release.body):
            return ""

        commitish = release.target_commitish.strip()
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", commitish):
            return commitish[:7].lower()

        # 滚动标签（如 nightly）的 git tag 常不随 CI 移动，优先查询目标分支 HEAD
        if commitish:
            branch_sha = await asyncio.to_thread(
                fetch_tag_commit_sha_sync,
                release.repo,
                commitish,
                token=self._plugin.config.github.token,
                timeout=min(10, self._plugin.config.github.request_timeout_seconds),
            )
            if branch_sha:
                return branch_sha

        return await asyncio.to_thread(
            fetch_tag_commit_sha_sync,
            release.repo,
            release.tag_name,
            token=self._plugin.config.github.token,
            timeout=min(10, self._plugin.config.github.request_timeout_seconds),
        )

    async def _prepare_transfer_payload(
        self,
        asset: ReleaseAsset,
        *,
        final_name: str,
    ) -> tuple[str, Path | None]:
        """按传输模式准备 file 参数与待清理的本地临时文件路径。"""
        upload_cfg = self._plugin.config.upload
        limit_mb = int(upload_cfg.max_file_size_mb)
        max_bytes = limit_mb * 1024 * 1024 if limit_mb > 0 else 0
        if max_bytes > 0 and asset.size > max_bytes:
            raise ValueError(f"文件体积 {format_file_size(asset.size)} 超过上限 {limit_mb} MB")

        mode = upload_cfg.transfer_mode
        timeout = int(upload_cfg.download_timeout_seconds)
        unique_prefix = uuid.uuid4().hex[:8]

        if mode == "url":
            return asset.download_url, None
        if mode == "shared_dir":
            local_dir = upload_cfg.shared_dir.strip()
            if not local_dir:
                raise ValueError("shared_dir 模式下未配置「MaiBot 共享目录路径」")
            remote_dir = upload_cfg.snowluma_shared_dir.strip() or local_dir
            # 加随机前缀隔离临时文件名，避免多群并发上传同名文件互相覆盖或误删
            temp_name = f"{unique_prefix}_{final_name}"
            temp_local_file = Path(local_dir) / temp_name
            await asyncio.to_thread(
                download_file_stream_sync,
                asset.download_url,
                temp_local_file,
                max_bytes=max_bytes,
                timeout=timeout,
            )
            return f"{remote_dir.rstrip('/')}/{temp_name}", temp_local_file
        if mode == "base64":
            if asset.size > BASE64_MAX_BYTES:
                raise ValueError(
                    f"base64 模式仅支持 ≤20 MB 文件（当前 {format_file_size(asset.size)}），请改用 url 或 shared_dir 模式"
                )
            effective_max = min(max_bytes, BASE64_MAX_BYTES) if max_bytes > 0 else BASE64_MAX_BYTES
            temp_local_file = Path(self._plugin.ctx.paths.runtime_dir) / f"{unique_prefix}_{final_name}"
            try:
                await asyncio.to_thread(
                    download_file_stream_sync,
                    asset.download_url,
                    temp_local_file,
                    max_bytes=effective_max,
                    timeout=timeout,
                )
                encoded = await asyncio.to_thread(
                    lambda p: base64.b64encode(p.read_bytes()).decode("ascii"),
                    temp_local_file,
                )
                return f"base64://{encoded}", None
            finally:
                if temp_local_file.exists():
                    temp_local_file.unlink(missing_ok=True)
        raise ValueError(f"未知的传输模式: {mode}")

    async def upload_asset_to_snowluma(
        self,
        asset: ReleaseAsset,
        *,
        group_id: str,
        final_name: str,
        prepared_file_param: str | None = None,
    ) -> None:
        """按配置的传输模式将单个附件上传至指定 QQ 群文件（可复用已下载好的 file 参数）。"""
        upload_cfg = self._plugin.config.upload
        temp_local_file: Path | None = None

        try:
            if prepared_file_param is not None:
                file_param = prepared_file_param
            else:
                file_param, temp_local_file = await self._prepare_transfer_payload(
                    asset, final_name=final_name
                )

            params: dict[str, Any] = {
                "group_id": int(group_id),
                "file": file_param,
                "name": final_name,
            }
            folder_id = ""
            folder = upload_cfg.group_folder.strip()
            if folder:
                folder_id = await self.resolve_group_folder_id(group_id, folder)
                params["folder"] = folder_id

            try:
                resp = await self._plugin.ctx.api.call(
                    "adapter.snowluma.action.call_data",
                    version="1",
                    action_name="upload_group_file",
                    params=params,
                )
                _assert_snowluma_ok(resp, "upload_group_file")
            except Exception as exc:
                if _is_timeout_error(exc):
                    # Runner cap.call 30s 超时不会中止 SnowLuma 后台上传，轮询群文件确认真实结果
                    if await self._verify_uploaded_after_timeout(group_id, final_name, folder_id=folder_id):
                        self._plugin.ctx.logger.info(
                            "上传请求超时，但核查群文件已存在 [%s -> 群 %s]，视为上传成功",
                            final_name,
                            group_id,
                        )
                        return
                    raise UploadTimeoutUnverifiedError(
                        "上传请求超时，SnowLuma 可能仍在后台传输，请稍后到群文件确认"
                    ) from exc
                if folder:
                    self.clear_folder_cache(group_id)
                raise
        finally:
            if temp_local_file is not None and temp_local_file.exists():
                temp_local_file.unlink(missing_ok=True)

    async def upload_assets_batch(
        self,
        release: ReleaseInfo,
        assets: list[ReleaseAsset],
        *,
        group_id: str,
        stream_id: str,
        commit_sha: str = "",
        prepared_payloads: dict[str, str] | None = None,
    ) -> None:
        """批量上传同仓库多个附件：合并开始提示（默认关闭），上传成功静默，失败必告警。"""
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
                asset_updated_at=asset.updated_at,
                commit_sha=commit_sha,
            )
            self._active_uploads.add(lock_key)
            tasks.append((asset, final_name, lock_key))

        if not tasks:
            return

        ctx = self._plugin.ctx
        try:
            if stream_id and self._plugin.config.upload.notify_uploading:
                if len(tasks) == 1:
                    asset, final_name, _ = tasks[0]
                    notice = f"⬇️ 正在上传群文件：{final_name} ({format_file_size(asset.size)})…"
                else:
                    lines = [f"⬇️ 正在上传 {len(tasks)} 个群文件："]
                    for idx, (asset, final_name, _) in enumerate(tasks, start=1):
                        lines.append(f"{idx}. {final_name} ({format_file_size(asset.size)})")
                    notice = "\n".join(lines)
                await ctx.send.text(notice, stream_id)
                await self._plugin._sleep_send_interval()

            failures: list[str] = []
            for asset, final_name, _ in tasks:
                try:
                    preloaded = (prepared_payloads or {}).get(asset.download_url)
                    await self.upload_asset_to_snowluma(
                        asset,
                        group_id=group_id,
                        final_name=final_name,
                        prepared_file_param=preloaded,
                    )
                except Exception as exc:
                    ctx.logger.error("上传群文件失败 [%s -> 群 %s]: %s", final_name, group_id, exc)
                    failures.append(f"• {final_name}：{exc}")

            if failures and stream_id:
                await ctx.send.text(
                    "❌ 以下群文件上传失败：\n" + "\n".join(failures),
                    stream_id,
                )
        finally:
            for _, _, lock_key in tasks:
                self._active_uploads.discard(lock_key)

    async def auto_upload_release_assets(self, release: ReleaseInfo) -> bool:
        """按自动上传规则筛选并将匹配的 Release 附件上传至全部目标群；多群复用单次下载。"""
        upload_cfg = self._plugin.config.upload
        if not upload_cfg.auto_upload_enabled or not release.assets:
            return False

        matched, skipped, aborted_too_many = match_auto_upload_assets(
            release.repo,
            release.assets,
            is_prerelease=release.prerelease,
            raw_rules=self._plugin._all_auto_upload_rules(),
            default_scope=upload_cfg.auto_upload_scope,
            exclude_junk=upload_cfg.exclude_junk_files,
            max_file_size_mb=upload_cfg.max_file_size_mb,
            max_files_per_release=upload_cfg.max_auto_files_per_release,
        )
        if aborted_too_many:
            await self._plugin._sleep_send_interval()
            await self.broadcast_text(
                f"⚠️ {release.repo} {release.tag_name} 匹配到 {len(matched)} 个自动上传附件，"
                f"超过单次上限（{upload_cfg.max_auto_files_per_release} 个），已中止自动上传，请收紧筛选规则。"
            )
            return True

        acted = False
        if skipped:
            await self._plugin._sleep_send_interval()
            await self.broadcast_text(
                "ℹ️ 以下附件因超过体积上限已跳过：\n" + "\n".join(f"• {s}" for s in skipped)
            )
            acted = True
        if not matched:
            return acted

        targets = await self.resolve_target_group_ids()
        if not targets:
            self._plugin.ctx.logger.warning("自动上传附件时未解析到有效 QQ 群号，跳过上传")
            return acted

        await self._plugin._sleep_send_interval()
        commit_sha = await self.resolve_fallback_commit_sha(release, assets=matched)

        # 多群使用 shared_dir / base64 时先下载一次并在各群间复用，结束后统一清理临时文件
        prepared_payloads: dict[str, str] = {}
        shared_temp_files: list[Path] = []
        if len(targets) > 1 and upload_cfg.transfer_mode in {"shared_dir", "base64"}:
            for asset in matched:
                final_name, _ = build_upload_filename(
                    asset.name,
                    tag_name=release.tag_name,
                    release_name=release.name,
                    release_body=release.body,
                    published_at=release.published_at,
                    asset_updated_at=asset.updated_at,
                    commit_sha=commit_sha,
                )
                try:
                    file_param, temp_file = await self._prepare_transfer_payload(asset, final_name=final_name)
                    prepared_payloads[asset.download_url] = file_param
                    if temp_file is not None:
                        shared_temp_files.append(temp_file)
                except Exception as exc:
                    self._plugin.ctx.logger.warning("预下载附件 %s 失败，将回退逐群重试: %s", final_name, exc)

        try:
            for gid, sid in targets:
                await self.upload_assets_batch(
                    release,
                    matched,
                    group_id=gid,
                    stream_id=sid,
                    commit_sha=commit_sha,
                    prepared_payloads=prepared_payloads or None,
                )
        finally:
            for temp_file in shared_temp_files:
                if temp_file.exists():
                    temp_file.unlink(missing_ok=True)
        return True
