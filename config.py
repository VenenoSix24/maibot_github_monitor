"""插件配置模型与 Pydantic v1/v2 兼容校验器。"""

from __future__ import annotations

import re
from typing import Any, Literal

import pydantic
from maibot_sdk import Field, PluginConfigBase

PLUGIN_VERSION = "1.11.0"


def _coerce_str_list(value: Any) -> Any:
    """兼容 WebUI 提交单个字符串或整数，避免触发 list_type 校验失败。"""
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
    """兼容 Pydantic v1（validator）与 v2（field_validator）。"""
    fv = getattr(pydantic, "field_validator", None)
    if fv is not None:
        return fv(*field_names, mode="before")
    return pydantic.validator(*field_names, pre=True, allow_reuse=True)


class PluginSection(PluginConfigBase):
    """插件基础设置。"""

    __ui_label__ = "插件设置"
    __ui_order__ = 1

    config_version: str = Field(default=PLUGIN_VERSION, description="配置版本")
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
        description="可选：通过 WebUI 下拉选择聊天流（与下方「推送 QQ 群号」二选一即可，两者均支持填多个并自动合并去重）",
        json_schema_extra={"label": "推送聊天流（可选）", "x-widget": "chat-stream"},
    )
    qq_group_ids: list[str] = Field(
        default_factory=list,
        description="推荐：直接填写接收定时推送的 QQ 群号，支持填多个（换行或逗号分隔，例如 123456789）",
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


class SummarySection(PluginConfigBase):
    """AI 人设更新锐评设置。"""

    __ui_label__ = "AI 更新总结设置"
    __ui_order__ = 6

    summarize_releases: bool = Field(
        default=True,
        description="推送新 Release / Pre-release（及上传群文件）后，由机器人按自身人设发送一句简短更新总结",
        json_schema_extra={"label": "为 Release 生成总结"},
    )
    summarize_commits: bool = Field(
        default=False,
        description="推送新 Commit 后，由机器人按自身人设发送一句简短更新总结",
        json_schema_extra={"label": "为 Commit 生成总结"},
    )
    prompt_instruction: str = Field(
        default=(
            "用你平时的说话风格和人设，用 1～2 句话简短锐评这次更新的核心变化或重点功能。"
            "严格控制在 80 字以内，不要长篇大论，不要分点罗列，不要使用 Markdown 格式，不要重复版本号和网址。"
        ),
        description="用于约束机器人锐评风格与字数的指令（留空使用内置默认指令）",
        json_schema_extra={"label": "锐评风格指令"},
    )
    model_name: str = Field(
        default="",
        description="可选：指定用于生成总结的模型名称（留空沿用 MaiBot 默认模型配置）",
        json_schema_extra={"label": "指定模型（可选）"},
    )
    timeout_seconds: int = Field(
        default=45,
        ge=10,
        le=180,
        description="调用 AI 生成总结的超时时间（秒）",
        json_schema_extra={"label": "总结超时（秒）"},
    )


class GitHubMonitorConfig(PluginConfigBase):
    """插件完整配置。"""

    plugin: PluginSection = Field(default_factory=PluginSection)
    github: GitHubSection = Field(default_factory=GitHubSection)
    notify: NotifySection = Field(default_factory=NotifySection)
    upload: UploadSection = Field(default_factory=UploadSection)
    command: CommandSection = Field(default_factory=CommandSection)
    summary: SummarySection = Field(default_factory=SummarySection)
