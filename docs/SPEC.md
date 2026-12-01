# 业务接口与发布契约

`POST /lunch` 接收对象。`text` 为查询内容，`context` 包含业务参数，`limit` 限制返回条数。
`session` 与正整数 `turn` 必须一起出现。只有运营角色可以显式回放 `at`。时间为 UTC Unix 秒，区间左闭右开。
请求中的角色字段不参与授权。HTTP 角色由凭证分配，CLI 的 `--role` 由已获本地数据库访问权限的操作员传入。

`GET /healthz` 返回健康状态和当前发布游标。`GET /routes` 列出所有路由。
`POST /lunch/batch` 接收最多 30 个无会话请求，返回逐条结果与汇总。
`POST /lunch/inspect` 返回查询归一、来源、许可过滤、召回和排序的统计，需要运营角色。

## 发布与回滚

`POST /publications` 需要 `expected_cursor`、`effective` 和 `patch`。
`records` 用于全量档案，`changes` 接收包含 `action`、`id`、`at` 的记录级事件。`upsert` 另带 `record`。
档案记录需要 `id`、`label`，可带 `begin`、`until`、`updated`、`text`、`tags`、`roles` 与 `meta`。
发布游标单调递增。SQLite 事务并发比较当前游标。冲突返回 409，运营员可查看 `GET /versions` 后重提。
回滚请求提供 `expected_cursor`、`generation`、`effective`。回滚产生新游标，保留中间发布历史。
回执包含游标、来源摘要、原因码、匹配证据和实际业务行动。需要转人工时 `status` 为 `manual-review`。

## 身份与部署

`OPERATOR_KEY` 提供运营密钥。`READER_KEYS` 为 JSON 对象，键是读取密钥，值形如 `{"id":"reader-01","roles":["membership"]}`。
`--sample` 会加载演示角色和固定时钟，供本机操作。服务接收最大 512 KB 的请求体。持久化文件启用 SQLite WAL。
具体的档案字段、查询、变更与业务状态可以查看本工程自带的数据文件。

## 午市预订板

预订板与决策库共用同一个 SQLite 文件，表名统一以 `rb_` 开头，写操作走 `BEGIN IMMEDIATE` 串行化。

| 路由 | 角色 | 说明 |
|---|---|---|
| `POST /board/seed` | 运营 | 按当前发布档案的 `capacity-reserved-buffer` 初始化档口库存 |
| `GET /board/stalls` | 读取 | 只返回板上余额大于 0 的档口，附实余、已兑、已承诺与可约份数 |
| `POST /board/bookings` | 读取 | 入参 `stall_id`、`order_key`、`portions`；同 `order_key` 重试幂等返回原回执，售罄或条款冲突返回 409 |
| `POST /board/cuts` | 运营 | 临时下调 `new_stock`；低于已兑份数拒绝，超出预算的回执按改约策略置 `displaced`，返回逐单排名证据 |
| `POST /board/transit` | 读取 | 回执标记在途；`displaced` 回执被拒绝 |
| `POST /board/redemptions` | 读取 | 兑餐并永久占用实余；`displaced` 回执被拒绝 |
| `POST /board/receipts/lookup` | 读取 | 入参 `receipt_id`；被改约回执返回 `rebooking.state=needs-rebook`、裁剪单号、原因与改约指引 |

回执 ID 由 `(viewer, order_key)` 派生，因此同一订单的重试永远落到同一条记录，不会二次占份。
裁剪产生的 `cut_id` 同样确定性派生，裁剪历史保存在 `rb_cuts` 表。

