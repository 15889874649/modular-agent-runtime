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
耳朵绑定专用模型(dedicated)时 `/ears/transcribe` 走 OpenAI 兼容 `/audio/transcriptions`;
工具/复用模式走本地 faster-whisper。感官逐项实测:`python3 examples/senses_check.py [语音文件]`。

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

## round9: 三栏对话框 + 调度/身份/渠道/审计(大脑#203)

本地 `/ui` 重构为三栏对话框式(类 Muse):左=工作空间+对话/任务列表+令牌,
中=气泡对话(用户气泡/任务卡/批准卡/产物卡同流)+底部圆角输入框下发,
右=八器官/设备/调度状态/预定任务/记忆候选/自我学习/活动日志。窄屏只显中栏。

### 对话
| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/chat` | 对话下发:`{"text":"...","workspace_id":"...","require_approval":false}` → 用户气泡+任务卡落表并建任务 |
| GET | `/chat?workspace_id=` | 对话消息流(type: text/task_card/approval_card/artifact_card) |

任务停批准闸时自动回填批准卡,完成/失败回填产物卡;批准动作仍走 `/tasks/{id}/approve`。

### 调度子系统(`agent_runtime/scheduler.py`)
周期下发独立为 Scheduler:只管何时下发,执行/预算/批准仍归框架;serve 开着时
后台线程每秒 tick,重启后过期周期任务首个 tick 补发一次不追赶。
`GET /scheduler` 状态(running/last_tick/fired_total/next_due);
`POST /scheduler/tick|start|stop`(管理员)。

### 身份权限
- 服务令牌 `AGENT_SERVICE_TOKEN` = 管理员;未设且不带令牌 = 本机开放管理员(默认绑 127.0.0.1)。
- 空间令牌:`POST /workspaces/{id}/token`(管理员)轮换,明文仅返回一次,服务端只存 sha256。
  空间令牌只能访问本空间任务/记忆/知识/对话/渠道,越权 403 并记审计;
  建/删空间、轮换令牌、调度控制需管理员。`GET /whoami` 查当前身份。

### 渠道接入(`agent_runtime/channels.py`)
统一适配器接口(name/configured/send/normalize_inbound)。已注册:
console(真发,日志队列)、webhook(真发 HTTP POST,URL 走环境变量
`AGENT_CHANNEL_WEBHOOK_URL`)、wechat/telegram(桩,未配置如实报 not_configured)。
`GET /channels`;`POST /channels/{name}/send {text,workspace_id}`;
`POST /channels/{name}/inbound {text,workspace_id,sender}` 入站转对话任务。

### 审计观测
关键动作(建任务/批准/拒绝/对话下发/渠道收发/空间增删/令牌轮换/越权拒绝/调度触发)
落 `audit_log` 表。`GET /audit?workspace_id=&action=&limit=`;
`GET /metrics` 任务状态分布+调度+设备在线+审计总数+渠道。
知识与记忆职责拆分见 `docs/knowledge-vs-memory.md`。

## round11: 任务产物闭环(sol任务207设计适配)

文件元数据与任务关联存 hosted 同库(`files`/`task_artifacts` 表),内容按空间隔离
目录落盘(`data/files/<空间哈希>/<file_id>-<文件名>`,可用 config `hosted.files_root` 改);
上传 base64 JSON 单文件上限 10MiB,下载前校验大小与 sha256,损坏如实 500 不发坏文件。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/files` | 上传:`{"workspace_id":"...","name":"报告.txt","content_type":"text/plain","content_base64":"..."}` → 201 file(id/size/sha256/download_url);超限 413、非法 base64 400、空间不存在 404 |
| GET | `/files?workspace_id=` | 本空间文件列表(空间令牌越权 403) |
| POST | `/tasks/{id}/artifacts` | 关联:`{"file_id":"...","role":"report"}` → 201;文件不属任务空间 403、文件不存在 404 |
| GET | `/tasks/{id}/artifacts` | 任务产物列表(含文件元数据与 download_url) |
| GET | `/files/{id}/preview` | 右侧边栏内嵌预览:图片(kind=image,扩展名纠正类型,data_url≤8MiB,缩略图cover/右栏contain)/md文本(kind=text,表格渲染)/csv·xlsx(kind=table rows)/docx·pptx(kind=text markdown)/pdf(kind=pdf iframe)/html(kind=html sandbox iframe)/其余 kind=binary 如实;空间令牌跨空间 403、不存在 404 |
| GET | `/files/{id}/download` | 下载字节(Content-Disposition 附件 + `X-Content-Sha256` 头);空间令牌跨空间 403、不存在 404 |

上传/关联/下载/越权拒绝均记审计(`file_upload`/`task_artifact_link`/`file_download`/`scope_denied`),
并广播 `file_uploaded`/`task_artifact` 事件。删空间时文件元数据、关联与落盘目录一并清理。

## round12: 前端 Muse 同款同步 + 对接补齐
- `/ui`: 最左图标栏(对话/搜索/目标/点子/任务/记忆/应用/空间📂(应用正下方)/文件,底部☰菜单:新建空间/健康检查/设置/外观,设置只留菜单项)+左简洁空间列表(无左栏设置行)
  +中气泡对话框(底部发送,走 `POST /chat/stream`)+右状态/预定/文件/动态(无器官格)
  +设置分类弹窗(通用/大脑与模型/器官/连接器渠道/设备/文件产物/记忆知识/
  任务调度/权限安全/学习日志/数据)。
- 补接口: `POST /workspaces/{id}/rename`、`DELETE /files/{id}`、
  `/chat` 与 `/chat/stream` 支持 `file_ids` 附件关联+file_card、
  `GET /settings`(汇总不回密钥)、`GET /export?workspace_id=`。
- 目标/点子/搜索: `GET/POST /goals`、`POST/DELETE /goals/{id}`(status/progress)、
  `GET/POST /ideas`、`POST/DELETE /ideas/{id}`(status)、
  `GET /search?workspace_id=&q=`(对话/目标/点子/知识/文件统一搜,空间隔离)。

## round13: 供应商 API 配置(先配供应商,自动拉取模型)
供应商全局配置(管理员),器官绑定按空间。选供应商自动调 `/models` 拉取列表下拉选择,拉不到如实提示并保留手填兜底。
密钥明文不进 DB、不回显:存本地 `data/provider-secrets.json`(0600)或只存
环境变量名引用(`api_key_env`);接口只回 `api_key_masked`(••••+末4位)、
`has_key`、`key_source`(local/env/none)。编辑时密钥留空=保留,`clear_key:true`=清除。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/providers` | 供应商列表(掩码;空间令牌 403) |
| POST | `/providers` | 新建:`{name,base_url,kind,api_key 或 api_key_env,extra,models[],default_model}` |
| POST | `/providers/{id}` | 编辑(同上字段;空密钥保留) |
| DELETE | `/providers/{id}` | 删除;仍被器官绑定引用则 409 先解绑 |
| GET | `/providers/{id}/models` | 自动拉取:`GET {base_url}/models`(带密钥),返回 models[];失败 502+error+fallback_models(已存手填),前端手填兜底 |
| POST | `/providers/{id}/test` | 测试连接:`{model?}` 所选/默认模型发最小 chat/completions,返回 ok/status/latency_ms |
| GET | `/organs/bindings?workspace_id=` | 本空间器官绑定 |
| POST | `/organs/binding` | 模型绑定:`{workspace_id,organ_kind:brain/eyes/ears,mode,provider_id,model}` |

模型绑定规则:只有大脑必填供应商+模型(`mode=dedicated`,模型可手填或用供应商
`default_model`);眼睛/耳朵可选 `mode=reuse_brain`(默认,复用大脑)、
`dedicated`(专用供应商+模型)或 `tool`(本地工具,不绑模型)。框架/知识/记忆/
手/工具不绑模型,接口会拒绝。旧版非模型器官绑定会在启动时清理。
`extra` 扩展参数 JSON:`{timeout,headers:{},payload:{}}`,调用时合并。
运行时:大脑用空间绑定;眼睛/耳朵按 mode 复用大脑、用专用模型或回落本地工具。
前端:设置「大脑与模型」页供应商增删改/测试 + 大脑必填、感官可选的绑定表单。

## round14: 统一输入框 + 意图路由（大脑决策209）
- 前端去掉对话/任务模式切换与高级选项：左下 `＋` 菜单（添加文件/引用空间文件/
  截图提问/记忆/知识/技能·插件·专家占位标注）+ 权限选择（按需批准/允许完全访问），
  右下大脑模型下拉切换 + 语音 + 圆形发送。
- `POST /chat` 与 `POST /chat/stream` 自动意图路由：了解/调整类直接回复
  （`intent:"chat"`,流式 `reply`→`done`，不建任务）；需要动手自动建任务
  （`intent:"task"`）；敏感操作（删除/支付/发布/部署/改配置等）在
  `permission:"ask"` 时待批准，`permission:"full"` 放行并审计。
- 入参可带 `references:[{kind:memory|knowledge|file,id,title,content}]`
  （记忆/知识引用优先拼进上下文）、`file_ids`、`permission`、`model`（切换大脑模型）。
- `GET /composer?workspace_id=` 返回权限选项、当前大脑模型与可选模型、
  可引用记忆/知识/空间文件、技能/插件/专家占位说明。

## round15: 内置浏览器工具
- `agent_runtime/browser.py` `BrowserTool` 与眼睛入口 `Eyes.browse(url)`:
  stdlib `urllib` 打开 http/https URL,`html.parser` 提取标题/正文/链接,
  跳过 script/style;不执行 JavaScript、不带登录态,页面如实标注。
- 限额:默认超时 15s、响应上限 2MiB、正文上限 30000 字、重定向至多 5 次
  (config `browser:{timeout,max_bytes,max_chars,allow_private}` 可调);
  非 http(s)、内嵌账号密码、超限、不支持内容类型、HTTP 错误、超时均结构化报错。
- 安全:默认拒绝解析到私网/回环/保留地址的目标(含重定向目标),防 SSRF;
  本地部署确需抓内网页面时显式 `browser.allow_private=true`。
- `POST /browser/fetch {workspace_id,url,timeout?,max_chars?}` →
  `{ok,url,final_url,status,title,text,links,redirects,bytes,truncated,latency_ms}`;
  失败按原因回 400/403/413/415/502/504 且 `ok:false`,记 `browser_fetch` 审计。
- 前端:图标栏「🌐 浏览器」面板,地址栏打开、内容预览(标题/正文/链接,
  链接可继续打开)、「引用进对话」把标题+URL+正文摘要作为 browser 引用芯片
  带入统一输入框。

## round16: 生图接入
- 供应商 `kind` 分推理/生图:生图绑 `organ_bindings` 的 `image` 能力位(非八器官),
  须 kind=image 供应商+模型(自动拉模型下拉/手填);生图供应商不能绑大脑,反之亦然。
  设置页「大脑与模型」有生图绑定行。生图供应商测试连接只探 `/models`,不真生成不花钱。
- `agent_runtime/imagegen.py`:POST `{base_url}/images/generations`
  `{model,prompt,n,size,response_format:b64_json}`,兼容 `data[].b64_json`/`data[].url`
  (url 下载限 10MiB、拒私网字面地址);失败如实报错带 HTTP 状态。
  扩展参数 `extra.image_payload` 可覆盖附加字段,`extra.image_timeout` 调超时。
- 意图分支:对话「画一张…/生成海报」判 `intent=image`,默认待批准(产生费用),
  `permission=full` 直接生成;批准后执行,图片落文件区关联任务产物,
  对话出文件卡,点击右侧边栏预览。疑问/否定句不触发生图。
- `POST /images/generate {workspace_id,prompt,size?,n?}` 同步直调,
  返回 `{task,files[],model,provider_name,latency_ms}`;未绑生图 400 如实报错。

## round17: 四页签 / 状态筛选 / 变更接受撤销 / 运行停止 / 对话瘦身
- `/ui` 中栏四页签:对话 / 任务 / 变更 / 文件。任务页签状态筛选
  (全部/运行中/待批准/已完成/失败/已停止,带计数),详情展开执行过程
  (深度思考/工具灰字,自动滚最新)+结果+产物+重试/复制/下载/提炼/追加。
- 对话瘦身:助手无头像头,任务只留状态一行(已完成耗时/执行中…)+结果+产物,
  「查看详情 ›」跳任务页签;过程不在对话堆叠。
- `GET /tasks?workspace_id=&state=running|awaiting_approval|done|failed|stopped`
  服务端筛选(running=created/planning/running/checking 组),返回 `counts`
  (all/各组);非法 state 400。
- 变更审阅:任务产物(role!=input)自动登记一条待审变更(`change_reviews` 表,
  旧产物列表时回填);工具循环 `write_file`/`edit_file` 写文件前自动快照原内容
  (新文件记不存在,快照落 `data/snapshots/<空间哈希>/<task_id>/`,单文件 2MiB、
  单任务总量 20MiB,超限标不可回滚),同任务同路径只留首次快照,登记为
  `kind=file_write` 变更。`GET /changes?workspace_id=&status=pending|accepted|undone`
  (带 counts 与 task_goal,文件变更带 `target_path/rollbackable/rollback_note`);
  `POST /changes/{id}/accept` 接受(产物重新挂回;已回滚文件变更凭 redo 快照
  重新应用,无 redo 409);`POST /changes/{id}/undo` 撤销:有快照真回滚文件
  (恢复原内容/删除新建文件),无快照旧变更只解除产物关联、源文件保留;
  响应带 `rolled_back` 与 `rollback_reason` 如实标注。shell 任意操作无快照、
  不可回滚(`/capabilities` 的 `change_undo` 如实标注)。
  幂等,空间令牌跨空间 403,不存在 404,非法 status 400,均记审计。
  任务产物列表带 `change_id/change_status`。对话图片附件按发送顺序标
  图1、图2…:气泡只显图片本身、编号不显示(按上传顺序默认),附件上下文同步标图N喂模型。
- 运行停止:`POST /tasks/{id}/stop` 协作式停止(created/planning/待批准/
  running/checking 均可),立即转 stopped;执行/生图线程返回后丢弃结果,
  不覆盖终态、不再产出;已终态再停 409。前端对话与任务页签运行行均有停止按钮。

## Linux shell 工具(服务器部署操作工作区域)
- `agent_runtime/shelltool.py`:`ShellTool(config)`。cwd 限定在 `shell.work_root`
  (默认 sandbox,realpath 解析防符号链接逃逸);命令白名单
  (`shell.allowed_commands`,null=内置常用工具清单)免批准,白名单外/cwd 越界/
  `shell=true` 管道/注入型 env(LD_PRELOAD 等)须 `approved=true`;
  灾难命令(rm -rf /、mkfs、dd 写块设备、关机重启、fork 炸弹)硬拦截。
- 默认不走 shell(argv 直 exec,字符串 shlex 拆分);`shell=true` 以 /bin/sh -c 跑。
  超时(默认 30s,上限 `shell.max_timeout` 300s)杀整个进程组
  (SIGTERM->2s 宽限->SIGKILL,孙进程一并清理);stdout/stderr 边读边截断
  (`shell.max_output_bytes` 默认 64KiB,带 truncated 标记与总字节数);
  env 从最小基线(PATH/HOME=work_root/LANG/TERM)合并调用方 env;stdin 上限 64KiB。
- 进程管理:`background=true` 返回 job_id(202);`GET /shell/jobs`、
  `GET /shell/jobs/{id}`、`POST /shell/jobs/{id}/kill`、`GET /shell/status`。
- `POST /shell/run {command,cwd?,timeout?,env?,approved?,shell?,stdin?,
  background?,max_output?,workspace_id?}` **仅管理员令牌**(空间令牌 403);
  未批准拦截 403 带 `needs_approval=true`;命令不存在 404;全部记审计 `shell_run`。
  返回 `{ok,job_id,pid,command,cwd,state,exit_code,timed_out,killed,stdout,
  stderr,stdout_truncated,stderr_truncated,stdout_bytes,stderr_bytes,duration_ms}`。
- 配置:`config.json` 的 `shell` 段(enabled/work_root/timeout/max_timeout/
  max_output_bytes/allowed_commands),见 config.example.json。
  注意:白名单不是沙盒(python3/git/curl 本身能力大),真闸是 admin+批准+cwd+审计,
  部署方按需收紧 allowed_commands 或 enabled=false。

## 决策/执行分层

- 决策模型 = 大脑绑定（`organ_kind=brain`）：统一决策，只出决策单，不直接执行。
- 执行模型 = `organ_kind=executor` 绑定：`dedicated` 绑专用执行模型（推理供应商，自动拉模型/手填），`reuse_brain` 复用决策模型执行；未绑用本地默认执行器。生图供应商不能绑决策/执行模型。
- 任务流程：决策模型出决策单 → 执行模型按单执行 → 执行回传；失败升级决策模型裁决 `retry`（换方案重试）或 `stop`（停止），升级上限默认 2 次且受任务预算约束。
- `GET /tasks/{id}/layered`：决策单（initial/approved/escalation）与执行回传落库记录，含双模型标签与升级次数；任务详情与 `/composer` 亦带 `decision_model`/`executor_model`。
- 设置页「大脑与模型」双绑定：决策模型（大脑，必填）+ 执行模型（可选）。

## 空间预览同步(工作区域/引擎/上下文/追问/子代理)

- 工作区域: `GET /work-area?workspace_id=` 列区域+激活项(无配置时以 shell
  工作根建默认区);`POST /work-area {workspace_id,name,path,permission,activate}`
  新增(path 须为已存在目录,permission=ask/full/readonly);
  `POST /work-area/{id} {workspace_id,name?,path?,permission?,activate?}` 改/切换;
  `DELETE /work-area/{id}?workspace_id=`;`POST /work-area/check {workspace_id,path,approved?}`
  越界判定(区域外 ask/readonly 未批准 403 `needs_approval`)。
  `POST /shell/run` 按激活区域判定 cwd:区域内放行、越界拦截、readonly 须批准、
  full 越界放行(不放宽命令白名单)。输入框左下可切换区域,设置→工作区域可增删改。
- 托管引擎只读: `GET /engine/status?workspace_id=` 返回
  `heartbeat`(设备/在线/最近心跳)、`queue`(任务状态/待批准/追问排队)、
  `patrol`(调度器/预定任务/下次触发)、`proactive`(只读派生跟进提示,不自动发送)。
- 侧边栏: `GET /sidebar?workspace_id=` 大头像状态
  (thinking/running/awaiting/failed/done/idle,由真实任务派生)+
  预定任务 `next_run/next_in_s`+今天活动(审计,本地零点起)+工作区域+上下文用量。
- 上下文混合策略: `GET /context?workspace_id=&goal=&budget_tokens=` 记忆/知识检索+
  最近原文逐字保留;估算用量达预算 70% 时较早消息抽取式压缩为标记
  (token 为估算、摘要非语义总结,均如实标注);`GET /context/markers/{id}/expand`
  展开标记覆盖的原文。预算默认 8000,可由 `AGENT_CONTEXT_BUDGET_TOKENS` 改。
  对话框去模型标签,改上下文用量圆环(悬停看 %,点击看构成/展开标记)。
- 执行中排队追问: `POST /tasks/{id}/followup {text}` 未终态 202 入队,
  任务 done/failed 后逐条自动下发为新任务,stopped 取消;
  `GET /tasks/{id}/followups`;`DELETE /followups/{id}?workspace_id=` 取消排队。
- 子代理并行: `POST /tasks/{id}/subagents {items:[{title,goal}]}`(上限 8)
  并行建子任务;`GET /tasks/{id}/subagents` 卡片汇总(total/done/by_state/cards)。
- 消息动作: `GET /chat/messages/{id}?workspace_id=`;
  `POST /chat/messages/{id}/to-task {workspace_id}` 转任务;
  `POST /chat/messages/{id}/to-memory {workspace_id}` 提炼记忆候选(确认后生效)。
  前端消息悬停小图标(转任务/复制/…引用/提炼)、图片单击放大再点恢复、
  思考头像状态卡、侧栏独立滚动均已同步。
- 并发: 共享 sqlite 连接串行化(LockedConnection 物化游标),子代理并行不再
  触发 `bad parameter or other API misuse`。
