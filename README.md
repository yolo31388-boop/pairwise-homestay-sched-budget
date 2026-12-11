# pairwise-homestay-sched-budget

## 场景

民宿房东在多个平台开放同一间房源，房态日历与保洁排期需要统一调度。本流水线修复六类线上问题：

| # | 业务问题 | 处理规则 |
|---|----------|----------|
| 1 | 同一间房两个平台都可订，周末被订两次 | 同房间入住区间按半开区间做重叠检测，任意平台的重叠订单拒绝（`double_booked`），退房当天可接新入住 |
| 2 | 客人退订后日历仍占用、保洁照样上门 | 退订释放日历，并联动取消该订单关联的未完成保洁任务 |
| 3 | 前一晚晚退房、次日 10 点入住来不及打扫 | 相邻订单间隔小于保洁时长时拒绝新订单（`turnover_gap_too_short`） |
| 4 | 保洁排期与入住只差半小时，客人到了没收拾 | 保洁结束须早于下一单入住一个就绪余量（默认 30 分钟），否则任务拒绝（`ready_margin_violation`） |
| 5 | 改期后原日期清洁任务没取消 | 改期先取消旧区间未完成保洁、再按新区间重排；新区间不合法则整单拒绝、原排期不变 |
| 6 | 旺季一天六单，保洁只排了两个 | 保洁员每日容量上限，超额任务标记 `unscheduled`/`capacity_exceeded`；注册新保洁员后自动补排 |

## 接口

入口为 `fullstack/pipeline.py`，目录结构与函数签名保持不变：

- `prepare(items)`：可选的批量预处理，返回归一化事件列表（可直接回传给 `process`）。
- `process(batch, options=None)`：处理一批业务记录，返回与 `batch` 等长的结果列表；状态跨批累积。
- `reset()`：清理全部跨批状态（订单日历、保洁任务、容量与幂等缓存）。

### 输入事件

每条记录是一个 dict，事件类型由 `type`（或 `event`/`action`/`事件类型` 等别名）识别；缺省时按字段结构推断。字段支持中英文别名（如 `订单号`/`booking_id`、`房间号`/`room_id`）。

| 事件 | type 取值 | 关键字段 |
|------|-----------|----------|
| 预订 | `booking`（默认） | `booking_id` `room_id` `platform` `check_in` `check_out` |
| 退订 | `cancel` | `booking_id`（房间等属性自动从订单继承） |
| 改期 | `reschedule` | `booking_id` `new_check_in` `new_check_out` |
| 保洁任务 | `cleaning` | `clean_id` `room_id` `clean_start` `clean_end` 可选 `cleaner_id` |
| 保洁员注册 | `cleaner` | `cleaner_id` `capacity`（每日任务上限） |

日期支持 `date`/`datetime` 对象与 `"YYYY-MM-DD"`、`"YYYY-MM-DD HH:MM"`、ISO 字符串；纯日期按默认入住 14:00、退房 12:00 补全。

### options（均可缺省）

| 参数 | 默认值 | 含义 |
|------|--------|------|
| `checkin_time` | `14:00` | 纯日期的默认入住时刻 |
| `checkout_time` | `12:00` | 纯日期的默认退房时刻 |
| `cleaning_duration_minutes` | `60` | 一次翻台保洁所需时长 |
| `ready_margin_minutes` | `30` | 保洁结束须早于入住的就绪余量 |
| `default_cleaner_capacity` | `3` | 未注册保洁员时的全局每日容量 |

### 输出

与输入等长，每条结果包含：

- `ok` / `accepted` / `decision`（`accepted` `rejected` `cancelled` `rescheduled` `scheduled` `registered`）
- `reasons`：硬拒绝原因；`warnings`：软告警（订单仍接受，如容量超额）
- `conflict` / `conflict_booking_ids`：重复预订冲突
- `turnover_feasible`：翻台时间是否足够
- `capacity_exceeded` / `unscheduled`：容量超额、任务待补排
- `cleaning_tasks`：本次产生/登记的保洁任务；`cancelled_cleaning_tasks`：本次联动取消的任务

### 语义保证

- 不修改输入对象；空批返回 `[]`；输出确定可复现，同内容重复提交幂等。
- 半开区间 `[check_in, check_out)`：退房当天允许新入住。
- 拒绝类结果不会改动既有日历与排期。

## 测试

```bash
python3 -m pytest tests/ -q
```

30 个用例分别覆盖六类问题的正反场景与接口约定（等长输出、空批、入参不变、确定性、reset 隔离、跨批状态、幂等、性能）。
