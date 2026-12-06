# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 调度通报与电台点呼动作

末班前电台同一时段只能叫出一艘船。`dispatch-plan` 读取两处柜台 `counters[].waiting[]`
（每条行程含 `boat`/`boats`、`passengers`、`consequence`（`no_service`/`slow_boat`/`reroute`）、
可选 `alternative` 与 `origin`/`destination`），结合 `now`、`notice_max_age`（默认 90）
从过期船报中选船：每艘候选船做开船/停航双试排，首选一致者列入 `exempt` 免问；
其余按后果严重度（无船 > 慢船 > 改乘）、人数、船键排序，返回 `ask_first`、`waiting`、
`ask_queue`、`plan[].trials` 与中文 `duty_note`。

| 动作 | 输入 | 结果 |
| --- | --- | --- |
| `dispatch-plan`（别名 `dispatch-bulletin`、`dispatch`、`radio-brief`、`dispatch-select`、`select-boat`、`ask-boat` 等） | `now`、`counters`、`notice_max_age` | `ask_first`、`waiting`、`ask_queue`、`exempt`、`plan`、`duty_note` |
| `dispatch-call`（别名 `radio-call`、`call-boat`） | `slot`（服务分钟）、`boat`、可选 `call_id`、`counter`、`passengers`、`consequence` | `status`（`calling`/`queued`）、`queue_position`、`occupies_slot_by` |
| `dispatch-point`（别名 `dispatch-concurrent-calls`） | `slot`、`calls[]`（两处柜台并发点呼） | 按危害排序后 `transmitted_boat`、`queued_boats`、`boats_order` |
| `dispatch-reply`（别名 `record-reply`、`ingest-reply`、`radio-reply`） | `call_id`（必填，归到原呼叫）、`state`（`running`/`cancelled`/`restored` 或中文）、可选 `sequence`、`received`、`arrived_at`、`late`、`reply_id` | `correlated`、`answer_source`（`latest_notice`/`reply`）、`answer_state`、`superseded` |
| `dispatch-board`（别名 `dispatch-status`、`radio-board`） | 可选 `now` | `calls`（含 `replies` 与 `answer`）、`queue`、`answers`（按船）、`slots`、`stale` |
| `dispatch-promote` | `call_id`、可选目标 `slot` | 排队呼叫转到空闲时段并 `calling` |

`bulletin` 在请求带 `counters` 或 `waiting` 时，会在原有 `selected_sequences`/时间窗结果之外
附加 `dispatch` 选择对象及 `ask_first`/`waiting`/`duty_note` 等顶层字段；不带柜台输入时响应不变。
端到端回放见 `fixtures/dispatch-demo.json` 与 `docs/DISPATCH.md`。
