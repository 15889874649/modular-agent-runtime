# agent-runtime · 可替换器官式 Agent

独立项目:由多个可替换结构件组成的 Agent——框架 + 大脑 + 知识 + 记忆 + 眼睛 + 耳朵 + 手 + 工具。
本机模块化单体,Python 标准库,零依赖。框架掌状态/预算/权限/停损,大脑只决策不直接执行。

## 架构
```
                    ┌──────────── 框架 Runtime ────────────┐
                    │ 状态机 · 预算 · 批准闸 · 健康降级     │
                    │ 任务持久化(SQLite) · 事件日志 · 恢复  │
                    └──────┬───────────────────┬───────────┘
              决策(结构化) │                   │ 受控执行
                    ┌──────▼──────┐     ┌──────▼──────┐
                    │ 大脑 Brain  │     │ 手 Hands    │
                    │ mock / 第三方│     │ 沙盒+白名单  │
                    │ LLM API     │     └──────┬──────┘
                    └──────▲──────┘            │
        上下文组装          │            ┌──────▼──────┐
   ┌──────────┬───────────┴───┐        │ 工具 Tools  │
   │ 知识     │ 记忆          │        │ 注册中心/MCP │
   │ 本地目录 │ SQLite候选确认 │        └─────────────┘
   └──────────┴───────────────┘
   眼睛 Eyes: 图片元数据 + OpenAI兼容vision(本地mock验证,真实API未验证)
   耳朵 Ears: ffprobe + faster-whisper可选转写 / 专用模型转写API(真实合成语音已实测)
   统一协议: organs.Message 信封;器官 Registry: registered→trial(试跑闸)→active,
   健康 health: ok/degraded/down,down 自动降级跳过。
```

## 快速开始
```bash
python3 tests/selftest.py                 # 自测 395 项
python3 main.py demo                      # 通用闭环演示(mock大脑+沙盒写文件)
python3 main.py run 写一份报告             # 建任务并执行(持久化到 data/tasks.db)
python3 main.py status                    # 器官数/缺失/恢复任务/健康
python3 main.py organs                    # 八器官注册表
python3 main.py knowledge organ           # 知识查询
python3 main.py memory propose 喜欢简洁    # 候选记忆
python3 main.py memory list               # 记忆列表
python3 main.py memory confirm <id>       # 确认记忆
python3 main.py tools                     # 示例 MCP server 工具列表
python3 examples/research_assistant.py organ   # 端到端: 知识→规划→执行→记忆确认
python3 main.py serve --port 8765         # 托管工作台服务API+多空间UI(/ui,REST+SSE,见 docs/workbench-api.md)
python3 main.py workspace create 研究      # 新建独立工作空间(任务/记忆/知识/器官配置隔离)
python3 main.py workspace list            # 空间列表;switch <id> 切换当前空间
python3 main.py schedule add 每日巡检 --interval 86400   # 周期任务(serve 开着时持续下发)
python3 main.py device list               # 设备心跳/在线状态
python3 main.py learn list                # 自我学习提炼日志(任务产物→记忆候选)
```

## 八结构件与换法
| 件 | 实现 | 换法 |
|---|---|---|
| 框架 | runtime.py 状态机+预算+批准闸+超时停损+健康降级,store.py 任务/事件持久化与重启恢复 | 改 TRANSITIONS/预算策略,不动器官 |
| 大脑 | brain.py MockBrain / APIBrain(OpenAI兼容,流式SSE+429/5xx退避重试) | config 填 base_url/model,密钥放环境变量 AGENT_BRAIN_API_KEY(不落盘) |
| 知识 | knowledge.py 本地目录 .md/.json 只读搜索 | 指向任意目录,或实现 search() 替换 |
| 记忆 | memory.py SQLite 候选/确认分离 | 换存储实现 propose/confirm/recall |
| 眼睛 | adapters.Eyes 图片元数据 + OpenAI兼容vision(base64/URL) | config eyes 填 base_url/model,密钥 AGENT_EYES_API_KEY;或注入 backend |
| 耳朵 | adapters.Ears ffprobe + faster-whisper可选后端(装了才用,没装降级报未就绪) | pip install faster-whisper "av>=12,<14";或注入 backend |
| 手 | adapters.Hands(CLI/产物sink)+toolloop.ToolBox(执行工具循环:文件读写编辑/搜索/shell/浏览器/进程,工作区域限定) | 扩工具在 toolloop.TOOL_SPECS 注册 |
| 工具 | adapters.ToolRegistry 注册中心 + MCPClient(stdio JSON-RPC) + MCPHttpClient(HTTP POST JSON-RPC) | 注册任意 callable,或连任意 MCP server(stdio/HTTP) |

配置:config.example.json;config.py 校验 + 热加载(非法配置保留旧值)。

## 托管模式与多工作空间(round8)
定位类似托管 Agent 工作台:工作台(空间前端预览或本地 /ui)是壳,本仓库是核心驱动部件;
设备开着跑 `serve` 即持续执行:周期任务按间隔下发、任务完成自动提炼记忆候选(确认后才进正式记忆)。
多工作空间:每个空间独立任务/记忆/知识/器官配置(SQLite workspace_id 隔离),CLI 与服务 API 均可增删切换;
设备心跳上报判在线。实现:agent_runtime/hosted.py(WorkspaceStore/调度 tick/学习提炼)。

## 已验证 / 未验证
- 已验证:自测 395/395(注册/试跑闸/状态流转/预算拦截/批准恢复与拒绝/执行超时停损/
  任务持久化与重启恢复/事件日志/健康检查降级/配置校验与热加载/CLI 子命令/
  研究助手端到端/记忆确认/知识查询/决策容错解析/手沙盒与拦截/眼睛元数据/
  耳朵ffprobe/工具注册中心/MCP stdio与HTTP客户端列与调工具/上下文组装/
  大脑流式SSE与退避重试/眼睛vision请求格式/耳朵转写降级与分段解析——后三项本地mock或假后端;
  工作台服务API REST+SSE全端点本地真调 + 最小工作台UI(/ui)检查,见 docs/workbench-api.md;
  round8 多空间隔离(任务/记忆/知识/器官配置两空间互不串)、设备心跳在线、周期任务到期触发→done、
  学习提炼候选不自动确认、本地/UI多空间界面;
  round9 三栏对话框UI(气泡/任务卡/批准卡/产物卡)、调度子系统独立(scheduler.py)、
  身份权限(服务令牌管理员+空间令牌作用域403)、渠道适配器(console/webhook真发+
  wechat/telegram桩如实未配置+入站转任务)、审计日志与指标端点;
  round10 对话流式 POST /chat/stream(SSE task/事件/done);
  round11 任务产物闭环(artifacts.py:base64上传10MiB/空间隔离落盘/任务关联/
  下载sha256校验/跨空间403,见 docs/workbench-api.md)。
- 真实功能实测(round6):faster-whisper tiny 真转写合成中文语音(有错字,tiny模型上限);
  CLI 建任务→done、记忆跨进程恢复、MCP stdio/HTTP 真调示例server、服务API curl真调;round7 工作台UI curl真调(/ui/批准闸/记忆确认/token模式401)。
- 感官实测(examples/senses_check.py 逐项真跑):浏览器真抓公网正文(代理fake-IP不误杀、字面本机IP仍拦截)、
  图片元数据、faster-whisper small 真转写合成中文语音、手沙盒/产物、MCP stdio、记忆知识引用防伪造均通过;
  视觉理解未配置密钥时如实未接入。
- 未验证:真实第三方 LLM 大脑直连与 vision API(需配置密钥,仅本地mock验证)、
  真实第三方 MCP HTTP 服务、跨机部署/并发压测。

## 对话框工作台与平台子系统(round9,大脑#203)
本地 `/ui` 为三栏对话框式:左空间/对话列表,中气泡对话+任务卡/批准卡/产物卡内嵌
+底部输入下发(`POST /chat`),右状态/预定任务/活动。平台四件明确化:
调度子系统 `scheduler.py`(只管何时下发)、身份权限(管理员服务令牌+空间令牌
sha256 存储/作用域 403)、渠道接入 `channels.py`(console/webhook 真实现,
微信/Telegram 桩)、审计观测(audit_log 表 + `/audit` `/metrics`)。
知识 vs 记忆职责拆分见 `docs/knowledge-vs-memory.md`。
