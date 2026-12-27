# 常用任务实测报告

- 时间: 2026-12-27 01:12:06 (北京时间)
- 方式: `python3 tests/fulltest.py` 真起服务走 HTTP,临时目录隔离,标准库零依赖
- 口径: 生图为 mock 供应商(无真实密钥);example.com 为真外网抓取,失败如实记录不判整体失败

| 场景 | 结果 | 证据 |
|---|---|---|
| 工作区域配置 | ✅ 通过 |  |
| 写文件 | ✅ 通过 | 你好,模块化Agent |
| 改代码-先复现bug | ✅ 通过 | exit=1 |
| 改代码-修复后通过 | ✅ 通过 | fixed |
| 查资料 browser fetch example.com | ✅ 通过 | status=200 title=Example Domain chars=156 error= |
| 生图无密钥如实报错 | ✅ 通过 | 尚未配置生图:先在设置里添加 kind=生图 的供应商并绑定生图模型 |
| 生图 mock 供应商出图落产物 | ✅ 通过 | model=mock-img files=1 |
| 整理文件按扩展名归档 | ✅ 通过 | ['log', 'md', 'py', 'txt'] |
| 定时巡查触发+下次时间 | ✅ 通过 | fired=['8d84bbf7287f'] next_in_s=3599 |
| 多步-子代理并行汇总 | ✅ 通过 | done=3/3 by_state={'done': 3} |
| 多步-执行中追问排队下发 | ✅ 通过 | queued=True followup_state=done |
| 失败重试(升级后重试成功) | ✅ 通过 | state=done attempts=2 escalations=1 |
| 对话下发任务完成 | ✅ 通过 | done |
| 上下文混合策略接口 | ✅ 通过 | {'used_tokens': 255, 'budget_tokens': 8000, 'pct': 3.2, 'raw_pct': 3.2, 'estimated': True} |
| 托管引擎只读接口 | ✅ 通过 |  |

确定性项 **14/14** 通过;全部 15/15。

## 已知边界(不冒充)

- 上下文 token 用量为估算(CJK 约 1 字/token),非模型分词器真值;
  压缩摘要为抽取式(逐条首句),原文保留可展开,非语义总结。
- 托管引擎「主动跟进」为只读派生提示,不自动发送/执行。
- 生图真实供应商未测(无密钥),mock 只证明调用/落盘/预览链路。
- 前端为静态壳 + API 轮询/SSE,悬停/放大/圆环等交互以 UI 代码与
  自测字符串断言为准,未做浏览器真机截图验收。
