# MaiBot GitHub Release & Commit 监控插件

基于 [MaiBot Plugin SDK](https://github.com/Mai-with-u/maibot-plugin-sdk) 与 [SnowLuma 适配器](https://github.com/Mai-with-u/MaiBot-SnowLuma-Adapter) 开发的自动化监控插件，用于监控指定 GitHub 仓库的正式版 Release、Pre-release（含 `nightly` 等滚动标签）与 Commit 更新，并推送到 QQ 群或自动上传附件至 QQ 群文件。

## 核心功能

- **三路独立监控**：支持分别开关正式版 Release、Pre-release 与 Commit 监控；携带 `ETag`（`If-None-Match`）节省配额，遇网络瞬断轻量重试，配额耗尽自动短路等待重置。
- **滚动标签识别**：对 `nightly` 等通用标签基于标题、发布时间与附件变化计算指纹，避免漏推或重复推送。
- **时序与发送间隔**：同一轮询周期并发采集更新，按实际时间与同仓库因果顺序（Commit → Pre-release → Release）排序并按配置间隔发送，逐条落盘状态避免中断重推。
- **群文件附件上传**：支持手动下载与按通配符规则自动上传，自动补全版本号或短 Commit 后缀，支持群文件夹名称解析、多群单次下载复用与 RPC 超时后群文件核查。
- **AI 人设更新锐评**：推送 Release / Pre-release（或开启 Commit 开关）后，优先调用 `maisaka.reply.generate`（自动降级 `llm.generate`）结合仓库简介与角色卡发送一句简短更新总结；`nightly` 固定正文自动读取增量 Commit。
- **权限控制**：所有指令均受用户 QQ 白名单保护。

## 安装与更新

- **插件市场（推荐）**：收录至官方插件市场后，可在 MaiBot WebUI 插件市场中直接安装与在线更新。
- **Git 克隆安装**：在 MaiBot 的 `plugins/` 目录下克隆本仓库，后续在目录内执行 `git pull` 并重载插件即可保留 `config.toml` 完成更新：
  ```bash
  git clone https://github.com/VenenoSix24/maibot_github_monitor.git
  ```
- **ZIP 压缩包安装**：下载 GitHub Release 发布的 `github_monitor_v*.zip`（或本地运行 `python3 scripts/pack.py` 生成），通过 MaiBot WebUI 导入或覆盖解压到插件目录（包内不含 `config.toml`，不会覆盖已有配置）。

## 可用指令（仅白名单用户可触发）

### 仓库与版本查询
- `/gh list`（别名 `/gh repos`、`/gh 列表`）：列出已监控仓库编号与基线状态
- `/gh add [pre|release] <仓库|GitHub链接> [规则...]`（别名 `/ghadd`）：添加监控仓库并可选绑定自动上传规则（即时校验并静默初始化基线）
- `/gh del <编号|关键词|owner/repo>`（别名 `/ghdel`、`/gh rm`、`/gh remove`）：移除监控仓库并联动清理其快捷上传规则
- `/gh release [编号|关键词|owner/repo]`：查询最新正式版 Release
- `/gh pre [编号|关键词|owner/repo]`：查询最新 Pre-release
- `/gh commit [编号|关键词|owner/repo[@branch]] [条数]`：查询最新 Commit
- `/gh sum [pre|release|commit] <编号|关键词|owner/repo> [条数]`（别名 `/gh summary`、`/gh 锐评`、`/gh 总结`）：手动调用机器人人设锐评最新更新
- `/gh check [编号|关键词|owner/repo]`：手动立即检查更新

### 附件与群文件
- `/gh files [pre] <编号|关键词|owner/repo>`：查看最新 Release / Pre-release 附件列表与自动上传命中标记
- `/gh dl [pre] <编号|关键词|owner/repo> <附件编号(支持1,2)|关键词>`：下载并上传到当前 QQ 群文件
- `/gh rule`：查看当前生效的自动上传规则
- `/gh rule [pre|release] <仓库> <通配符...>`：动态绑定快捷自动上传规则
- `/gh rule del <仓库>`：删除快捷自动上传规则
- `/gh folders`（别名 `/gh folder`、`/gh 文件夹`）：查看当前群根目录文件夹名称与对应 ID

### 自检与帮助
- `/gh doctor`（别名 `/gh status`、`/gh selfcheck`、`/gh 自检`）：自检插件配置、最近轮询状态、GitHub API 配额、推送目标、群文件夹与快捷规则
- `/gh help`（别名 `/gh h`、`/gh 帮助`）：显示指令帮助

## 关键配置说明

插件配置在 MaiBot WebUI 中管理（对应插件目录下的 `config.toml`，更新插件时不会被覆盖）：

- **推送目标（`notify.qq_group_ids` / `notify.stream_ids`）**：二选一即可，两者均支持填写多个并自动合并去重。推送到多个 QQ 群时，直接将所有群号填在「推送 QQ 群号」（换行或逗号分隔），「推送聊天流」留空即可。
- **消息发送间隔（`notify.message_send_interval_seconds`）**：默认 `1.5` 秒（范围 `0`–`30`），用于控制连续推送消息及发完版本通知后上传文件前的间隔。
- **上传提示开关（`upload.notify_uploading`）**：默认关闭（`false`）。上传成功默认静默，开启后会在上传前发送「正在上传群文件」提示；上传失败始终告警。
- **群文件目标文件夹（`upload.group_folder`）**：支持直接填文件夹名称（如 `自动上传_未归类`）或文件夹 ID，留空传至根目录。配置了多个目标群时，各群均需存在同名目录（可用 `/gh doctor` 逐群核查）。
- **单文件体积上限（`upload.max_file_size_mb`）**：默认 `100` MB，填 `0` 表示不限制体积。
- **AI 更新总结（`summary` 分组）**：支持分别开关 `summarize_releases`（默认开启）与 `summarize_commits`（默认关闭），并可自定义 `prompt_instruction`（锐评风格指令）与 `model_name`（留空沿用 MaiBot 默认模型）。

## 自动上传筛选规则示例

在 WebUI「群文件上传设置」→「自动上传筛选规则」中逐行配置，或通过 `/gh rule` 动态添加（两者合并生效；未命中规则的仓库不自动上传）：

```text
*.ipa
MyApp => *.ipa, !*debug*
MyApp@pre => *.ipa
ToolRepo@release => *win*x64*.zip
NoUploadRepo => !*
```

仓库选择器支持精确匹配（`owner/repo`）、短名匹配（`repo`）以及显式通配符（如 `app*`），不支持无边界子串匹配。配置了全局规则（如 `*.ipa`）时，可用 `仓库名 => !*` 或 `仓库名 => off`（支持 `@pre`/`@release`）对单个仓库禁用自动上传。

## 跨容器传输模式

- `url`（默认，无需修改 `docker-compose.yml`）：将下载直链与重命名后的文件名交给 SnowLuma 拉取并上传。
- `shared_dir`（适合大文件或 SnowLuma 无法直拉 URL 时）：在两个容器挂载同一目录（如 `./data/shared-files:/shared-files`），插件下载后传完即删（多群推送时自动复用单次下载）。
- `base64`（无需修改 `docker-compose.yml`，仅支持 ≤20 MB 的小文件）。

## 本地开发、打包与验证

```bash
python3 -B -c "import ast, json, pathlib; [ast.parse(p.read_text()) for p in pathlib.Path('.').glob('*.py')]; json.loads(pathlib.Path('_manifest.json').read_text())"
python3 scripts/pack.py
```
