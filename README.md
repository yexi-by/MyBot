# MyBot

运行在 QQ 环境中的自主对话智能体服务。NapCat 提供 OneBot v11 协议接入与动作执行；MyBot 统一管理模型路由、会话上下文、群级工具授权、持久化工作区与多模态扩展。默认示例人格为「耄耋」。

群聊与私聊消息仅作为上下文输入，智能体自主决定是否回应及调用何种工具。普通模型回复正文仅保留在内部上下文中，只有显式调用 `qq__send_message` 才会向 QQ 发送消息；主动静默时输出 `本轮不发言。`。

## 核心机制

### 会话与权限模型

- **会话隔离与唤醒**：以 `机器人账号 + 群/私聊 + 群号/私聊对象` 为会话标识。群聊通过 `@机器人`、引用机器人消息或命中关键词唤醒，同一群成员共享该群会话；私聊启用后逐条唤醒。
- **群级授权**：权限仅按群或统一私聊策略配置（分类开关、单工具覆盖、参数约束、`allow_at_all`、跨群/跨私聊目标白名单），不设个人角色特权。WebUI 支持跨会话复制或按模块批量应用配置。
- **有界内存状态**：会话上下文驻留内存（默认上限 `max_retained_sessions = 100`、`max_retained_bytes = 1 GiB`，按 LRU 回收空闲会话，进程重启清空）。WebUI「上下文」页可实时查看各轮输入、内部正文、工具调用轨迹与压缩摘要，支持随时停止当前轮次或重置上下文。

### 模型路由与上下文管理

- **连接与模型解耦**：`[providers.<id>]` 仅配置连接（`responses` 或 `chat_completions` 协议、`base_url`、密钥、代理、并发上限 `max_concurrent_requests`、配额冷却 `quota_cooldown_seconds`、SSE 流式及空闲超时 `idle_timeout`、自动重试 `max_retries`）；各会话独立配置主模型、备选回落模型链 `fallback_models`、输入模态与上下文策略 `[*.context]`。按 `(provider, endpoint, protocol, model)` 独立熔断，日配额耗尽或流式限流自动切换回落模型。
- **三层上下文减压与压缩**：
  - **Tier 0 入库溢写**：超长工具输出在入库前截断为首尾预览并转存至会话级有界 LRU 缓冲（`qq__read_spill` 分段回读），热缓存期严格 Append-Only。
  - **Tier 1 冷缓存瘦身**：缓存变冷（默认 `cache_cold_seconds = 3600`）且上下文占比超过 40% 后，以零模型开销幂等折叠历史工具回执、卸载旧轮次内联媒体并清理纯明文推理负载。
  - **Tier 2 统一 Epoch 压缩**：轮内超 `context.trigger_percent`（默认 `80%`）时，固定 `[system, latest_knowledge]` 前缀并按条目边界分块摘要至 `context.target_percent`（默认 `35%`）。
- **执行调度**：单轮不设模型请求次数或消息发送次数硬上限；同批连续只读工具自动并发执行；轮次执行期间同会话新到达的唤醒消息在步骤边界实时并入；内置无进展循环防卫拦截。

### 能力与工具目录

工具参数 Schema 与权限控制共用同一定义。顶层工具表在会话期间严格静态不变，扩展工具通过静态代理 `qq__search_tools` 与 `qq__call_tool` 按需检索和调用，超长输出通过 `qq__read_spill` 分段读取，最大化上游 KV 前缀缓存命中率。

| 分类 / 配置段 | 核心工具 | 能力说明 |
| :--- | :--- | :--- |
| **QQ 基础与扩展**<br>(`messages` / `members` / `groups` 等) | 核心工具（`qq__send_message`、`qq__get_history`、`qq__search_history`、`qq__get_message`、`qq__get_forward_messages`、`qq__read_media`、`qq__save_media_to_workspace`、`qq__get_group_info`、`qq__get_group_member_info`、`qq__get_group_member_list`、`qq__set_msg_emoji_like`、`qq__delete_msg`、`qq__get_stranger_info`、`qq__get_essence_msg_list`、`qq__get_group_notice`、`qq__get_group_root_files`、`qq__get_ai_characters`）+ 静态元工具 `qq__search_tools` / `qq__call_tool` / `qq__read_spill` | 高频核心工具常驻，其余群管、公告、待办、相册、群文件、戳一戳、AI 语音等扩展动作在工具总量超过 32 时按需折叠，通过 `qq__search_tools` 查参数并经 `qq__call_tool` 执行。`qq__search_history` 支持按关键词、发送者与北京时间范围检索本地归档记录并追溯原始消息。 |
| **长期记忆**<br>(`memory` / `[memory]`) | `memory__search` / `read` / `write` / `delete` | 按群聊与私聊严格隔离持久化存储 Markdown 记忆与 SQLite FTS5 全文检索（默认位于 `<workspace>/.memory`，支持 `memory.root` 独立挂载且禁止 `workspace__*` 工具直接读写或被清理误删）。主子代理按会话权限共享维护，WebUI「长期记忆」页支持按会话查看、编辑、冲突对比与删除。 |
| **共享工作区**<br>(`[workspace]`) | `workspace__read_file` / `read_media` / `write_file` / `edit_file` / `list_files` / `search_files` / `delete_path` / `exec` | 单容器持久化共享目录（默认软上限 50 GB），支持 UTF-8 行号/字节分页读写、原生多模态媒体读取、精确片段替换、正则搜索及洁净环境变量子进程执行。详见 [共享工作区说明](docs/workspace.md)。 |
| **后台子代理**<br>(`subagent`) | `subagent__spawn` / `list` / `inspect` / `send` / `notify_parent` / `cancel` | 支持独立工程模型、思考等级、输入模态继承/覆写、独立回落链（`inherit_session_fallbacks`）与静态能力说明（`capability_note`）；支持携带原始消息、引用链、工作区路径、生成媒体与项目目录（`work_dir`）无损交接；支持非阻塞阶段汇报与 `waiting_input` 挂起澄清（立即释放并发槽，回复后在原上下文无缝续跑）。 |
| **按需与自建技能**<br>(`skills`) | `skill__load` / `list` / `save` / `delete` | 双源发现维护者只读预设技能（`config/skills/`，严格优先且不可覆盖）与模型自建技能（`workspace/skills/`，可附带可复用脚本与参考文档）。支持自主创建、修订、合并与删除，每次变更自动写入 `.skill_history/` 轻量快照；热会话不因自建技能变动改写系统提示，WebUI「提示词」页支持分组管理、行级差异对照与可逆版本回滚。 |
| **定时提醒**<br>(`timer`) | `timer__schedule` / `list` / `cancel` | 有界内存定时唤醒任务（重启清空）。 |
| **图像生成**<br>(`[image]`) | `image__generate` | 支持文生图与结合会话图片/头像/工作区图片的改图；兼容 `openai_images`、`chat_completions`、`responses`、`gemini`、`xai_images`、`ark_images`、`dashscope` 七种协议，WebUI 支持端点预览与在线测试。 |
| **MCP 扩展**<br>(`[mcp.<id>]`) | `<server>__*` | 支持 `stdio` 与 `streamable_http` 接入外部 MCP 服务，按服务分类、具体工具及参数规则授权。 |

## 快速开始

### 本地开发

依赖 Python 3.14、`uv`、Node.js 26 与 `npm`。

```powershell
uv sync --locked
Copy-Item -Recurse config.example config   # 仅首次初始化本地配置时执行
uv run --locked python -m mybot --config config/mybot.toml
```

- **WebUI 与接入端口**：默认监听 `6055`（同时承载控制台页面、API 与 NapCat 接入）。前端独立开发可执行 `npm --prefix webui ci && npm --prefix webui run dev`（默认将 `/api` 代理至 `6056`，后端配合 `--port 6056` 启动）。
- **NapCat 配置**：使用反向 WebSocket 连接 `ws://<mybot-host>:6055/napcat/ws`，消息格式设为 `array`，填写与 `napcat.token` 一致的 Bearer Token（空 Token 拒绝接入）。接口清单锁定 NapCat `v4.18.41`。
- **控制台鉴权与配置写回**：可在「设置 → 控制台服务」配置 `server.auth_token` 启用登录口令保护。TOML 配置修改自动增量保存（`Ctrl+S` 立即保存），保留注释并校验文件乐观锁；群权限实时生效，人格与知识库下一轮生效，接入与并发拓扑变更在页面顶部提示一键重启生效。

### 单容器部署

单镜像内置后端、WebUI 静态产物与工作区工具链（Python 3.14、`uv`、Node.js 26、Git、FFmpeg、ripgrep/fd/jq、Poppler、CJK/Emoji 字体及常用数据处理/绘图库），以非特权 `1000:1000` 用户运行。

```bash
docker build -t mybot:1.0.0 .
MYBOT_IMAGE=mybot:1.0.0 WORKSPACE_DIR=/data/mybot-workspace docker compose up -d
```

## 开发验证

```powershell
uv run --locked python -m ruff check
uv run --locked python -m ruff format --check
uv run --locked python -m basedpyright
uv run --locked python -m pytest
npm --prefix webui run build
```
