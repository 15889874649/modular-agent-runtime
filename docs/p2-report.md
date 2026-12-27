# P2-01 整改报告（大脑 #228 剩余项）

2026-12-28。承接 P0/P1，本轮完成大脑 P2 清单中可落地的扩展，全部按
「真实返回才记、未配置如实报、不冒充」口径。自测 530/530（514→530，+16）。

## 已通过（本云机实测）
- **真实用量**：流式请求带 `stream_options.include_usage`；chat/responses
  usage 归一（入/出/总/缓存/推理 token）；每次模型调用入账 `model_usage`
  表并归属空间/任务；供应商未返回记「未知」，费用无价格依据不展示。
  `GET /usage?workspace_id=&task_id=`；任务详情显示真实用量行。
- **MCP 运行时接入**：`POST /mcp` 配置 stdio/http 服务器（管理员），
  `GET /mcp` 列表，`POST /mcp/delete`，`POST /mcp/test` 列工具；
  执行工具循环新增 `mcp_list`/`mcp_call`，系统提示带已配置服务器名，
  Agent 可自主调用；只读权限拦截调用。自测真起 stdio MCP server，
  add(20,22)=42。
- **外部通知渠道**：Telegram（Bot API sendMessage + 入站 update 解析，
  `AGENT_TELEGRAM_BOT_TOKEN`/`AGENT_TELEGRAM_CHAT_ID`）与企业微信群机器人
  （`AGENT_WECOM_WEBHOOK_URL`）真实现，mock 端点投递验证；未配置如实报。
  个人微信无官方接口，不冒充。
- **语音回复**：消息悬停「朗读」按钮，浏览器 speechSynthesis 中文朗读，
  再点/播完恢复。
- **完整浏览器自动化（可选）**：工具 `browser_act`（goto/click/fill/wait/
  取正文），宿主机装 playwright 才真跑；未装如实报未就绪+安装命令，
  不拿静态抓取冒充。
- **跨设备派活协议**：`POST /devices/dispatch` 派活、设备
  `POST /devices/claim` 原子认领（不重复）、`POST /devices/finish` 回传、
  `GET /device-jobs` 查询；自测认领/回传通过。
- 部署冒烟：真服务 `/capabilities`、`/usage`、`/mcp`、`/devices/dispatch`、
  `/ui` 朗读代码均验证。

## 未验证
- 用户部署机真实供应商 usage 返回（中转是否回 usage 字段须 pull 后看任务详情）。
- 真实 Telegram/企业微信投递（需用户配 token/webhook 后实测）。
- playwright 真跑浏览器自动化（本云机未装；部署机装后实测）。
- 真实第二台设备轮询认领执行回传（协议已实现，无第二设备实测）。
- 真实模型自主决定调用 MCP 工具的长任务表现（工具链已通，模型行为待实测）。

## 明确不做（大脑清单）
多租户 SaaS、组织成员、订阅计费、应用/插件/专家市场、工作流画布、
模型训练、更多子代理层级、默认全自动学习、默认完全访问、重写单体。
技能/插件/专家入口维持隐藏，不假装可用。
