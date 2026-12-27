# KOLSuccess Agent Bridge 运行报告

## 执行摘要
- 筛选通过达人数：2
- 邀请计划统计：拟入队=2，拆下批=0，跳过=0，去重=0
- 隔离异常总数：4（详见 `errors.log`）

## 可推进

| 对象标识 | 分类 | 证据 | 建议下一步 |
| --- | --- | --- | --- |
| c_001 | 可推进 | 筛选通过：platform=TikTok, followers=85000, hasContact=true | 纳入候选邀请名单，待人工确认后进入批量计划。 |
| c_002 | 可推进 | 筛选通过：platform=TikTok, followers=85000, hasContact=true | 纳入候选邀请名单，待人工确认后进入批量计划。 |
| invite_result:c_001 | 可推进 | status=queued（已入待发送队列，不等于已送达） | 继续观察异步投递结果，尚未送达前不得向用户承诺已发送。 |
| invite_result:c_timeout | 可推进 | status=failed/drain_budget_exceeded（30000ms 排空预算到期，未完成投递） | 需重试：等待下一轮调度认领重试（绝不标为 sent 或永久失败，超出有限重试上限再升级人工） |
| thread_stale | 可推进 | 旧事件版本 incoming=4 <= current=5，已忽略（applied=false，已纳入本地报告审计） | 丢弃过期版本事件，不覆盖最新议价状态。 |

## 需补信息

| 对象标识 | 分类 | 证据 | 建议下一步 |
| --- | --- | --- | --- |
| invite_result:c_003 | 需补信息 | status=skipped/no_email（未入队） | 向品牌方如实汇报未入队原因并补齐有效资料或核对去重，严禁表述为已送达。 |
| invite_result:c_dup_mail | 需补信息 | status=duplicate/duplicate_email（未入队） | 向品牌方如实汇报未入队原因并补齐有效资料或核对去重，严禁表述为已送达。 |
| proj_summer_2026:c_003 | 需补信息 | 筛选排除=no_contact（hasContact != true，未纳入邀请计划） | 补全有效联系方式后再参与筛选与计划（未入队、未投递） |
| thread_mismatch | 需补信息 | negotiationItems(2) 与 deliverables(3) 长度不一致或为空 | 补齐或对齐议价明细与交付物数量（长度必须相等）后再出草稿。 |

## 需人确认

| 对象标识 | 分类 | 证据 | 建议下一步 |
| --- | --- | --- | --- |
| proj_summer_2026:c_001 | 需人确认 | 计划状态=planned/ready_for_confirmation（拟入队（待人确认，不等于已送达）） | 由品牌方人工确认后方可落库入队（当前仅计划，未发送） |
| proj_summer_2026:c_002 | 需人确认 | 计划状态=planned/ready_for_confirmation（拟入队（待人确认，不等于已送达）） | 由品牌方人工确认后方可落库入队（当前仅计划，未发送） |
| thread_ok | 需人确认 | negotiationItems(2) 与 deliverables(2) 对齐（仅草稿校验，未执行写操作） | 由品牌方人工确认后，再由服务端校验归属、threadVersion 与 idempotencyKey 提交。 |

## 越权拒绝

| 对象标识 | 分类 | 证据 | 建议下一步 |
| --- | --- | --- | --- |
| auth_check_01 | 越权拒绝 | 身份认证失效或资源归属校验未通过（403），操作已拦截 | 请由品牌方重新完成授权并核对资源归属，Agent 侧不保存任何会话凭据或密钥。 |
| thread_readonly | 越权拒绝 | 报价已确认并生成合作订单，当前仅允许只读查状态，禁止写操作 | 改用只读查询查看订单状态，不得再次发起议价写入。 |

## 成本受限

| 对象标识 | 分类 | 证据 | 建议下一步 |
| --- | --- | --- | --- |
| quota_check_01 | 成本受限 | 触发配额预检限流（429），请在 30 秒后重试；未发起上游请求且未预扣积分 | 等待 30 秒后使用相同幂等键重试，勿并发多开会话绕过账号配额。 |
