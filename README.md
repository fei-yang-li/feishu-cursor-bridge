# Feishu ↔ Cursor Agent Bridge

通过飞书（手机/桌面）远程驱动这台开发机上的 **headless cursor-agent**：在飞书里发需求，
agent 在本机仓库里干活，结果实时回传到飞书；遇到风险操作（删文件、`git push`、装包、联网、
MCP 调用等）会推送**审批卡片**到你手机，点「允许 / 拒绝」即可，无需守在电脑前。

```
 飞书(手机)  ──WebSocket长连接──►  bridge.py  ──spawn──►  cursor-agent -p --output-format stream-json
   你发需求                          │  会话映射                    │  beforeShellExecution /
   点 允许/拒绝  ◄──消息/卡片──       │  审批broker(unix socket)     ▼  beforeMCPExecution / preToolUse
                                                          ~/.cursor/hooks/bridge_approve.py
                                                          → 问 broker → 发飞书卡片 → 阻塞等你点 → allow/deny
```

- 长连接模式：本机在 NAT 后面也能用，**无需公网 IP / 回调地址**。
- 多轮上下文：每个飞书会话对应一个持久的 cursor 会话（`create-chat` + `--resume`）。
- 审批：基于 Cursor Hooks 的同步阻塞机制，把「确认/允许」转发到飞书。

---

## 0. 快速开始（CLI）

依赖：`python3` (>=3.9)、`cursor-agent`(Cursor CLI)、`lark-oapi`。

```bash
# 方式 A：装成命令（推荐）
pip install .          # 提供 `feishu-cursor` 命令
feishu-cursor init                   # 交互式：填凭证 + 安装钩子 + 自检
feishu-cursor start                  # 后台常驻（带自动重启守护）
feishu-cursor status                 # 看状态
feishu-cursor logs -f                # 看日志
feishu-cursor stop                   # 停止

# 方式 B：免安装，直接用模块（等价）
pip install lark-oapi python-dotenv
python3 -m feishu_bridge init
python3 -m feishu_bridge start
```

CLI 子命令：`init` `start` `stop` `restart` `status` `logs` `doctor` `models` `install-hooks` `run`。
配置与状态默认放在 `~/.feishu_cursor_bridge/`（可用 `FEISHU_CURSOR_HOME` 覆盖）。
`feishu-cursor doctor` 会逐项检查依赖、凭证有效性、钩子是否装好。

先完成下面第 1、2 节拿到凭证，再 `init`。

---

## 1. 飞书自建应用配置

在[飞书开放平台](https://open.feishu.cn/app) 打开你的自建应用（或新建一个），确认以下设置：

### 1.1 机器人能力
「添加应用能力」→ 启用 **机器人 / Bot**。

### 1.2 权限（Scopes）
「权限管理」中开通并发布：
- `im:message`（读取与发送单聊/群消息）
- `im:message:send_as_bot`（以机器人身份发消息）
- 接收消息相关：`im:message.p2p_msg` / `im:message.group_msg`（按需）

### 1.3 事件订阅 —— 选「使用长连接接收事件」
「事件与回调」→「事件配置」：
- **订阅方式选「长连接」**（不要填回调 URL）。
- 添加事件：**接收消息 `im.message.receive_v1`**。

### 1.4 卡片回调 —— 长连接
「事件与回调」→「回调配置」：
- 回调方式同样选 **长连接**。
- 这样卡片按钮点击会以 `card.action.trigger` 通过长连接下发。
  > 注意：`lark-oapi` 1.6.7 在长连接下有丢弃 CARD 帧的 bug；本项目已在
  > `lark_patch.py` 里运行时热修复，无需改动已安装的包。

### 1.5 版本发布
配置改动后记得「创建版本并发布」，否则权限/事件不生效。

### 1.6 拿到凭证
「凭证与基础信息」→ App ID / App Secret，`feishu-cursor init` 时填入。

---

## 2. 获取 CURSOR_API_KEY

到 [Cursor Dashboard → Integrations](https://cursor.com/dashboard/integrations) 生成
一个 API Key（或团队 service-account key），`feishu-cursor init` 时填入。headless agent
用它鉴权（无需 `cursor-agent login`）。

---

## 3. 配置 + 启动（CLI）

```bash
# 在你希望 agent 操作的【仓库目录】下运行（workspace 默认取当前目录）
cd /path/to/your/repo
feishu-cursor init        # 按提示输入 App ID/Secret、Cursor Key，自动装钩子并自检
feishu-cursor start       # 后台常驻
```

`init` 会把配置写到 `~/.feishu_cursor_bridge/config.env`（权限 600），并安装审批钩子到
`~/.cursor/`。强烈建议把你自己的飞书 `open_id` 设进 `ALLOWED_OPEN_IDS`（`init` 时
`--allow-open-id`，或编辑 config.env），只允许你本人驱动。不填则「首次信任」：锁定第一个
发消息的人。不知道 open_id？先 start，发一条消息，`feishu-cursor logs` 里会打印
`locked bridge to first user open_id=...`，再填进配置并 `feishu-cursor restart`。

看到日志里 `connected to wss://...` 即长连接成功。给机器人发消息即可（单聊直接发；
群里 @机器人）。

非交互式部署（脚本/CI）：
```bash
feishu-cursor init --non-interactive \
  --app-id cli_xxx --app-secret xxx --cursor-key crsr_xxx \
  --workspace /path/to/repo --allow-open-id ou_xxx
feishu-cursor start
```

---

## 4. 使用

直接发需求文字，例如「帮我把 cyberorigin_bench.py 里的 X 重构成 Y 并跑测试」。
agent 会开始执行，过程中的关键步骤（运行命令、改文件）和最终结果回传到飞书。

指令：
| 指令 | 作用 |
|---|---|
| `（任意文字）` | 作为需求交给 agent |
| `/new` | 新开会话（清空上下文） |
| `/stop` | 中断当前运行 |
| `/status` | 查看会话 / 模式 / 模型 / 是否运行中 |
| `/mode smart\|ask\|yolo` | 设置审批模式 |
| `/model <name>` | 设置模型（如 `auto`、`sonnet-4.5`） |
| `/help` | 帮助 |

审批：风险操作会弹审批卡片，点 **✅允许 / ⛔拒绝 / ⚡本会话全允许**；
也可直接回复 `yes` / `no`。

权限模式：
- **smart**（默认）：只读/安全命令自动放行；风险命令（删除、`git push`、装包、联网、
  `sudo`、重定向写文件等）、MCP 调用、删除文件 → 弹飞书审批。
- **ask**：所有 shell/MCP/删除都问你。
- **yolo**：全部自动放行，不打扰（最快、最不安全）。

---

## 5. 工作原理（审批 hooks）

`feishu-cursor init`（或 `install-hooks`）会自动安装并**合并**到用户级（全局）：
- `~/.cursor/hooks.json`（保留你已有的钩子，只增/更新本项目的 3 个条目）
- `~/.cursor/hooks/bridge_approve.py`

钩子在 `beforeShellExecution` / `beforeMCPExecution` / `preToolUse(Delete)` 触发。
**只有当进程是 bridge 拉起的**（环境变量 `FEISHU_BRIDGE_SOCK` / `FEISHU_BRIDGE_CHAT`
存在）时，钩子才会把请求转发给 bridge 的审批 broker；否则直接 `{"continue": true}`
放行，**不影响你平时在 IDE / 终端里正常使用 Cursor**。卸载用 `feishu-cursor uninstall-hooks`。

---

## 6. 在新机器上部署（一分钟）

```bash
git clone <repo> && cd feishu-cursor-bridge   # 或仅拷贝 feishu_bridge/ 目录
pip install .                                  # 装出 feishu-cursor 命令
cd /path/to/your/repo                          # 进入要让 agent 操作的仓库
feishu-cursor init                             # 填同一套 App 凭证 + Cursor Key
feishu-cursor doctor                           # 全绿即可
feishu-cursor start
```
飞书侧 App 配置（事件/回调长连接、权限、发布）是一次性的，新机器复用同一个 App 即可，
无需重配。
> 注意：飞书长连接不保证把消息投递给指定连接，**多台机器同时在线请各用一个独立的飞书自建应用**（各自 bot），否则消息可能跑到别的机器。

---

## 7. 安全建议

- 设置 `ALLOWED_OPEN_IDS`，只允许本人驱动。
- 保持 `smart` 模式；`yolo` 会让 agent 在本机无人值守地执行任意命令。
- 配置文件 `~/.feishu_cursor_bridge/config.env`（权限 600）含密钥，**不要提交/外泄**。
- bridge 在本机以你的用户权限执行命令，等同于你亲自在终端跑——请只让信任的人接触机器人。

---

## 8. 在 Windows 上运行

本项目同时兼容 **Windows / macOS / Linux**，命令与配置完全一致：

```powershell
# PowerShell（Windows 10+，Python ≥ 3.9）
pip install .
feishu-cursor init       # 交互式：填凭证 + 安装钩子 + 自检
feishu-cursor start      # 后台常驻
feishu-cursor status
feishu-cursor logs -f
feishu-cursor stop
```

跨平台细节（均自动处理，无需额外配置）：

- **审批通道**：Unix/macOS 用 Unix domain socket；Windows 自动改用本机回环
  TCP（`tcp://127.0.0.1:<随机端口>`，仅监听 `127.0.0.1`，不对外暴露）。
- **后台守护 / 进程管理**：Unix 用进程组 + POSIX 信号；Windows 用
  `CREATE_NEW_PROCESS_GROUP` / `DETACHED_PROCESS` 启动、`taskkill /T` 结束整棵进程树，
  `feishu-cursor stop` / `/stop` 中断同样可用。
- **审批钩子**：安装到 `%USERPROFILE%\.cursor\`，`hooks.json` 中用当前 Python 解释器
  绝对路径调用（不再依赖 `python3`）。
- **日志跟随**：`feishu-cursor logs -f` 内置纯 Python 实现，无需 `tail`。
- **cursor-agent**：自动通过 `PATH`/`PATHEXT` 解析 `.exe`/`.cmd` 启动器。
- **彩色输出**：建议使用 Windows Terminal；老式控制台会自动回退为无色标记。

提示：Windows 上请确保 `cursor-agent`（Cursor CLI）已加入 `PATH`，用
`feishu-cursor doctor` 自检即可看到是否就绪。

---

## 9. 排错

先跑 `feishu-cursor doctor` 一键自检；日志用 `feishu-cursor logs -f`。

- **收不到消息**：确认事件订阅选了「长连接」且发布了版本；确认机器人有 `im:message` 权限；
  群里需要 @机器人。
- **卡片点了没反应/报错**：确认 **「回调配置」也选了长连接**（与「事件配置」分开设置）并发布；
  本项目的 `lark_patch` 已处理 SDK 的 CARD 帧 bug。仍异常时可直接回复 `yes`/`no` 兜底。
- **agent 不执行/报未登录**：`feishu-cursor doctor` 看 Cursor key 是否有效；运行日志在
  `~/.feishu_cursor_bridge/state/logs/run_*.jsonl`（含 stream-json 原始输出与 stderr）。
- **审批一直超时**：调大 `APPROVAL_TIMEOUT`（`config.env`）；钩子 `timeout` 默认 3600 秒。
- **状态/进程**：`feishu-cursor status` 看守护是否在跑；`feishu-cursor restart` 重启。
- **想看钩子是否生效**：也可在 Cursor 的 Output → Hooks 频道查看。
