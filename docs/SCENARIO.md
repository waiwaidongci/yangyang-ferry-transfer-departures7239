# 离岛轮渡换乘操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `find-journeys` | status |
| 2 | `create-schedule` | release |
| 3 | `upload-schedule` | accepted |
| 4 | `set-transfer-rule` | version |
| 5 | `publish-schedule` | sailings |
| 6 | `find-journeys` | keys |
| 7 | `find-journeys` | keys |
| 8 | `ingest-notices` | applied |
| 9 | `find-journeys` | keys |
| 10 | `ingest-notices` | applied |
| 11 | `find-journeys` | keys, suppressed |
| 12 | `ingest-notices` | applied |
| 13 | `find-journeys` | keys, release |
| 14 | `explain-connection` | eligible, rule_version |
| 15 | `bulletin` | selected_sequences |

调度通报场景（先问乙、甲等待、并发点呼单槽、晚到回话归并与新船报覆盖）另见
[`DISPATCH.md`](DISPATCH.md) 与 `fixtures/dispatch-demo.json`，运行：

```sh
python3 -m service --db state/dispatch.sqlite3 demo --scenario fixtures/dispatch-demo.json
```

该回放共 11 步，关键预期为第 5 步 `dispatch-plan` 的 `ask_first="乙"`、`waiting=["甲"]`，
第 6 步 `dispatch-point` 只放行 `call-yi`（乙）、`call-jia`（甲）排队，第 8 步晚到回话
被更新的乙船报序列 2 取代，柜台答复为 `latest_notice`/`running`（开船）。
