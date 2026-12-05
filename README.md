# FlowPilot

一个 Windows 上的个人工作流助手：

- 只读监听指定微信群/联系人
- DeepSeek 自动归纳作业、实验、考试、活动、通知
- 官方 QQ 机器人负责交互、摘要确认、待办管理与追踪
- DSH 插件提供悬浮控制面板、13 个原生工具，并自动管理 Python 服务

> 微信只读：只用来读取群消息/附件；不会通过微信 UI 发消息，也不会覆盖剪贴板或抢占前台。所有对话、命令与确认只走 QQ 机器人。

## 前置条件

- Windows 10/11
- 已登录的微信 PC 版（当前适配 4.2.x）
- DSH `0.2.1-rc.3`
- Node.js + npm
- pnpm（`npm install -g pnpm` 或 `corepack enable pnpm`）
- Python 3.11+（推荐 3.13）
- DeepSeek API key
- QQ 开放平台机器人 AppID/Secret

## 一键安装

```powershell
git clone https://github.com/RCBSQ/flowpilot.git
cd flowpilot
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

如果 `dsh` 不在 PATH：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -DshCommand "C:\path\to\dsh.cmd"
```

脚本会：

1. 创建/复用 `.venv` 并安装 `requirements.txt`
2. 从 `.env.example` 创建 `.env`，交互式填写 DeepSeek/QQ 凭据和监控群
3. 在 `dsh-integration/dsh-plugin-flowpilot` 执行 `npm pack`
4. 安装插件到 DSH `web` 与 `headless` profile（并清理旧的 `dsh-plugin-wechat-control`）
5. 写入 `~/.dsh/flowpilot.json`

常用参数：

```powershell
-SkipVenv               # 使用已有 .venv
-SkipHeadless           # 只安装 web profile
-PipIndex <url>         # 指定 pip 镜像
-NoPrompt               # 不交互；保留已有 .env 值
-ForceConfigure         # 重新询问并覆盖已有值
```

安装完成后重启 DSH（或运行 `启动DSH面板.bat`），插件会在启动时检查并拉起 Python 服务。

## 手动安装

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env
```

编辑 `.env` 至少填写：

```ini
DEEPSEEK_API_KEY=...
QQ_APPID=...
QQ_SECRET=...
QQ_OWNER_OPENID=...
WHITELIST=你的群名,你的联系人
```

构建并安装插件：

```powershell
cd dsh-integration\dsh-plugin-flowpilot
npm pack

dsh plugin --profile web add C:\path\to\flowpilot\dsh-integration\dsh-plugin-flowpilot\dsh-plugin-flowpilot-0.3.0.tgz
dsh plugin --profile headless add C:\path\to\flowpilot\dsh-integration\dsh-plugin-flowpilot\dsh-plugin-flowpilot-0.3.0.tgz
```

写入 `%USERPROFILE%\.dsh\flowpilot.json`：

```json
{
  "projectRoot": "C:/path/to/flowpilot",
  "python": "C:/path/to/flowpilot/.venv/Scripts/python.exe",
  "port": 8765,
  "autoStart": true,
  "autoStop": true
}
```

## 从 GitHub Release 安装插件

如果已经有 Python 项目，只想安装 DSH 插件，可从 [v0.3.0](https://github.com/RCBSQ/flowpilot/releases/tag/v0.3.0) 下载：

```text
dsh-plugin-flowpilot-0.3.0.tgz
```

然后：

```powershell
dsh plugin --profile web add C:\path\to\dsh-plugin-flowpilot-0.3.0.tgz
dsh plugin --profile headless add C:\path\to\dsh-plugin-flowpilot-0.3.0.tgz
```

仍然需要 `~/.dsh/flowpilot.json` 指向 Python 项目和 venv。

## 从旧版升级（wqa / 微信助手）

新版插件包名、插件 ID 和 API 路由都已改变。安装新插件前先移除旧包，避免重复注册：

```powershell
dsh plugin --profile web remove dsh-plugin-wechat-control
dsh plugin --profile headless remove dsh-plugin-wechat-control
```

然后把 `%USERPROFILE%\.dsh\wechat-assistant.json` 改名为 `flowpilot.json`（内容不变），或按上面的格式重新写入。`data/` 下的待办、追踪、摘要数据原样保留。

## 使用

- DSH 里打开「FlowPilot」悬浮面板
- 待办页：新增、编辑、详情、AI 完成、删除
- 确认页：勾选摘要事项后选择性确认
- 追踪页：分组、关注点、群/联系人管理
- 摘要页：调整摘要推送节奏
- QQ 命令：`/todo`、`/done`、`/do`、`/track`、`/确认 1,3`
- DSH 原生工具：`flowpilot_health`、`flowpilot_list_todos`、`flowpilot_add_todo` 等 13 个

插件会自动启动 Python 服务；如果服务已在运行，会复用而不会接管。正常退出 DSH 时，插件会停止它启动的服务；强制结束 DSH 可能留下服务。

QQ 机器人对外显示的昵称在 QQ 开放平台后台设置（例如改为 FlowPilot），不在本项目代码里。

## 配置参考

`.env` 关键项：

| 变量 | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek key，只放 `.env` |
| `QQ_APPID` / `QQ_SECRET` | QQ 机器人凭据（唯一交互通道） |
| `QQ_OWNER_OPENID` | 主人 openid；可留空，首条私聊自动配对 |
| `WHITELIST` | 只读监听的群聊/联系人，逗号分隔；不要填文件传输助手 |
| `SUMMARY_CHATS` | 可选；留空表示跟随 `WHITELIST` |
| `SUMMARY_DEBOUNCE_SECONDS` | 摘要安静等待，默认 30 |
| `SUMMARY_MIN_INTERVAL_MINUTES` | 摘要最小间隔，默认 2 |

`~/.dsh/flowpilot.json`：

| 字段 | 默认 | 说明 |
|---|---|---|
| `projectRoot` | — | Python 项目绝对路径 |
| `python` | `<projectRoot>/.venv/Scripts/python.exe` | 解释器 |
| `port` | 8765 | 控制 API 端口 |
| `autoStart` | true | DSH 启动时自动拉起服务 |
| `autoStop` | true | DSH 正常退出时停止自己启动的服务 |

也可用环境变量覆盖：`FLOWPILOT_PROJECT`、`FLOWPILOT_PYTHON`、`FLOWPILOT_CONTROL_FILE`、`FLOWPILOT_DSH_CONFIG`、`FLOWPILOT_PORT`。

## 排错

**DSH 版本不匹配**

插件 peer 目标为 DSH `0.2.1-rc.3`。其他版本会拒绝加载，需升级/降级 DSH，或修改插件 `package.json` 的 peer 后重新打包。

**pnpm 缺失**

```powershell
npm install -g pnpm
```

**DSH 找不到**

安装脚本加 `-DshCommand "C:\path\to\dsh.cmd"`，或把 DSH 加入 PATH。

**8765 端口被占用**

```powershell
netstat -ano | findstr :8765
```

停止占用进程后再启动 DSH。

**服务启动失败**

查看 `data\agent.log`。常见原因：微信未登录、数据库权限不足（`WinError 5`）、微信升级后需要重新体检。

```powershell
.venv\Scripts\python main.py --doctor
```

**强制结束 DSH 后服务仍在**

```powershell
netstat -ano | findstr :8765
taskkill /PID <pid> /F
```

**摘要/QQ 不工作**

检查 `.env` 的 QQ 凭据、owner openid；首次私聊会自动配对。DeepSeek key 缺失时摘要和自然语言不可用。

**面板打不开或提示 403**

确认没有同时安装旧、新两个插件：

```powershell
dsh plugin --profile web list
```

应当只有 `dsh-plugin-flowpilot`。

## 数据与安全

- `.env`、`data/`、微信数据库副本、日志、token 不会提交到 Git
- 控制 API 只监听 `127.0.0.1`，需要本地 token
- DSH 插件通过同源代理访问，不会把 token 放进 iframe
- 日志与摘要包含课程群内容，请按需保留/清理
- 跨电脑迁移时，手动复制 `.env`（安全传输）和 `data/todos.json`、`data/tracked_chats.json` 等需要保留的文件；微信数据库每台机器各自读取

## 卸载

```powershell
dsh plugin --profile web remove dsh-plugin-flowpilot
dsh plugin --profile headless remove dsh-plugin-flowpilot
```

删除 `~/.dsh/flowpilot.json`。如需彻底清理，再删除项目中的 `data/` 和 `.venv/`。

## 项目结构

```text
main.py                # 服务入口（监听、QQ、摘要、控制 API）
summarizer.py          # 分组化摘要
digest_pending.py      # 摘要编号与选择性确认
control_api.py         # localhost 控制 API
control_ui.html        # 控制面板
dsh-integration/       # DSH 插件源码（dsh-plugin-flowpilot）
install.ps1            # 一键安装
```
