# 工作台接口文档 · agent-runtime Service API

把本 Agent 作为核心驱动部件接入工作台的服务层:REST + SSE 事件流,stdlib 实现,
自带最小工作台 UI(`GET /ui`,同源单文件 HTML,无外部资源)。
自有工作台负责界面与交互时走下方 API;本服务负责任务状态机/预算/批准闸/器官/记忆/知识。

## 启动

```bash
python3 main.py serve --host 127.0.0.1 --port 8765
# 或: python3 -m agent_runtime.service --port 8765
# 浏览器打开 http://127.0.0.1:8765/ui 即最小工作台
```

- 默认只绑 `127.0.0.1`。对外暴露前务必设令牌并走反向代理/TLS。
- 鉴权(可选):环境变量 `AGENT_SERVICE_TOKEN` 设了之后,所有 API 请求须带
  `Authorization: Bearer <token>`,否则 401。唯一例外:`GET /ui` 静态壳免鉴权
  (浏览器导航带不了 Bearer 头;壳内无任何数据,token 在页面右上角填,存
  localStorage 后带到每个 fetch)。
- 配置:`config.json`(参照 `config.example.json`):大脑 mock/api、眼睛 vision、
  耳朵 faster-whisper、记忆/任务库路径、知识目录、沙盒目录。
- 密钥只走环境变量(`AGENT_BRAIN_API_KEY` / `AGENT_EYES_API_KEY` / `AGENT_SERVICE_TOKEN`),不落盘。
- 耳朵转写需另装:`pip install faster-whisper "av>=12,<14"`(实测 av 19 与
  faster-whisper 1.2.1 不兼容);没装时 `/ears/ready` 如实报 `ready:false`,不假装转写。

## 最小工作台 UI(GET /ui)

同源单文件 HTML(紧凑界面,无外部资源),功能:八器官状态、建任务(含
`require_approval` 勾选与预算)、任务列表与状态(`awaiting_approval` 时出现
批准/拒绝按钮)、记忆候选提议/确认/拒绝、SSE 事件日志;任务/记忆/健康每 3 秒轮询对齐。

- token:页面右上角填 `AGENT_SERVICE_TOKEN`,存 localStorage,fetch 自动带
  `Authorization: Bearer <token>`;401 时页面如实提示填 token。
- SSE 限制(如实):浏览器 `EventSource` 不能带 Authorization 头,所以
  **token 模式下 SSE 事件流不可用**——页面会明确提示并回退 3 秒轮询,
  事件日志只记录轮询发现的任务状态变化,不假装 SSE 通。无 token 时
  SSE 正常订阅 `/events` 实时推送。需要 token+实时事件的工作台请走自有
  前端用 fetch 流式读 `/events`(可带头),或反向代理注入鉴权。

## 通用约定

- 请求/响应均为 JSON(UTF-8);成功响应带 `"ok": true`(眼/耳端点直接返回器官结果,含 ok 字段)。
- 错误:`{"ok": false, "error": "原因"}`,状态码 400 参数错 / 401 未授权 /
  404 不存在 / 409 状态冲突(如批准不在待批准状态的任务)/ 501 器官未接入 / 500 内部错误。
- 任务状态:`created → planning → (awaiting_approval) → running → checking → done/failed/stopped`。

## 端点

### 健康与器官

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 服务状态、缺失器官、各器官健康、任务数 |
| GET | `/organs` | 八器官注册表(kind/name/status/health) |

```bash
curl http://127.0.0.1:8765/health
```

### 任务

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/tasks` | 建任务并后台执行。body:`{"goal":"...","budget_calls":20,"require_approval":false}` → 201 + task |
| GET | `/tasks` | 任务列表 |
| GET | `/tasks/{id}` | 任务详情(含状态日志、result、持久化事件) |
| POST | `/tasks/{id}/approve` | 批准待批准任务并继续执行 → 202 |
| POST | `/tasks/{id}/reject` | 拒绝待批准任务 → stopped |

`require_approval=true` 时任务在 planning 后停在 `awaiting_approval`,等工作台批准/拒绝;
大脑决策本身带 `required_approval` 时同样停闸。执行在后台线程,工作台靠轮询
`GET /tasks/{id}` 或订阅 SSE 跟状态。

```bash
curl -X POST http://127.0.0.1:8765/tasks -H 'Content-Type: application/json' \
  -d '{"goal":"写一份报告","budget_calls":5}'
curl http://127.0.0.1:8765/tasks/<id>
curl -X POST http://127.0.0.1:8765/tasks/<id>/approve -d '{}'
```

task 对象:`{id, goal, state, budget_calls, used_calls, budget_cost, used_cost, log[], result}`。

### SSE 事件流

```
GET /events            # 全部事件
GET /events?task_id=<id>   # 只看某任务
```

`text/event-stream`:先发 `event: hello`,之后事件 `task_created` / `task_state` /
`task_error` / `memory_candidate` / `memory_confirmed` / `memory_rejected`,
`data:` 为 JSON(含 ts、task_id、state 等);每 15 秒一条 `: heartbeat` 注释保活。

```bash
curl -N http://127.0.0.1:8765/events
```

### 记忆(候选/确认分离)

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/memory?q=关键词&only_confirmed=1` | 查记忆(默认含候选) |
| POST | `/memory` | 提候选:`{"kind":"note","content":"...","source":"workbench"}` → 201 candidate_id |
| POST | `/memory/{id}/confirm` | 确认候选(确认后才会被大脑引用) |
| POST | `/memory/{id}/reject` | 拒绝候选 |

### 知识

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/knowledge?q=关键词` | 本地知识目录关键词搜索,返回 hits |

### 眼睛 / 耳朵

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/ears/ready` | 转写后端是否就绪(faster-whisper 装没装) |
| POST | `/ears/transcribe` | `{"path":"本机音频路径","language":"zh"}` → text/segments/language |
| POST | `/eyes/inspect` | `{"path":"本机图片路径或http(s)URL","prompt":"..."}` → description/metadata |

眼/耳的 `path` 是服务所在机器的本机路径——工作台与 Agent 同机部署时直接可用;
跨机部署需工作台先把文件落到共享目录,或后续加上传端点(本轮未做)。
眼睛未配置 vision API / 无密钥时如实返回 `ok:false` 与原因,不调用。

### 托管:多工作空间 / 设备 / 周期 / 学习(round8)

任务、记忆、知识、器官配置均按 `workspace_id` 隔离;不传默认 `default` 空间。
建任务/提记忆/查列表均可带 `workspace_id`(POST 体或 GET 查询参数)。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/workspaces` | 空间列表 |
| POST | `/workspaces` | 新建:`{"name":"研究"}` → 201 workspace |
| DELETE | `/workspaces/{id}` | 删除空间(默认空间 409 保护) |
| POST | `/devices/heartbeat` | 设备心跳:`{"device_id":"dev-1","workspace_id":"default","name":"本机"}` |
| GET | `/devices?workspace_id=` | 设备列表+online(90 秒心跳窗) |
| POST | `/schedules` | 周期任务:`{"goal":"巡检","interval_s":3600,"workspace_id":"default","first_delay_s":0}` |
| GET | `/schedules?workspace_id=` | 周期列表(runs/next_run) |
| POST | `/schedules/{id}/enable` / `disable` | 启停周期 |
| DELETE | `/schedules/{id}` | 删除周期 |
| POST | `/schedules/tick` | 手动触发到期检查(serve 内置 1 秒调度线程自动 tick) |
| GET | `/learning?workspace_id=` | 自我学习日志(任务 done 自动提炼记忆候选) |
| POST | `/learning/extract` | 手动提炼:`{"task_id":"..."}` → candidate_id |
| POST | `/knowledge` | 加知识条目:`{"title":"...","body":"...","workspace_id":"default"}` |
| GET/POST | `/organs/config?workspace_id=` | 按空间查/设器官配置(启停+config) |

本地 `/ui` 已同步多空间界面:空间切换/新建/删除、设备状态、周期任务、自我学习日志。

## 工作台对接建议

1. 启动时 `GET /health` 探活 + `GET /organs` 渲染器官面板。
2. 建任务后订阅 `GET /events?task_id=<id>` 驱动进度 UI,断线重连后用
   `GET /tasks/{id}` 对齐状态(事件不回放)。
3. `awaiting_approval` 时弹批准/拒绝,调对应端点。
4. 记忆候选列表给用户确认/拒绝,确认后才进大脑上下文。
5. 大脑默认 mock(离线);接真实 LLM 改 config `brain.type=api` 并设密钥环境变量。

## 已验证 / 未验证

- 已验证:自测含服务 API 全端点本地真调(建任务→done、批准闸、拒绝、记忆、知识、
  眼耳状态、SSE 事件流)、round8 多空间隔离/心跳/周期触发/学习提炼,与 `/ui` 检查
  (200/关键元素与端点引用/token 模式 API 401/多空间界面元素);
  curl 实测(/ui、/health、批准闸全流程、记忆确认)见仓库提交说明。
- 未验证:`/ui` 浏览器真实渲染与点击(仅 curl 取页 + JS 语法检查 + API 真调)、
  真实第三方 LLM/vision API(需密钥)、跨机部署与文件上传、并发压测、TLS。
