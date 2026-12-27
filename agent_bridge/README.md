# KOLSuccess Agent Bridge

面向品牌达人合作平台的受控 Agent 工具桥接命令行工具（纯 Python 标准库实现，无第三方 Agent 框架依赖，不硬编码任何密钥或会话凭据）。

## 环境与依赖

- **Python 版本**：Python 3.10+（实测环境：`Python 3.13.3`）
- **第三方依赖**：无（仅使用 Python 标准库 `json`、`argparse`、`urllib.request`、`unittest`、`http.server` 等）

## 目录结构

```text
agent_bridge/
├── agent_bridge.py          # 核心规则引擎、call_tool 网关（含 HTTPS 替换位）与 CLI 入口
├── fixtures/
│   └── fixtures.json        # 达人、项目、逐行邀请结果、报价线程与异常模拟数据
├── test_agent_bridge.py     # 21 个单元测试（覆盖筛选、去重/拆批、报价校验、多轮复审回归与 HTTPS 替身）
├── report.md                # 按 5 类标准分类生成的确定性报告
├── errors.log               # 四类隔离异常日志
└── README.md                # 本说明文档
```

## 运行命令

### 从仓库根目录运行

```powershell
# 运行全部单元测试（共 21 项）
python -m unittest discover -s agent_bridge -v

# 运行默认工作流（生成并同步 report.md 与 errors.log）
python agent_bridge/agent_bridge.py
```

### 进入 `agent_bridge/` 目录运行

```powershell
# 1. 运行全部单元测试（共 21 项）
python -m unittest -v

# 2. 运行 CLI 工作流，读取 fixtures/fixtures.json 并同步更新根目录 report.md / errors.log
python agent_bridge.py

# 3. 使用自定义测试输入（不影响默认报告）
python agent_bridge.py --input path/to/custom.json --report out_report.md --errors out_errors.log
```

## 配置项与真实 HTTPS 替换说明

- `--input`：输入 JSON 路径（默认 `fixtures/fixtures.json`）
- `--report` / `--errors`：报告与错误日志输出路径
- `--sync-root`：同步写入仓库根目录副本（使用默认路径时自动同步）
- `--use-https`：启用真实 HTTPS 替换位（`_call_https_endpoint`），仅从运行时环境变量读取：
  - `KOLSUCCESS_API_BASE`：服务端网关基址
  - `KOLSUCCESS_RUNTIME_TOKEN`：运行时网关注入令牌（仓库不保存 `.env` 或密钥）
- 上游返回 `>=400` 状态码（含缺 `ok` 或与 `ok` 冲突的情况）均会丢弃原始错误正文并脱敏映射；若工具/网关返回非法 JSON 响应，同样隔离记入 `errors.log`（`JSON 解析失败`）而不中断无关条目。
- 筛选参数 `limit`（1–200）在显式传入时，会在稳定排序后截取前 `limit` 名达人进入下游计划；未显式传入时不截断全量筛选结果。

## 实测输出示例

### 命令行输出

```text
完成：筛选=2，拟入队=2，跳过=0，去重=0，隔离异常=4
```

### `report.md` 摘要片段

```markdown
## 执行摘要
- 筛选通过达人数：2
- 邀请计划统计：拟入队=2，拆下批=0，跳过=0，去重=0
- 隔离异常总数：4（详见 `errors.log`）
```

### `errors.log` 实测内容

```text
[缺字段] target=creator_row_3 | 达人记录缺少必填字段: creatorId
[JSON 解析失败] target=creator_row_4 | JSON 格式无效（line=1, col=2），已跳过该条记录
[429] target=quota_check_01 | 配额预检超限（Retry-After=30s），未扣积分
[401/403] target=auth_check_01 | 认证或归属权限校验失败（HTTP 403），上游正文已脱敏隔离
```

## 已运行并核对的结论

1. **单元测试**：实测仓库根目录 `python -m unittest discover -s agent_bridge -v` 与 `agent_bridge/` 内 `python -m unittest -v` 均 **`21/21` 通过**。
2. **P0/P1 与复审边界验证**：验证筛选/计划失败阻断下游但不阻断无关条目、`processedEventIds: null` / `aiQuery: 123` / `alreadyInvitedCreatorIds: null` 及工具响应坏 JSON 均隔离不中断批次；验证三个工具白名单及顶层与嵌套对象（`negotiationItems` 明细项）的 `additionalProperties=false`、范围上限（`limit<=200` 显式截断）和元素类型校验；验证本地 HTTP 假服务器路由。
3. **规则与文案边界**：自查确认 `report.md` 中 `skipped`/`duplicate` 不包含「已发送」，`drain_budget_exceeded` 明确标注「需重试」。
4. **确定性与同步**：连续两次执行 `python agent_bridge.py`，实测 Windows CRLF 工作区下的 `report.md`（SHA-256 `045D7CAA4A42DBBACB9CBE765EF43BDA040E7A82955EAE3C61C954E224CAE741`）与 `errors.log`（SHA-256 `302EA4E6F8C5E2556224F3F40687A11EB48F488C916617F9DDE5CC7BB5BB2A07`）两轮完全一致，且与根目录副本哈希相同（若 Git 启用 `core.autocrlf` 检出为 LF，请以实际运行或仓库内成对比较为准）。
