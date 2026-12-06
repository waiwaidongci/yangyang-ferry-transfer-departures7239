# 末班船电台选船与调度通报（Radio Dispatch Bulletin）

末班船开前，电台只够问一艘船还开不开。两处售票柜台都在等答复：甲船若停航，
会有 10 人改坐慢船；乙船若停航，会有 2 人今晚无船。调度通报接口要从**船报过期**
的船里挑一艘，并告诉值班员先问谁、谁还得等。实现位于 `service/domain/dispatch.py`，
动作注册在 `service/domain/workflow.py`；只依赖标准库与既有班表、动态电报、换乘成本模型。
可执行的完整场景在 `fixtures/dispatch-demo.json`，测试在 `tests/test_dispatch.py`。

## 业务规则与实现对应

1. **候选只来自船报过期且被待答复行程引用的船。**
   `dispatch.plan` 用 `notices.timing_alerts(now, notice_max_age)` 取 `stale` 桶
   （`now - received > max_age`，默认 90 分钟；撤班在 `cancelled` 桶、未到时间的
   船报在 `future` 桶）。两处柜台的行程经 `parse_counters` 解析，兼容
   `counters[].waiting[]`、顶层 `waiting`、`boat`/`boats`/`sailings`/`itinerary`
   （`"W01/P21"` 会拆成两段船）以及 `impact` 嵌套对象。新鲜船报、未来船报和已撤班
   船进入 `excluded` 并给出原因，不占用电台。

2. **分别按开船和停航试排，首选一致就免问。**
   `_trial_one` 对每艘候选船构造两份快照：开船世界把该船替换为 `received=now` 的
   新鲜 `running` 报（按班表时刻走），停航世界把它替换为更高序列的 `cancelled`
   报（`notices.effective` 直接屏蔽，召回计数记 `cancelled`）。两份快照都交给
   `journeys.Recall` 复用既有 `(cost, arrival, key)` 稳定排序，取各自第一键
   `open_top`/`closed_top`。两者相同（`same_first_choice=true`）说明问不问该船都
   不改变柜台首选，船进入 `exempt`，本轮不呼叫。没有活动班表或 OD 时退化为
   `_fallback_trial`，用请求里的 `key`、`alternative` 与后果标注比较。

3. **后果严重度优先于人数：先问乙，甲等待。**
   排序键为 `(CONSEQUENCE_RANK[consequence], -passengers, boat)`：
   `no_service`（今晚无船，rank 0）> `slow_boat`（换坐慢船，rank 1）>
   `reroute`（普通改乘，rank 2）> `unknown`（rank 3）；同档才按受影响人数降序、
   船键升序。后果优先取请求显式标注（支持 `no_service`/`slow_boat` 及
   “今晚无船”“换坐慢船”等中文别名），缺失时由试排结果推导：开船有首选而停航
   无任何行程即 `no_service`；停航首选时长显著增加（≥15 分钟或 ≥20%）记
   `slow_boat`，否则 `reroute`。示例数据下乙（2 人无船）排在甲（10 人慢船）之前：
   `ask_first="乙"`、`waiting=["甲"]`、`ask_queue=["乙","甲"]`，并生成中文
   `duty_note`：“先问乙：乙若停航，2 人今晚无船。甲还得等：甲若停航，10 人换坐慢船……”。

4. **两处柜台并发点呼，同一时段只能叫出一艘。**
   呼叫落 `dispatch_call` 表，部分唯一索引
   `dispatch_slot_one_call ON dispatch_call(slot) WHERE status IN ('calling','answered')`
   在数据库层保证一个服务分钟槽只有一次发射。`place_call` 在写事务内先查槽位占有者：
   空槽置 `calling` 并返回 `transmitted=true`；已有占有者则置 `queued`，返回
   `queue_position` 与 `occupies_slot_by`。`dispatch-point` 一次接收两处柜台的
   点呼，按第 3 条同一排序键排定先后后逐艘落库，因此优先级最高的乙占槽，甲排队。
   跨连接并发由 `Application` 的 `BEGIN IMMEDIATE` 串行化（见
   `ConcurrentPointCallTests`：16 个线程同槽呼叫，恰有 1 个 `calling`、15 个 `queued`）。
   `dispatch-promote` 把排队呼叫移到未占用的后续槽并转为 `calling`；`call_id`
   重复提交返回原记录（`created=false`），不产生第二通呼叫。

5. **晚到回话归到原呼叫；有更新船报就照新报答复柜台。**
   `dispatch-reply` 必须带存在的 `call_id`；找不到原呼叫直接 422 拒绝，绝不另建呼叫。
   回话写入 `dispatch_reply` 并把原呼叫置 `answered`；`reply_id` 重复幂等。
   `resolve_answer` 比较最新船报快照与回话：船报序列更高（或同序列但时间更晚）即为
   “更新船报”，柜台答复取 `latest_notice` 的状态与中文标签，回话行标记
   `superseded=1`；否则取回话本身（`source="reply"`，支持 `running/cancelled/restored`
   与“开船/停航/复航”中文）。回话无序列时按 `received → arrived_at → created_at`
   的最佳时间戳比较；旧的过期船报（时间早于新鲜回话）不会反超。`dispatch-board`
   汇总每通呼叫的全部回话、按船的当前答复、各槽占用与队列。

## 动作一览

| 动作 | 说明 |
| --- | --- |
| `dispatch-plan` | 纯计算选择（不写状态），返回第 2–3 条的全部证据与值班员话术；别名 `dispatch-bulletin`、`dispatch`、`radio-brief`、`dispatch-select`、`dispatch-ask`、`select-boat`、`ask-boat`、`query-boat` |
| `dispatch-call` | 单通点呼与单槽闸门；别名 `radio-call`、`call-boat` |
| `dispatch-point` | 两处柜台并发点呼的批量优先级落槽；别名 `dispatch-concurrent-calls` |
| `dispatch-reply` | 回话归并与最新船报裁决；别名 `record-reply`、`ingest-reply`、`radio-reply` |
| `dispatch-board` | 呼叫/回话/队列/答复读模型；别名 `dispatch-status`、`radio-board` |
| `dispatch-promote` | 排队呼叫改到后续空槽发射 |
| `bulletin`（扩展） | 原有水报/序列契约不变；请求含 `counters`/`waiting` 时附加调度选择 |

## 复现示例

```sh
python3 -m service --db /tmp/dispatch.sqlite3 demo \
  --scenario fixtures/dispatch-demo.json
python3 -m service --db /tmp/dispatch.sqlite3 dispatch-plan --json '{
  "now": 500,
  "counters": [
    {"counter":"West柜台","origin":"West","destination":"Reef","waiting":[
      {"boat":"甲","passengers":10,"consequence":"slow_boat","alternative":"慢船"}]},
    {"counter":"Pier柜台","origin":"Pier","destination":"Reef","waiting":[
      {"boat":"乙","passengers":2,"consequence":"no_service"}]}
  ]}'
```

预期关键输出：`ask_first="乙"`、`waiting=["甲"]`。
