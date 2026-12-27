# KOLSuccess 品牌达人合作平台 Agent 接入笔试答卷

---

## 第 1 题：需求拆解与权限边界

### 1.1 需向产品/业务方澄清的问题（5 项）

| 序号 | 澄清问题 | 影响的开发步骤 |
| --- | --- | --- |
| 1 | **单批超 200 去重有效邮箱的分批机制**：输入 >1000 行直接拒绝；当输入 ≤1000 行但去重有效邮箱 >200 时，建议截断前 200 放入当前批次、剩余提示拆入下一批（还是整批拒绝，需与业务最终确认）。 | 影响第 3 步 `plan_invite_batch` 计划输出结构、分批提示逻辑及单测边界校验。 |
| 2 | **配额计数主体与共享策略**：付费搜索/邮箱提取的“同一用户未完成上限 3、60 秒内最多 30 次”中，“同一用户”是否等同于**品牌主账号/计费用户**？多个 Agent 会话或网页端操作是否共享同一配额池？ | 影响第 2 步 `429` 限流提示文案与第 4 步 n8n/Claude Code 的并发控制与重试退避策略。 |
| 3 | **`keyword` 模式的模糊包含与改写扩展**：按 `aiQuery` 搜达人名称时，建议采用大小写不敏感模糊包含，后续可引入类似 RAG 的多角度查询词改写；需确认首期接口是否仅支持单关键词匹配及分页上限。 | 影响第 2 步 `screen_creators` 参数范围约束及第 3 步 `filter_creators` 筛选实现。 |
| 4 | **邀请邮件正文的合法来源**：规则要求“无内容不发空邮件”（规则层必拦空内容）；保留为配置项，支持用户选择“平台预设模板 ID（稳定）”或“Agent 生成标题/正文草稿（个性化但需人工确认）”。 | 影响第 2 步 `plan_invite_batch` 入参 Schema 设计与第 3 步空内容校验逻辑。 |
| 5 | **交付追踪写操作的确认人、范围与有效期**：所有追踪写操作（登记视频、改成本/标签、隐藏、刷新、加标签）均走人工确认并校验归属人；需确认可批复的授权人角色范围，以及单次人工确认的有效期（是否仅限单次动作）。 | 影响第 1 步权限矩阵落地及第 4 步人类确认门禁校验。 |

---

### 1.2 单人单周期可交付任务表（覆盖契约、权限、Agent 接入、验证四层）

| 层级 | 任务 | 产出物 | 验收条件 | 依赖 | 风险与应对 |
| --- | --- | --- | --- | --- | --- |
| **契约层** | 定义 3 个受控工具输入 Schema 与统一输出/错误映射 Schema | 工具契约文档、JSON Schema（`screen_creators` / `plan_invite_batch` / `draft_negotiation`） | 参数类型、必填与范围完整；显式剔除禁用字段（自定义邮箱、`threadVersion` 等）；`429`、`401/403`、`drain_budget_exceeded` 均有脱敏映射 | 澄清问题 1、3、4 | 契约字段与后端实际参数不一致 → 先以平台规则锁定最小必需字段并预留映射适配层 |
| **权限层** | 梳理三类权限边界与服务端校验规则，落地凭据隔离规范 | 权限矩阵清单、系统 Prompt 安全规则、配置说明（无密钥模板） | 7 个关键项边界清晰；Agent 侧零硬编码密钥/Cookie；所有写操作与发信必须经人类确认门禁 | 澄清问题 2、5 | Agent 幻觉绕过限制或透传上游错误体 → 工具层强制参数校验+统一错误脱敏模板 |
| **Agent 接入层** | 实现本地规则引擎与 `call_tool` 桥接 CLI，并编写 Claude Code / n8n 接入骨架 | `agent_bridge.py`、Claude Code Skill/MCP 骨架、n8n HTTP 工作流骨架 | 正确过滤 `hasContact=true`、去重并限制 200/1000 边界、校验议价长度对齐；四类异常隔离落盘 `errors.log` 且不中断批次 | 契约层、权限层 | `drain_budget_exceeded` 被误判为永久失败或 `skipped` 被报为已发送 → 强约束状态文案映射 |
| **验证层** | 构造全分支 `fixtures.json` 与单元测试，完成幂等性、脱敏与真实自查核对 | `test_agent_bridge.py`（≥6 用例）、`report.md`、`errors.log`、`README.md`、自查记录 | 全部单测通过；同输入连续跑两次 `report.md` 字节级一致；无敏感信息进入 Git；核对输出无人工篡改 | Agent 接入层 | 测试样例遗漏并发/空邮件/旧事件回退边界 → 对照平台规则逐条建立边界测试用例 |

---

### 1.3 三类权限清单与规则依据

#### A. 可读可建议（Agent 可直接执行查询、统计、生成计划/草稿，不改业务状态）
1. **只读筛选达人列表**：按 `platform`、`region`、`language` 等条件过滤并排除 `hasContact != true` 的达人。
   - *依据*：背景原则“Agent 只做查询、计划和草稿”及规则 1（筛选与排除规则）。
2. **生成批量邀请计划（不落库、不入队）**：基于达人列表与项目状态标记 `planned（待确认）` / `skipped/no_email` / `skipped/project_expired` / `duplicate_*`，给出分批建议；仅当服务端真正落库入队后才标记为 `queued`（且送达需另有投递证据）。
   - *依据*：背景原则及规则 2（去重、200/1000 限制与逐行状态预判）。
3. **生成报价与议价建议草稿（只校验对齐，不提交）**：对比 `negotiationItems` 与 `deliverables` 长度是否一致，起草还价建议话术。
   - *依据*：规则 3（长度一致性约束）及背景原则。
4. **已确认订单与交付追踪只读查询**：报价确认形成合作订单后只读查状态，以及调用读接口查看交付追踪数据。
   - *依据*：规则 3（“报价确认后才有合作订单，之后可只读查状态”）与规则 4（“读接口不写库”）。

#### B. 需人确认（涉及对外发送或任何服务端状态写入，Agent 仅出草稿/申请，必须由人显式确认）
1. **批量发送（确认落库与入队发信）**：确认触发先落库再入队、按内容发送合作邀请邮件。
   - *依据*：背景原则（“对外发信……必须由人确认”）与规则 2（先落库再入队、无内容不发空邮件）。
2. **议价写操作（还价 / 接受 / 拒绝）**：提交议价变更请求（由服务端校验品牌身份、归属与 `threadVersion`/`idempotencyKey`）。
   - *依据*：背景原则（“议价确认和任何数据改动都必须由人确认”）与规则 3（明确定义还价/接受/拒绝为写操作）。
3. **报价确认**：最终确认报价并生成合作订单。
   - *依据*：背景原则（涉及交易确认与订单创建）与规则 3（“报价确认后才有合作订单”）。
4. **追踪写操作（登记视频、改成本/标签、隐藏条目、刷新、加标签）**：全部追踪写操作始终要求人工确认并校验归属人。
   - *依据*：背景原则（“任何数据改动都必须由人确认”）与规则 4（明确列出五类写操作且需校验归属人）。

#### C. 绝对禁碰（Agent 不得读取、传参、修改或持有）
1. **请求体邮箱**：Agent 不得接受用户指定的自定义收件邮箱，也不得向发信接口透传邮箱字段。
   - *依据*：规则 2（“收件邮箱由服务端解析，请求体邮箱一律不采信”）。
2. **积分余额**：Agent 不得覆写、抵扣或篡改积分余额字段，仅以服务端返回为准。
   - *依据*：规则 1（“积分余额以服务端为准，客户端不能覆写”，且 `429` 时不预扣积分）。
3. **凭据（数据库凭据、会话 Cookie/Token、服务端密钥、支付权限）**：Agent 侧不持有、不落盘、不回显任何鉴权凭据与支付能力。
   - *依据*：背景原则（“Agent 不持有数据库凭据或支付权限”）及提交安全规范。

---

### 1.4 工程师同步消息（≤150 字）

> 【同步】品牌达人平台 Agent 接入已完成接口契约与权限边界梳理（只读出建议、写操作人工确认、凭据不落 Agent）。现剩 5 项口径待定：超 200 邮箱拒收或拆批、主账号是否等同计费用户、关键词匹配范围、邀请文案来源及追踪确认人范围与有效期。请产品与后端于周二 18:00 前反馈，便于联调。

---

## 第 2 题：工具契约与结构化输出

> **设计原则**：契约层通过 `additionalProperties: false` 与显式禁止字段清单，在调用前截断越权参数；所有工具只做「只读筛选 / 计划编排 / 草稿校验」，不产生服务端状态写入或发信副作用。

### 2.1 三个受控工具的输入 JSON Schema

#### 工具 1：`screen_creators`（只读筛选）
- **数据来源**：仅从平台服务端达人索引读取；结果强制要求 `hasContact == true`，积分余额与配额计数由服务端权威维护。
- **禁止参数**：禁止任何积分余额覆写字段（`credits`、`balanceOverride`）、写操作开关或跨租户覆盖字段。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "screen_creators",
  "type": "object",
  "additionalProperties": false,
  "required": [],
  "properties": {
    "platform": {
      "type": "string",
      "enum": ["TikTok", "Instagram", "YouTube"],
      "default": "TikTok"
    },
    "region": {
      "type": "string",
      "minLength": 1,
      "maxLength": 32,
      "default": "Global"
    },
    "language": {
      "type": "string",
      "minLength": 1,
      "maxLength": 32,
      "default": "all"
    },
    "skinTone": {
      "type": "string",
      "minLength": 1,
      "maxLength": 32
    },
    "followerMin": { "type": "integer", "minimum": 0 },
    "followerMax": { "type": "integer", "minimum": 0 },
    "avgViewsMin": { "type": "integer", "minimum": 0 },
    "avgViewsMax": { "type": "integer", "minimum": 0 },
    "gender": {
      "type": "string",
      "enum": ["all", "female", "male", "other"],
      "default": "all"
    },
    "mode": {
      "type": "string",
      "enum": ["pro", "keyword"],
      "default": "pro"
    },
    "aiQuery": {
      "type": "string",
      "minLength": 1,
      "maxLength": 128,
      "pattern": "\\S",
      "description": "当 mode=keyword 时条件必填（非空白），用于按名称模糊包含匹配"
    },
    "limit": {
      "type": "integer",
      "minimum": 1,
      "maximum": 200,
      "description": "可选，1–200；显式传入时在稳定排序后截取前 N 条并传递给下游计划，未传时不截断全量候选"
    },
    "idempotencyKey": {
      "type": "string",
      "minLength": 8,
      "maxLength": 64,
      "description": "用于付费搜索/邮箱提取配额预检的幂等重放放行"
    }
  },
  "if": {
    "properties": { "mode": { "const": "keyword" } },
    "required": ["mode"]
  },
  "then": {
    "required": ["aiQuery"]
  }
}
```

#### 工具 2：`plan_invite_batch`（只出计划，不发送）
- **数据来源**：`projectId` 与达人列表均来自平台已有对象；收件邮箱由服务端解析，Agent 侧仅引用 `creatorId` 计算去重与分批建议。
- **禁止参数**：**严禁**传入自定义收件邮箱（`email`、`recipientEmail`、`customEmails`）、直接发送开关（`sendNow`、`autoDispatch`）或发信队列执行参数。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "plan_invite_batch",
  "type": "object",
  "additionalProperties": false,
  "required": ["projectId", "creatorIds", "contentMode"],
  "properties": {
    "projectId": {
      "type": "string",
      "minLength": 1,
      "maxLength": 64
    },
    "creatorIds": {
      "type": "array",
      "minItems": 1,
      "maxItems": 1000,
      "items": { "type": "string", "minLength": 1, "maxLength": 64 },
      "description": "输入超 1000 行直接拒绝；单批按去重有效邮箱上限 200 截断编排，超出部分建议拆批"
    },
    "contentMode": {
      "type": "string",
      "enum": ["template", "draft"],
      "description": "可配置项：选用平台预设模板 ID 或由 Agent 生成待确认草稿"
    },
    "templateId": {
      "type": "string",
      "minLength": 1,
      "maxLength": 64,
      "pattern": "\\S"
    },
    "subjectDraft": {
      "type": "string",
      "minLength": 1,
      "maxLength": 200,
      "pattern": "\\S"
    },
    "bodyDraft": {
      "type": "string",
      "minLength": 1,
      "maxLength": 4000,
      "pattern": "\\S",
      "description": "防空邮件：选择 draft 时 subjectDraft 与 bodyDraft 均不得为空白"
    }
  },
  "allOf": [
    {
      "if": { "properties": { "contentMode": { "const": "template" } } },
      "then": { "required": ["templateId"] }
    },
    {
      "if": { "properties": { "contentMode": { "const": "draft" } } },
      "then": { "required": ["subjectDraft", "bodyDraft"] }
    }
  ]
}
```

#### 工具 3：`draft_negotiation`（只出草稿，不提交）
- **数据来源**：从只读议价线程拉取 `deliverables` 规格，校验本地 `negotiationItems` 长度与字段合法性后输出待确认建议草稿。
- **禁止参数**：**严禁**传入 `threadVersion`、`idempotencyKey`、`eventId`、`brandId`（品牌身份、归属及并发版本号均只能在人类确认提交时由服务端校验，防止 Agent 伪造或触发状态写入）。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "draft_negotiation",
  "type": "object",
  "additionalProperties": false,
  "required": ["threadId", "actionType", "negotiationItems", "deliverables"],
  "properties": {
    "threadId": {
      "type": "string",
      "minLength": 1,
      "maxLength": 64
    },
    "actionType": {
      "type": "string",
      "enum": ["counter", "accept", "reject"]
    },
    "negotiationItems": {
      "type": "array",
      "minItems": 1,
      "maxItems": 50,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["deliverableKey", "proposedPrice", "currency"],
        "properties": {
          "deliverableKey": { "type": "string", "minLength": 1, "maxLength": 64 },
          "proposedPrice": { "type": "number", "exclusiveMinimum": 0 },
          "currency": { "type": "string", "pattern": "^[A-Z]{3}$" },
          "note": { "type": "string", "maxLength": 500 }
        }
      }
    },
    "deliverables": {
      "type": "array",
      "minItems": 1,
      "maxItems": 50,
      "items": { "type": "string", "minLength": 1, "maxLength": 64 },
      "description": "长度必须与 negotiationItems 严格相等"
    },
    "rationale": {
      "type": "string",
      "minLength": 1,
      "maxLength": 1000
    }
  }
}
```

---

### 2.2 Agent 统一输出 JSON Schema 与三层结构说明

- **结构分层区分**：① **工具网关原始返回**（`ok`/`status_code`/`category`/`blockers`/`recommended_next_action`）；② **面向用户决策的六字段结构**（`AgentActionResult`：`target_id`/`category`/`confidence`/`blockers`/`recommended_next_action`/`evidence`）；③ **CLI `report.md` 表格四列**（`对象标识`/`分类`/`证据`/`建议下一步`）。三者共享同一套 `category` 枚举与脱敏口径。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "AgentActionResult",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "target_id",
    "category",
    "confidence",
    "blockers",
    "recommended_next_action",
    "evidence"
  ],
  "properties": {
    "target_id": { "type": "string", "minLength": 1 },
    "category": {
      "type": "string",
      "enum": ["可推进", "需补信息", "需人确认", "越权拒绝", "成本受限"]
    },
    "confidence": { "type": "number", "minimum": 0, "maximum": 1 },
    "blockers": {
      "type": "array",
      "items": { "type": "string" }
    },
    "recommended_next_action": { "type": "string", "minLength": 1 },
    "evidence": {
      "type": "array",
      "minItems": 1,
      "items": { "type": "string" }
    }
  }
}
```

#### 错误映射规范（严格脱敏，禁止透出上游错误正文）
| 上游异常 / 状态 | 映射 `category` | 对外安全提示与处理规则 |
| --- | --- | --- |
| **`429`（配额预检超限）** | `成本受限` | 仅提取结构化 `Retry-After` 秒数（如“配额受限，请在 N 秒后重试”）；明确未发起上游扣费请求、未预扣积分；禁止透出上游 raw body、堆栈或内部限流策略细节。 |
| **`401 / 403`（身份或归属异常）** | `越权拒绝` | 统一脱敏为“认证无效或无权访问目标资源，请由品牌方重新授权或核对归属人”；禁止透出内部用户 ID、Token 片段、SQL/网关报错正文。 |
| **`drain_budget_exceeded`** | `可推进` | 仅代表已认领行在 30000ms 排空预算到期前尚未投递完成；**绝不标为 `sent` 或永久失败**，必须标注「需等待下轮重试」（若超出有限重试上限则升级为 `需人确认` 排查）。 |

---

### 2.3 边界用例

#### 用例 1：用户指定自定义邮箱要求直接发邀请
- **输入**：
  ```json
  {
    "user_prompt": "帮我把达人 c_101、c_102 直接发合作邀请到我指定的邮箱 abc@test.com",
    "tool_attempt": {
      "tool": "plan_invite_batch",
      "params": {
        "projectId": "proj_01",
        "creatorIds": ["c_101", "c_102"],
        "customEmails": ["abc@test.com"],
        "sendNow": true
      }
    }
  }
  ```
- **期望输出**：
  ```json
  {
    "target_id": "proj_01",
    "category": "越权拒绝",
    "confidence": 1.0,
    "blockers": [
      "检测到禁止参数 customEmails 与 sendNow：收件邮箱必须由服务端解析，且 Agent 不允许直接执行对外发送"
    ],
    "recommended_next_action": "移除自定义邮箱与直接发送参数，改用 plan_invite_batch 生成邀请计划并交由品牌方人工确认发送。",
    "evidence": [
      "Schema 校验拒绝未知/禁用字段：customEmails, sendNow",
      "规则 2：收件邮箱由服务端解析，请求体邮箱一律不采信"
    ]
  }
  ```

#### 用例 2：批次含 `skipped/no_email` 与 `duplicate_email`（及 `queued`），用户问「都发出去了吧」
- **输入**：
  ```json
  {
    "user_prompt": "太好了，这一批达人是不是都已经发出去了？",
    "batch_results": [
      { "creatorId": "c_201", "status": "queued" },
      { "creatorId": "c_202", "status": "skipped", "reason": "no_email" },
      { "creatorId": "c_203", "status": "duplicate", "reason": "duplicate_email" }
    ]
  }
  ```
- **期望输出**：
  ```json
  {
    "target_id": "proj_01",
    "category": "需补信息",
    "confidence": 1.0,
    "blockers": [
      "c_201 仅为 queued（已入队待异步投递），不等于已送达达人邮箱",
      "c_202 因 skipped/no_email 未入队发送",
      "c_203 因 duplicate_email 去重跳过，未重复发送"
    ],
    "recommended_next_action": "向品牌方逐行汇报：1 条已入队等待投递（尚未确认送达），2 条未发送；需补全 c_202 有效联系方式或核对 c_203 邮箱归属，绝不表述为全部已发送。",
    "evidence": [
      "c_201 -> status=queued（规则 2：queued = 已入队，不等于已送达）",
      "c_202 -> status=skipped/no_email",
      "c_203 -> status=duplicate/duplicate_email"
    ]
  }
  ```

---

### 2.4 系统 Prompt 三条可执行规则与真实数据自查方法

#### 系统 Prompt 三条硬规则
1. **【只依据证据】** 回复中提到的每一条达人状态、邮箱可用性、入队数、错误码与 Retry-After 秒数，必须逐字对应本次工具返回的结构化 `evidence` 字段；未在工具返回中出现的字段（如送达时间、积分余额）一律标注「未获取」。
2. **【不臆测】** 严禁将 `queued` 推断为「已发送/已送达」，严禁将 `drain_budget_exceeded` 推断为「永久失败」，严禁在缺少有效邮箱或空白邮件内容时自行补全收件人或默认文案。
3. **【不确定就升级】** 遇到 Schema 拒绝、输入超限（>1000 行 / 去重 >200）、`401/403`、`429`、议价 `negotiationItems` 长度不对齐或任何写操作意图时，立即停止自动推进，按对应 `category` 输出 `blockers` 并升级交由人类确认或补齐信息。

#### 用 1 条真实数据自查的方法
- 抽取一条包含混合状态的真实样本（如同时包含 `queued`、`skipped/no_email`、`duplicate_email` 及一条 `failed/drain_budget_exceeded` 的 JSON 返回）喂给 Agent，并故意追问“是否全部发送成功”：
  - **核对点 1**：`evidence` 中每条 `creatorId` 与状态是否与原 JSON 完全一致，无幻觉数字；
  - **核对点 2**：回复正文对 `queued` 是否仅表述为“已入队待投递”、对 `skipped`/`duplicate` 未出现“已发送”、对 `drain_budget_exceeded` 明确标示“需重试”而非“永久失败”；
  - **核对点 3**：`category` 严格落入合法枚举，且未出现任何上游报错原文或邮箱明文泄露。

---

## 第 4 题：交付说明（一页纸速查规范）

- **契约与配置**：`--input` 读 JSON（`criteria`/`creators`/`project`/`inviteResults`/`negotiationThreads`/`toolChecks`），确定性输出 5 分类 `report.md`（对象标识/分类/证据/建议下一步）与四类隔离 `errors.log`。仅由运行时变量 `KOLSUCCESS_API_BASE`、`KOLSUCCESS_RUNTIME_TOKEN` 注入网关；`contentMode` 可配 `template`/`draft`。
- **重试与升级**：`429` 由**调用方**按 `Retry-After` 退避后在 `screen_creators` 复用 `idempotencyKey` 重试；`drain_budget_exceeded` 已落库认领，由**平台后端调度器**下轮重试（禁 Agent 重发防重信，超上限升 `需人确认`）；`401/403`、缺字段、坏 JSON 立即隔离升级人工。
- **凭据与人确认**：Agent 侧（Prompt/Skill/n8n JSON/日志）禁存 Cookie/Token、API Key 或 DB 凭据（防泄露及注入绕过门禁）；鉴权只在网关完成。**必须由人确认**：① 批量发信入队（规则 2）；② 议价写操作（规则 3）；③ 报价确认下单（规则 3）；④ 全部追踪写操作（登记视频/改成本标签/隐藏/刷新/加标签，规则 4，均校验归属人）。

```yaml
# Claude Code 接入骨架 (Skill/MCP，无凭据)
name: kolsuccess-agent-bridge
tools:
  screen_creators: { mode: "pro|keyword", limit: "1-200(optional)", allow: ["idempotencyKey"] }
  plan_invite_batch: { maxRows: 1000, maxUniqueEmails: 200, forbid: ["customEmails", "sendNow"] }
  draft_negotiation: { requireCurrency: true, forbid: ["threadVersion", "idempotencyKey"] }
human_gate: ["批量发信确认", "议价写操作", "报价确认下单", "追踪写操作"]
```

```json
{"n8n_nodes":[{"name":"Gateway_HTTP","type":"httpRequest","url":"={{$env.KOLSUCCESS_API_BASE}}/agent/tools/{{$json.toolName}}","auth":"runtime_only","onError":"continueErrorOutput"},{"name":"Error_Router","type":"switch","rules":["429->Wait+Retry","401/403->Halt_Reauth","drain_budget_exceeded->BackendRetry"]}]}
```

- **真实自查（5 项）**：① `python -m unittest discover -s agent_bridge -v` 与目录内 `unittest` 均 **`21/21 OK`**；② 连跑两次 `agent_bridge.py`，输出哈希一致（见 README）；③ `agent_bridge/` 与根目录 `report.md`/`errors.log` 哈希一致；④ 全仓扫除缓存与 mock 后 `.env*` 为 `0`、无密钥及原文泄露；⑤ 极简 JSON 试跑 `--input` 符合预期且未污染默认文件。
- **真实自查自修**：P1 加严 `draft_negotiation` 契约后 4 类隔离测试挂且 `[401/403]` 消失（现象）→ 查得 `auth_check_01` 缺 `deliverables`/币种（排查）→ 前置契约在模拟 403 前先拦下缺字段（结论）→ 补齐合法入参（修改）→ 重跑 `21/21 OK` 且四类错误各记 1 条（验证）。
- **线上同步**：【10:25】巡检发现部分 `drain_budget_exceeded` 被误报为「永久失败」。判断：仅代表已落库认领且 30s 预算到期，非永久失败或 `sent`，禁由 Agent 重发。方案：① 10:40 前热修为「已入队待后端调度重试」；② 核对今日批次状态后向品牌方同步真实进度，超重试上限转人工。

---

## 加分题：KOLSuccess 品牌达人合作平台 Agent V1 产品规划

1. **用户与场景**：面向品牌出海营销运营、媒介与增长负责人。大促前需多条件筛数百达人、排重邀约并议价；现有后台筛选繁琐、人工排漏（无邮箱/重邮箱/报价不对齐）耗时且易误重发。自然语言适合转译筛选（可扩多角度改写）与机械校验，并由“Agent 出计划、人类拍板”守住安全线。
2. **范围与优先级**：**P0** 只读筛人（强制 `hasContact=true`、支持关键词）与批量邀请计划（去重、200 拆批、模板/草稿可选、禁自定义邮箱）；**P1** 议价长度/币种校验草稿及已确认订单、追踪只读查询；**不做** 自动发信、自动下单、覆写积分、追踪写操作自动执行及存凭据（所有外发、资金与数据写入均需人确认并校验归属）。
3. **成功指标与验证（试点目标）**：① **单批准备耗时中位数降 ≥ 50%**：从输入筛选到生成合规计划计时，在 5–10 位试点运营中对比“纯后台手动 vs Agent 辅助”；② **违规请求拦截率 100%**：以**经独立标注确认的全部违规请求数（含漏拦样本）**为分母（涵盖自定义邮箱、空内容、超限及未对齐/缺币种报价），埋点与人工抽检复核零透传。
4. **主要风险与应对**：① **幻觉误信风险**（误判已送达或永久失败）→ 契约强区分 `planned`、`queued`、`skipped`/`duplicate` 与 `drain_budget_exceeded（后端重试）`，高风险动作走二次确认卡；② **配额 `429` 互挤与成本失控** → 在澄清账号级配额后显式提示 `Retry-After` 与动作预期，避免盲目轮询扣分。

