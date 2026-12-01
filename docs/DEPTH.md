# 业务模块与运行边界

## 功能模块

| 模块 | 业务模块 | 功能 | 核心代码 | 单元测试 |
|---|---|---|---|---|
| M1 | voucher_intake | 解析请求、约束与可检索词 | `src/mealrelay/voucher_intake/interpretation.py` | `tests/test_voucher_intake.py` |
| M2 | counter_feed | 按发布时钟选择当前版本 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py` |
| M3 | meal_channels | 编制候选与来源证据 | `src/mealrelay/meal_channels/ranking_signals.py` | `tests/test_meal_channels.py` |
| M4 | stock_withdrawals | 过滤不符合执行约束的记录 | `src/mealrelay/stock_withdrawals/restrictions.py` | `tests/test_stock_withdrawals.py` |
| M5 | lunch_mix | 择优与明确降级 | `src/mealrelay/lunch_mix/ordering.py` | `tests/test_lunch_mix.py` |
| M6 | handoff_board | 产出操作回执并汇总 | `src/mealrelay/handoff_board/outcome.py` | `tests/test_handoff_board.py` |

## 退化边界

| 边界 | 输入 | 风险 | 处理 | 代码位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-45 | 组合字符、全角符号与 Emoji 混排 | 重写前后无法定位原文 | 保留原文 Unicode 区间 | `src/mealrelay/voucher_intake/service.py` | `tests/test_voucher_intake.py::TestRequest::test_unicode_offsets` |
| TRAP-42 | 未来记录已到达但还未生效 | 提前参与结果 | 在读视图和候选来源按事件时间裁剪 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py::TestEdition::test_future_record_is_absent_at_query_time` |
| TRAP-26 | 旧游标与新游标竞争发布 | 覆盖当班变更 | 事务内对比游标并拒绝旧写入 | `src/mealrelay/counter_feed/service.py` | `tests/test_counter_feed.py::TestEdition::test_stale_publication_is_rejected` |
| TRAP-54 | 规则或档案切换后复用旧检索结果 | 用旧来源生成新回执 | 当前来源摘要与可见列表共同标识，发布和回滚重算 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py::TestEdition::test_version_replay_restores_old_index` |
| TRAP-43 | 召回源空集 | 除零或误发一个兜底条目 | 明确零覆盖与空召回 | `src/mealrelay/meal_channels/service.py` | `tests/test_meal_channels.py::TestCandidate::test_empty_corpus_remains_defined` |
| TRAP-23 | 临时限制结束时刻 | 相邻窗口被重复禁用 | 使用半开窗口 | `src/mealrelay/stock_withdrawals/contracts.py` | `tests/test_stock_withdrawals.py::TestGate::test_half_open_control_window` |
| TRAP-19 | 全局和单记录限制同时命中 | 规则顺序改变处理结果 | 统一按阶段过滤并对结果归因 | `src/mealrelay/stock_withdrawals/service.py` | `tests/test_stock_withdrawals.py::TestGate::test_overlapping_rules_are_order_independent` |
| TRAP-53 | 长短和空查询混合批请求 | 候选统计相互影响 | 独立计算候选和排序证据 | `src/mealrelay/handoff_board/service.py` | `tests/test_handoff_board.py::TestWorkflow::test_online_and_separate_batch_agree` |

运营员可使用 inspect 查看切换前后的诊断。人工处理、禁售和权限缺失由服务使用同一套查询链路产生。

## 午市预订板（reserve_board）

检索只返回板上仍有约餐余量的档口；选定档口后签发可兑餐回执，回执状态机为
`issued → in-transit → redeemed`，库存裁剪时可转为终态 `displaced`。

| 规则 | 保证 | 代码位置 | 测试 |
|---|---|---|---|
| 只展示可约档口 | 板上余额=实余−已兑−未偿回执，余额为 0 不返回 | `reserve_board/store.py::available_stalls` | `tests/test_reserve_board.py::test_search_returns_only_bookable_stalls` |
| 末份竞争只成一张 | 全部写操作在 `BEGIN IMMEDIATE` 事务内校验并扣减 | `reserve_board/store.py::book` | `test_concurrent_bookings_for_last_portion_exactly_one_wins` |
| 重试不重复占份 | `(viewer,order_key)` 唯一约束，同键重放原回执；换条款返回 409 冲突 | `reserve_board/store.py::book` | `test_same_order_retry_does_not_occupy_twice` |
| 裁剪不变式 | 已兑 + 未偿回执 ≤ 实余；裁剪低于已兑直接拒绝，事务内复核 | `reserve_board/store.py::cut_stock` | `test_cut_cannot_go_below_already_redeemed_portions` |
| 改约可查 | 被裁回执带原因码、裁剪单号与改约指引，禁止再标在途/兑餐 | `reserve_board/store.py::lookup` | `test_displaced_receipt_reports_rebooking_state` |

### 改约排序策略（FR7/FR8）

库存只够兑付部分旧单时，`reserve_board/policy.py` 用全序确定哪些回执保留，任何人重算结果一致：

1. **在途优先**：已 `in-transit` 的回执排在前面（持有人已在路上）；
2. **小单优先**：同状态下份数少的排前，优先保住更多户；
3. **早签优先**：同份数按签发时间排前；
4. **回执 ID 兜底**：最后一个确定性维度，杜绝并列。

策略是带证据的贪心装箱：按顺序装入直到耗尽裁剪后的份数预算，其余置 `displaced`。
因此一张在途大单（如 3 份）在预算只够两户小单（各 1 份）时也会被改约——系统选择保户数，
并在 `ranking_evidence` 中逐单记录排名键与 kept/displaced 决策（见
`test_early_large_in_transit_order_may_lose_to_more_households`）。

