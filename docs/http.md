# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| POST | /v1/consultations | 咨询事件数组（id、sequence、variant=old/new、delivered），登记引文送达 |
| POST | /v1/adoption-receipts | 采用回执数组（id、sequence、consultation_id、citation_id），按回执编号幂等 |
| GET | /v1/effectiveness | 两版咨询量、送达量、采用笔数、采用率及新版减旧版精确差额 |
| POST | /v1/handover-claims | 传入 handover_no，首次领取快照当前已入账读数，同号重领读回同一快照 |
| GET | /v1/handovers | handover_no，断线重试时读回已领交接单 |
| GET | /v1/receipts | consultation_id，查回一笔咨询的全部采用回执（含两段引文的两张） |

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

## 变更发布

导入采用按记录单调递增的序列号。同序列重放只允许内容完全相同。撤回使用 withdrawn=true。
把一页的 ceiling 和返回的 after 带到下一页，可以稳定遍历一次相同的草稿输入区间。

线上返回 generation、revision 和 snapshot，可复核实际使用的发布、策略和文档快照。
预览在同一事务上读取草稿输入和策略。发布可以比较 expected_high_water、expected_checksum 或 expected_preview_checksum。
同时指定 examples 和 require_match=true 时，发布要求每条业务样例命中预期首条结果。
发生写竞争时，先读当前发布，再由操作人决定是否重新提交。

回滚使用目标历史版本的成员范围，在里面使用现行记录和现行策略。已撤回的数据继续保持撤回。

可观察查询把命中结果挂到当时的 generation。回执只接受实际曝光的条目及同一身份，重复事件计一次。

如果导入草稿或回滚后的在线成员范围与输入不一致，业务操作返回版本冲突。发布员明确发布后，业务操作才会继续。

## 引证交接单

咨询登记与采用回执写入需要 edit 权限，并携带 Idempotency-Key；成效查询、交接单领取与回执查询只需 handover 权限（viewer 及以上）。

- 采用率以“拿到引文的咨询数”为分母；采用笔数按“咨询 × 引文”去重计数，同一笔咨询采用两段引文算两笔，对应两张都可经 `/v1/receipts` 查回的回执。同一回执编号重复送达只算一张；同一咨询同一段引文的不同编号回执会被拒绝。
- 采用率差额定义为新版采用率减旧版采用率，响应同时给出浮点值 `new_minus_old` 和精确分数 `exact_fraction`（分子/分母），浮点值与按实收回执重算的比例差额误差不超过十亿分之一；`leader` 为 `new`、`old` 或 `tie`。
- `/v1/handover-claims` 按交接号领取：首次领取在一个写事务内快照当时已入账的完整读数；同号重领或并发领取永远读回同一份快照。迟到回执只影响之后另开的新交接号，已领单据不受影响，保证柜台按某个已入账时点的一致读数开席。
