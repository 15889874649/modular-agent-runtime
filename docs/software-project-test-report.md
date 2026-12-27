# 软件程序项目实测报告

- 时间: 2026-12-27 01:00:25 (北京时间)
- 方式: `python3 tests/software_project_test.py` 真起服务走 HTTP,临时目录隔离,标准库零依赖
- 项目: tasklite 任务管理 CLI(pyproject/README/包代码/CLI/单测)

## 结论(两层口径,不混报)

- **工具链层 14/14 通过**: 工作区域+shell+文件产物能支撑多文件生成→测试→修 bug→打包→下载校验→解包复测。
- **自主层未达标**: 仓库无供应商/模型绑定(MockBrain+本地执行器),对话下发只产出 goal txt,不产出项目文件;且执行模型当前只有单次文本产出(ModelExecutor 落单个 md),无工具循环/多文件落盘协议,即使绑真实模型也不能自主迭代写完整项目。需补: 执行模型工具调用循环(shell/文件读写)+多文件产物协议+测试失败回喂修复。

| 层 | 场景 | 结果 | 证据 |
|---|---|---|---|
| B工具链 | 工作区域配置 | ✅ 通过 | /tmp/swproj-51j97rhs/work |
| A自主 | 仓库无供应商/模型绑定(自主前提缺失) | ✅ 通过 | providers=0 bindings=0 |
| A自主 | 对话下发后真产出多文件项目 | ❌ 未通过 | state=done decision=mock executor=本地执行器 sandbox=['task-3669aedc30e3.txt'] |
| B工具链 | 建项目目录 | ✅ 通过 | mkdir -p tasklite/src/tasklite tasklite/tests |
| B工具链 | 多文件项目生成(10文件) | ✅ 通过 | .gitignore, README.md, pyproject.toml, src/tasklite/__init__.py, src/tasklite/__main__.py, src/tasklite/cli.py, src/tasklite/models.py, src/tasklite/store.py, tests/test_cli.py, tests/test_store.py |
| B工具链 | 项目规模(文件/行数) | ✅ 通过 | 10 files, 261 lines |
| B工具链 | 首跑测试抓到预埋bug(search大小写) | ✅ 通过 | exit=1 FAIL: test_search (test_cli.CliTest.test_search) |
| B工具链 | 修复bug(补丁落盘) | ✅ 通过 | patched |
| B工具链 | 复测全过 | ✅ 通过 | Ran 9 tests in 0.023s / OK |
| B工具链 | CLI冒烟(add/done/search/stats) | ✅ 通过 | [ ] #1 Write Report (work) / [ ] #2 买牛奶 / [x] #1 Write Report (work) / search: [x] #1 Write Report (work) / total=2 done=1 open=1 rate=50% |
| B工具链 | 打包zip(无pycache/数据文件) | ✅ 通过 | 10 entries, 4757B |
| B工具链 | 产物上传文件区 | ✅ 通过 | file_id=571c8b6f1e5d4792a8538790170d6397 size=4757 |
| B工具链 | 产物关联任务 | ✅ 通过 | task=3669aedc30e3 |
| B工具链 | 任务产物列表可查 | ✅ 通过 | artifacts=1 |
| B工具链 | 产物下载sha256一致 | ✅ 通过 | sha256=6dd17f93656e169a… header=6dd17f93656e169a… |
| B工具链 | 解包干净目录复测全过 | ✅ 通过 | Ran 9 tests in 0.015s / OK |

## 说明

- 修 bug 为预埋 bug(search 大小写敏感)由项目自带测试抓出后打补丁复测,证明测试-修复闭环的工具链,不证明模型自主修复。
- 打包排除 __pycache__/*.pyc/运行时 JSON;下载 sha256 与打包文件一致;解包到干净目录复测全过。
