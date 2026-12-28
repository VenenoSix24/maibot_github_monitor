# MaiBot GitHub Release & Commit 监控插件

基于 [MaiBot Plugin SDK](https://github.com/Mai-with-u/maibot-plugin-sdk) 与 [SnowLuma 适配器](https://github.com/Mai-with-u/MaiBot-SnowLuma-Adapter) 开发的自动化监控插件，用于监控指定 GitHub 仓库的正式版 Release、Pre-release（含 `nightly` 等滚动标签）与 Commit 更新，并推送到 QQ 群或自动上传附件至 QQ 群文件。

## 核心功能

- **三路独立监控**：支持分别开关正式版 Release、Pre-release 与 Commit 监控；携带 `ETag`（`If-None-Match`）节省 API 配额。
- **滚动标签识别**：对 `nightly` 等通用标签基于标题、发布时间与附件变化计算指纹，避免漏推或重复推送。
- **时序与发送间隔**：同一轮询周期收集全部事件，按实际时间排序（同时间按 Commit → Pre-release → Release），并按配置间隔依次发送。
- **群文件附件上传**：支持手动下载与按通配符规则自动上传，自动补全版本号或短 Commit 后缀，支持通过群文件夹名称或 ID 指定目录。
- **权限控制**：所有指令均受用户 QQ 白名单保护。

## 可用指令（仅白名单用户可触发）

### 仓库与版本查询
- `/gh list`（别名 `/gh repos`、`/gh 列表`）：列出已监控仓库编号与基线状态
- `/gh release [编号|关键词|owner/repo]`：查询最新正式版 Release
- `/gh pre [编号|关键词|owner/repo]`：查询最新 Pre-release
- `/gh commit [编号|关键词|owner/repo[@branch]] [条数]`：查询最新 Commit
- `/gh check [编号|关键词|owner/repo]`：手动立即检查更新

### 附件与群文件
- `/gh files [pre] <编号|关键词|owner/repo>`：查看最新 Release / Pre-release 附件列表与自动上传命中标记
- `/gh dl [pre] <编号|关键词|owner/repo> <附件编号(支持1,2)|关键词>`：下载并上传到当前 QQ 群文件
- `/gh rule`：查看当前生效的自动上传规则
- `/gh rule [pre|release] <仓库> <通配符...>`：动态绑定快捷自动上传规则
- `/gh rule del <仓库>`：删除快捷自动上传规则
- `/gh folders`（别名 `/gh folder`、`/gh 文件夹`）：查看当前群根目录文件夹名称与对应 ID

### 自检与帮助
- `/gh doctor`（别名 `/gh status`、`/gh selfcheck`、`/gh 自检`）：自检插件配置、GitHub API 配额、推送目标与上传配置
- `/gh help`（别名 `/gh h`、`/gh 帮助`）：显示指令帮助

## 关键配置说明

插件配置在 MaiBot WebUI 中管理（对应 `plugins/github_monitor/config.toml`，增量升级不会被覆盖）：

- **消息发送间隔（`notify.message_send_interval_seconds`）**：默认 `1.5` 秒（范围 `0`–`30`），用于控制连续推送消息及发完版本通知后上传文件前的间隔。
- **上传提示开关（`upload.notify_uploading`）**：默认关闭（`false`）。上传成功默认静默，开启后会在上传前发送「正在上传群文件」提示；上传失败始终告警。
- **群文件目标文件夹（`upload.group_folder`）**：支持直接填文件夹名称（如 `自动上传_未归类`）或文件夹 ID，留空传至根目录。可通过 `/gh folders` 查询当前群可用目录。
- **单文件体积上限（`upload.max_file_size_mb`）**：默认 `100` MB，填 `0` 表示不限制体积。

## 自动上传筛选规则示例

在 WebUI「群文件上传设置」→「自动上传筛选规则」中逐行配置，或通过 `/gh rule` 动态添加（两者合并生效；未命中规则的仓库不自动上传）：

```text
*.ipa
MyApp => *.ipa, !*debug*
MyApp@pre => *.ipa
ToolRepo@release => *win*x64*.zip
```

## 跨容器传输模式

- `url`（默认，无需修改 `docker-compose.yml`）：将下载直链与重命名后的文件名交给 SnowLuma 拉取并上传。
- `shared_dir`（适合大文件或 SnowLuma 无法直拉 URL 时）：在两个容器挂载同一目录（如 `./data/shared-files:/shared-files`），插件下载后传完即删。
- `base64`（无需修改 `docker-compose.yml`，适合 ≤20 MB 的小文件）。

## 本地开发与验证

```bash
python3 -B -c "import ast, json, pathlib; ast.parse(pathlib.Path('plugin.py').read_text()); ast.parse(pathlib.Path('assets.py').read_text()); json.loads(pathlib.Path('_manifest.json').read_text())"
uv run --with pydantic python3 -B -m unittest discover -s tests -v
```
