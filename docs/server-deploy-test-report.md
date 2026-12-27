# 服务器部署服务实测报告

- 时间: 2026-12-27 01:00:57 (北京时间)
- 方式: `python3 tests/server_deploy_test.py` 隔离副本真起子进程 `main.py serve --host 0.0.0.0`,令牌鉴权,杀进程后同目录重启
- 边界: 网卡 IP 访问只证明非回环监听,不证明公网可达;服务为明文 HTTP,公网部署须反向代理 TLS+防火墙+强令牌。

| 场景 | 结果 | 证据 |
|---|---|---|
| 启动服务(main.py serve 0.0.0.0) | ✅ 通过 | port=42033 log=agent-runtime service on http://0.0.0.0:42033 (工作台 UI: /ui,接口文档 docs/workbench-api.md,Ctrl+C 停止) |
| 监听地址0.0.0.0(非仅回环) | ✅ 通过 | LISTEN 0      0            0.0.0.0:42033      0.0.0.0:* |
| 健康检查 /health | ✅ 通过 | missing=[] organs=8 workspaces=1 |
| 无令牌访问被拒401 | ✅ 通过 | code=401 |
| 错令牌访问被拒401 | ✅ 通过 | code=401 |
| 工作台UI可达(静态壳) | ✅ 通过 | code=200 bytes=88353 |
| 外部访问(网卡IP非回环) | ⚠️ 环境受限 | http://198.19.0.2:42033/health code=0 (本机VM透明代理拦截非回环时如实记环境受限) |
| 外部无令牌仍被拒401 | ⚠️ 环境受限 | code=0 |
| 部署后对话任务完成 | ✅ 通过 | task=a97ea669532d state=done |
| 待批准任务挂起 | ✅ 通过 | task=2131639a3ac9 state=awaiting_approval |
| 文件上传落盘 | ✅ 通过 | file_id=9f552b119f8f4decafd9ec03eb1e9576 |
| 记忆确认入库 | ✅ 通过 | candidate=2 confirmed=1 |
| 周期调度创建 | ✅ 通过 | schedule=1 |
| 杀进程后服务不可达 | ✅ 通过 | rc=-9 code=0 |
| 重启后健康检查恢复 | ✅ 通过 | tasks_in_memory=2 workspaces=1 |
| 重启恢复待批准任务 | ✅ 通过 | code=200 state=awaiting_approval |
| 重启后批准续跑完成 | ✅ 通过 | approve_code=202 state=done |
| 重启后已完成任务仍可查 | ✅ 通过 | code=200 state=done error= |
| 重启后文件仍可查 | ✅ 通过 | files=1 |
| 重启后记忆仍可查 | ✅ 通过 | confirmed=1 |
| 重启后调度仍可查 | ✅ 通过 | schedules=1 |
| 重启后外部访问恢复 | ⚠️ 环境受限 | http://198.19.0.2:42033/health code=0 |

确定性项 **19/19** 通过;全部 19/22。
