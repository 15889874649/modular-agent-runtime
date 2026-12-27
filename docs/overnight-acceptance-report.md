# 明早验收报告 · 2026-12-27 凌晨迭代

## 补齐：执行工具循环
- 新 `agent_runtime/toolloop.py`：执行模型多步调用工具直到 done/停损。
  工具：read_file/write_file/edit_file/list_dir/search_code/shell/browser_fetch/process_list/process_kill/inspect_image/transcribe_audio，全部限定激活工作区域（越界拦截、只读区拦截写）。
- 协议：每轮一个 JSON（tool/done），兼容 OpenAI 原生 tool_calls；步数上限 24 + 任务预算 + 停止信号三重停损；每步留痕 steps，written_files 回传。
- 接线：`ModelExecutor(toolbox=...)`，service 按工作区域权限组装 ToolBox（含眼睛/耳朵）；无工具时旧单次文本路径保留兼容。
- 修真 bug：shell 环境加 `PYTHONDONTWRITEBYTECODE=1`——同秒同大小改代码后 Python 用旧 pycache，测试假失败。
- 自测新增 12 项：写读/越界/edit/search/shell/只读/未知/解析容错/多步写项目抓 bug 修复复测/步留痕/预算停损/步数停损。

## 梳理清理（审计后落地第一批）
- 删已损坏重复路由 `POST /changes`（引用未定义 q，必 500，无调用）。
- 删死代码 `mdLite`、未用导入（memory/store/browser/runtime）。
- 修 token 模式前端崩溃：`$("sseNote")` 元素不存在。
- 健康检查文案如实：不再写死"8 个器官正常"，显示器官数与缺失数。
- 设备心跳生产者：服务启动后每 30 秒上报本机心跳，托管引擎状态有真数据。
- README 自测数字与 Hands/ToolBox 职责更新。
- 未删（兼容/风险，报告标注）：GET accept/undo、tick 双入口、旧 organ_configs、聚合端点重复、Hands 与 ToolBox 重叠（已定边界）、技能/插件/专家占位、渠道桩、MCP 未接服务运行时、成本预算未接线、配置热加载未接启动路径。

## 测试
- 自测 395/395（383→395）
- 常用任务 fulltest 15/15
- 软件项目工具链 14/14；自主层：工具循环已落地，但仓库无真实供应商绑定，真实模型自主写项目未验证（mock 模型多步实测通过）
- 服务器部署确定性 19/19；外部网卡 IP 访问为 VM 环境受限，未证实公网可达

## 空间预览
- 已派同步编辑（工具循环多文件模拟/清理占位/健康如实/心跳），结果以构建回传为准。

## GitHub
- 本地提交后推送，远程验证见最终回报。
