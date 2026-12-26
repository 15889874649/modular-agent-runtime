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
   眼睛 Eyes: 图片元数据 + 视觉理解接口桩(未验证)
   耳朵 Ears: ffprobe 客观检查 + 转写接口桩(未验证)
   统一协议: organs.Message 信封;器官 Registry: registered→trial(试跑闸)→active,
   健康 health: ok/degraded/down,down 自动降级跳过。
```

## 快速开始
```bash
python3 tests/selftest.py                 # 自测 60 项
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
```

## 八结构件与换法
| 件 | 实现 | 换法 |
|---|---|---|
| 框架 | runtime.py 状态机+预算+批准闸+超时停损+健康降级,store.py 任务/事件持久化与重启恢复 | 改 TRANSITIONS/预算策略,不动器官 |
| 大脑 | brain.py MockBrain / APIBrain(OpenAI兼容第三方API) | config 填 base_url/model,密钥放环境变量 AGENT_BRAIN_API_KEY(不落盘) |
| 知识 | knowledge.py 本地目录 .md/.json 只读搜索 | 指向任意目录,或实现 search() 替换 |
| 记忆 | memory.py SQLite 候选/确认分离 | 换存储实现 propose/confirm/recall |
| 眼睛 | adapters.Eyes 图片元数据 + 理解接口桩 | 接多模态API/本地VLM 实现 backend |
| 耳朵 | adapters.Ears ffprobe 客观检查 + 转写接口桩 | 接本地ASR/第三方API 实现 backend |
| 手 | adapters.Hands 沙盒文件+命令白名单+批准闸 | 扩白名单/沙盒范围,外部动作须批准 |
| 工具 | adapters.ToolRegistry 注册中心 + MCPClient(stdio JSON-RPC) + MCPHttpClient(HTTP POST JSON-RPC) | 注册任意 callable,或连任意 MCP server(stdio/HTTP) |

配置:config.example.json;config.py 校验 + 热加载(非法配置保留旧值)。

## 已验证 / 未验证
- 已验证:自测 60/60(注册/试跑闸/状态流转/预算拦截/批准恢复与拒绝/执行超时停损/
  任务持久化与重启恢复/事件日志/健康检查降级/配置校验与热加载/CLI 子命令/
  研究助手端到端/记忆确认/知识查询/决策容错解析/手沙盒与拦截/眼睛元数据/
  耳朵ffprobe/工具注册中心/MCP stdio客户端列与调工具/MCP HTTP传输
  (initialize/列与调工具/会话头透传/JSON-RPC错误/HTTP 500/超时/连接失败/DELETE终止会话,
  仅本地测试服务器验证)/上下文组装)。
- 未验证:真实第三方 LLM 大脑直连(需配置密钥)、视觉理解、语音转写、
  真实第三方 MCP HTTP 服务(MCP HTTP 传输仅本地测试服务器验证,未连真实第三方服务)。
