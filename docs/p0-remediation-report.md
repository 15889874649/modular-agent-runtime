# P0 整改报告（2026-12-27，大脑任务 #228 清单）

分支备份：`backup-20261227-before-p0`（整改前 c7c0208）。

## 已落地
1. **能力真实性**：`GET /capabilities` 状态契约（available/limited/unconfigured/not_connected）；技能/插件/专家占位隐藏；预算标注「步数预算（非费用）」；上下文估算、浏览器静态抓取限制、渠道桩、MCP 未接运行时如实标注；「撤销」改「解除关联（源文件保留，非文件回滚）」。
2. **安全隔离**：`POST /auth/logout` 撤销当前令牌（持久化，撤销后 401）；空间令牌可撤销；完全访问文案明示可操作工作区域外任意路径、空间隔离≠文件系统隔离、shell 非沙盒；双空间知识/搜索隔离自测。
3. **无人值守**：调度原子认领（并发/重复 tick 只认领一次，失败 60s 后重试）；重启中断任务转待批准+`needs_confirmation`，不自动重放；排队追问可取消（已有）。
4. **真完成判定**：`completion_status` = verified/partial/unverified/verification_failed/failed；部分完成为终态 `partial`；验证 checks 有失败判 failed；无验证证据如实 unverified，不冒充已验证。
5. **备份恢复**：备份含版本+sha256 校验和、不含供应商密钥/令牌；`GET /backup`、`POST /backup/import`（预检、恢复到独立新空间、预定任务禁用、排队追问取消、不重放任务）、`POST /backup/auto` 自动备份轮转 7 份+状态；删空间默认软删可恢复（`POST /workspaces/{id}/restore`），purge 才硬删。

## 验证
- 自测 461/461（新增 P0 12 项）。
- 本云机部署实测：capabilities/backup/auto/import/logout/撤销后 401。

## 未验证/残留
- 明文 HTTP 公网部署仍需反代 TLS+防火墙（未做，勿直接公网暴露）。
- 浏览器抓取 DNS rebinding 残留；shell 白名单非沙盒。
- 真实模型自主写完整项目、70% 压缩真触发、移动端逐页未验证。
- 文件级变更回滚未做（仅解除关联，如实标注）；任意 shell 操作不可回滚。
- 分工说明：子代理调不动空间 Bot 动作，本轮未真派 sol，由执行方按大脑清单落地。
