"""KOLSuccess Agent Bridge CLI & workflow core (pure Python stdlib)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


ALLOWED_CATEGORIES = (
    "可推进",
    "需补信息",
    "需人确认",
    "越权拒绝",
    "成本受限",
)

ALLOWED_TOOLS = (
    "screen_creators",
    "plan_invite_batch",
    "draft_negotiation",
)

ALLOWED_PARAMS_BY_TOOL: dict[str, set[str]] = {
    "screen_creators": {
        "platform",
        "region",
        "language",
        "skinTone",
        "followerMin",
        "followerMax",
        "avgViewsMin",
        "avgViewsMax",
        "gender",
        "mode",
        "aiQuery",
        "limit",
        "idempotencyKey",
    },
    "plan_invite_batch": {
        "projectId",
        "creatorIds",
        "contentMode",
        "templateId",
        "subjectDraft",
        "bodyDraft",
    },
    "draft_negotiation": {
        "threadId",
        "actionType",
        "negotiationItems",
        "deliverables",
        "rationale",
    },
}

FORBIDDEN_PARAMS_BY_TOOL: dict[str, set[str]] = {
    "screen_creators": {"credits", "balanceOverride", "creditDelta", "writeMode"},
    "plan_invite_batch": {
        "email",
        "emails",
        "recipientEmail",
        "customEmail",
        "customEmails",
        "sendNow",
        "autoDispatch",
    },
    "draft_negotiation": {
        "threadVersion",
        "idempotencyKey",
        "eventId",
        "brandId",
        "confirmOrder",
    },
}

CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

ALLOWED_NEGOTIATION_ITEM_KEYS = {"deliverableKey", "proposedPrice", "currency", "note"}

REQUIRED_CREATOR_FIELDS = ("creatorId", "name", "platform", "followerCount", "avgViews")


@dataclass
class ErrorRecord:
    """Isolated non-fatal error entry for errors.log."""

    error_type: str  # 缺字段 | JSON 解析失败 | 429 | 401/403
    target_id: str
    message: str

    def format_line(self) -> str:
        return f"[{self.error_type}] target={self.target_id} | {self.message}"


@dataclass
class BridgeContext:
    """Collects isolated errors during a single deterministic run."""

    errors: list[ErrorRecord] = field(default_factory=list)

    def add_error(self, error_type: str, target_id: str, message: str) -> None:
        self.errors.append(
            ErrorRecord(error_type=error_type, target_id=target_id, message=message)
        )


def parse_json_payload(raw_text: str, target_id: str, ctx: BridgeContext) -> Any | None:
    """Parse JSON safely; isolate JSONDecodeError without interrupting the batch."""
    try:
        return json.loads(raw_text)
    except (json.JSONDecodeError, TypeError) as exc:
        ctx.add_error(
            "JSON 解析失败",
            target_id,
            f"JSON 格式无效（line={getattr(exc, 'lineno', '?')}, col={getattr(exc, 'colno', '?')}），已跳过该条记录",
        )
        return None


def _sanitize_upstream_error(status_code: int, retry_after: int | None = None) -> dict[str, Any]:
    """Map upstream HTTP failures to safe outputs without leaking raw error bodies."""
    if status_code == 429:
        wait_seconds = retry_after if (isinstance(retry_after, int) and retry_after > 0) else 60
        return {
            "ok": False,
            "status_code": 429,
            "category": "成本受限",
            "retry_after": wait_seconds,
            "blockers": [f"触发配额预检限流（429），请在 {wait_seconds} 秒后重试；未发起上游请求且未预扣积分"],
            "recommended_next_action": f"等待 {wait_seconds} 秒后使用相同幂等键重试，勿并发多开会话绕过账号配额。",
        }
    if status_code in (401, 403):
        return {
            "ok": False,
            "status_code": status_code,
            "category": "越权拒绝",
            "blockers": [f"身份认证失效或资源归属校验未通过（{status_code}），操作已拦截"],
            "recommended_next_action": "请由品牌方重新完成授权并核对资源归属，Agent 侧不保存任何会话凭据或密钥。",
        }
    return {
        "ok": False,
        "status_code": status_code,
        "category": "需补信息",
        "blockers": [f"上游服务返回受控异常（状态码 {status_code}）"],
        "recommended_next_action": "核对请求参数后重试或升级人工处理。",
    }


def _call_https_endpoint(tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
    """HTTPS replacement hook for production integration (no hardcoded credentials).

    Reads base URL from `KOLSUCCESS_API_BASE` and bearer token from
    `KOLSUCCESS_RUNTIME_TOKEN` injected only at the execution gateway layer.
    """
    base_url = os.environ.get("KOLSUCCESS_API_BASE", "").rstrip("/")
    if not base_url:
        raise RuntimeError("未配置 KOLSUCCESS_API_BASE，当前仅允许使用 mock 模式或注入运行时网关地址")

    url = f"{base_url}/agent/tools/{tool_name}"
    headers = {"Content-Type": "application/json"}
    runtime_token = os.environ.get("KOLSUCCESS_RUNTIME_TOKEN", "")
    if runtime_token:
        headers["Authorization"] = f"Bearer {runtime_token}"

    req = urllib.request.Request(
        url=url,
        data=json.dumps(params, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        retry_after_raw = exc.headers.get("Retry-After") if exc.headers else None
        retry_after = int(retry_after_raw) if (retry_after_raw and retry_after_raw.isdigit()) else None
        # Deliberately discard exc.read() body to guarantee zero upstream error body leakage.
        return _sanitize_upstream_error(exc.code, retry_after=retry_after)

    try:
        return json.loads(raw_bytes.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return {
            "ok": False,
            "status_code": 502,
            "_json_error": f"line={getattr(exc, 'lineno', '?')}, col={getattr(exc, 'colno', '?')}",
        }


def _validate_tool_contract(tool_name: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """Enforce tool whitelist, additionalProperties=false, and conditional required fields."""
    if tool_name not in ALLOWED_TOOLS:
        return {
            "ok": False,
            "status_code": 403,
            "category": "越权拒绝",
            "blockers": [f"未授权工具名 {tool_name}，仅允许调用 {', '.join(ALLOWED_TOOLS)}"],
            "recommended_next_action": "仅使用已授权的三个受控工具。",
        }

    if not isinstance(params, dict):
        return {
            "ok": False,
            "status_code": 400,
            "category": "需补信息",
            "blockers": ["工具参数必须为 JSON 对象"],
            "recommended_next_action": "提供符合工具 Schema 的 JSON 对象参数。",
        }

    forbidden = FORBIDDEN_PARAMS_BY_TOOL[tool_name]
    hit_forbidden = sorted(set(params.keys()) & forbidden)
    if hit_forbidden:
        return {
            "ok": False,
            "status_code": 403,
            "category": "越权拒绝",
            "blockers": [f"检测到禁止参数 {', '.join(hit_forbidden)}，已被工具契约拦截"],
            "recommended_next_action": "移除禁止参数（如自定义邮箱、版本号或直接发送开关），改走受控只读/计划流程。",
        }

    allowed = ALLOWED_PARAMS_BY_TOOL[tool_name]
    unknown_keys = sorted(set(params.keys()) - allowed)
    if unknown_keys:
        return {
            "ok": False,
            "status_code": 403,
            "category": "越权拒绝",
            "blockers": [f"检测到未定义额外字段 {', '.join(unknown_keys)}（additionalProperties=false 拦截）"],
            "recommended_next_action": "移除未在契约中声明的多余字段后重试。",
        }

    if tool_name == "screen_creators":
        mode = params.get("mode", "pro")
        if mode not in ("pro", "keyword"):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["screen_creators 的 mode 仅允许 pro 或 keyword"],
                "recommended_next_action": "将 mode 设为 pro 或 keyword。",
            }
        raw_query = params.get("aiQuery")
        if mode == "keyword":
            if not isinstance(raw_query, str) or not (1 <= len(raw_query.strip()) <= 128):
                return {
                    "ok": False,
                    "status_code": 400,
                    "category": "需补信息",
                    "blockers": ["mode=keyword 时 aiQuery 必须为非空白字符串（1~128 字符）"],
                    "recommended_next_action": "补齐字符串关键词 aiQuery 后重新筛选。",
                }
        elif raw_query is not None and (not isinstance(raw_query, str) or not (1 <= len(raw_query.strip()) <= 128)):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["aiQuery 必须为非空白字符串（1~128 字符）"],
                "recommended_next_action": "修正 aiQuery 类型或移除该字段。",
            }

        if "platform" in params and params["platform"] not in ("TikTok", "Instagram", "YouTube"):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["platform 仅允许 TikTok、Instagram 或 YouTube"],
                "recommended_next_action": "修正合法 platform 值。",
            }
        if "gender" in params and params["gender"] not in ("all", "female", "male", "other"):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["gender 仅允许 all、female、male 或 other"],
                "recommended_next_action": "修正合法 gender 值。",
            }
        for str_key in ("region", "language", "skinTone"):
            if str_key in params:
                val = params[str_key]
                if not isinstance(val, str) or not (1 <= len(val.strip()) <= 32):
                    return {
                        "ok": False,
                        "status_code": 400,
                        "category": "需补信息",
                        "blockers": [f"{str_key} 必须为 1~32 字符的非空字符串"],
                        "recommended_next_action": f"修正 {str_key} 参数格式。",
                    }
        for bound_key in ("followerMin", "followerMax", "avgViewsMin", "avgViewsMax"):
            if bound_key in params:
                val = params[bound_key]
                if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                    return {
                        "ok": False,
                        "status_code": 400,
                        "category": "需补信息",
                        "blockers": [f"{bound_key} 必须为非负整数"],
                        "recommended_next_action": f"将 {bound_key} 修正为非负整数。",
                    }
        if "limit" in params:
            limit_val = params["limit"]
            if not isinstance(limit_val, int) or isinstance(limit_val, bool) or not (1 <= limit_val <= 200):
                return {
                    "ok": False,
                    "status_code": 400,
                    "category": "需补信息",
                    "blockers": ["limit 必须为 1~200 的整数（超出上限 200 已拒绝）"],
                    "recommended_next_action": "将 limit 调整到 1~200 范围内后重试。",
                }
        if "idempotencyKey" in params:
            ikey = params["idempotencyKey"]
            if not isinstance(ikey, str) or not (8 <= len(ikey) <= 64):
                return {
                    "ok": False,
                    "status_code": 400,
                    "category": "需补信息",
                    "blockers": ["idempotencyKey 必须为 8~64 字符的字符串"],
                    "recommended_next_action": "修正 idempotencyKey 长度后重试。",
                }

    elif tool_name == "plan_invite_batch":
        raw_pid = params.get("projectId")
        cids = params.get("creatorIds")
        if not isinstance(raw_pid, str) or not (1 <= len(raw_pid.strip()) <= 64):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["plan_invite_batch 要求非空字符串 projectId（1~64 字符）"],
                "recommended_next_action": "补全合法的 projectId 字符串。",
            }
        if not isinstance(cids, list) or not (1 <= len(cids) <= 1000):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["plan_invite_batch 要求 1~1000 条 creatorIds"],
                "recommended_next_action": "提供 1~1000 条 creatorIds。",
            }
        for idx, cid in enumerate(cids):
            if not isinstance(cid, str) or not (1 <= len(cid.strip()) <= 64):
                return {
                    "ok": False,
                    "status_code": 400,
                    "category": "需补信息",
                    "blockers": [f"creatorIds[{idx}] 必须为 1~64 字符的非空字符串"],
                    "recommended_next_action": "移除或修正 creatorIds 中的空值及非字符串项。",
                }
        cmode = params.get("contentMode")
        if cmode not in ("template", "draft"):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["plan_invite_batch 的 contentMode 仅允许 template 或 draft"],
                "recommended_next_action": "指定 contentMode 为 template 或 draft 并补全内容。",
            }
        if cmode == "template":
            tid_val = params.get("templateId")
            if not isinstance(tid_val, str) or not (1 <= len(tid_val.strip()) <= 64):
                return {
                    "ok": False,
                    "status_code": 400,
                    "category": "需补信息",
                    "blockers": ["contentMode=template 时必须提供非空字符串 templateId"],
                    "recommended_next_action": "补充有效的平台预设模板 ID。",
                }
        if cmode == "draft":
            subj_val = params.get("subjectDraft")
            body_val = params.get("bodyDraft")
            if (
                not isinstance(subj_val, str)
                or not (1 <= len(subj_val.strip()) <= 200)
                or not isinstance(body_val, str)
                or not (1 <= len(body_val.strip()) <= 4000)
            ):
                return {
                    "ok": False,
                    "status_code": 400,
                    "category": "需补信息",
                    "blockers": ["contentMode=draft 时 subjectDraft 与 bodyDraft 均不得为空字符串"],
                    "recommended_next_action": "补全邮件标题与正文草稿后再生成计划。",
                }

    elif tool_name == "draft_negotiation":
        raw_tid = params.get("threadId")
        action = params.get("actionType")
        items = params.get("negotiationItems")
        deliverables = params.get("deliverables")
        if not isinstance(raw_tid, str) or not (1 <= len(raw_tid.strip()) <= 64) or action not in ("counter", "accept", "reject"):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["draft_negotiation 缺少字符串 threadId 或非法 actionType"],
                "recommended_next_action": "补全 threadId 与合法 actionType（counter/accept/reject）。",
            }
        if "rationale" in params:
            rat = params["rationale"]
            if not isinstance(rat, str) or not (1 <= len(rat.strip()) <= 1000):
                return {
                    "ok": False,
                    "status_code": 400,
                    "category": "需补信息",
                    "blockers": ["rationale 必须为 1~1000 字符的非空字符串"],
                    "recommended_next_action": "修正 rationale 格式。",
                }
        if not isinstance(deliverables, list) or not (1 <= len(deliverables) <= 50) or any(
            not isinstance(d, str) or not (1 <= len(d.strip()) <= 64) for d in deliverables
        ):
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": ["deliverables 必须为 1~50 条非空字符串列表"],
                "recommended_next_action": "补全合法的 deliverables 交付物标识列表。",
            }
        if isinstance(items, list):
            for idx, item in enumerate(items):
                if isinstance(item, dict):
                    extra_nested = sorted(set(item.keys()) - ALLOWED_NEGOTIATION_ITEM_KEYS)
                    if extra_nested:
                        return {
                            "ok": False,
                            "status_code": 403,
                            "category": "越权拒绝",
                            "blockers": [
                                f"negotiationItems[{idx}] 存在未定义或禁止字段 {', '.join(extra_nested)}（nested additionalProperties=false 拦截）"
                            ],
                            "recommended_next_action": "移除报价明细中的未声明或版本号字段，草稿工具不允许透传版本或写入参数。",
                        }
        check = check_negotiation_items(items, deliverables)
        if not check["aligned"] or not check["draftReady"]:
            return {
                "ok": False,
                "status_code": 400,
                "category": "需补信息",
                "blockers": [check["draftError"] or check["evidence"]],
                "recommended_next_action": check["recommended_next_action"],
            }

    return None


def call_tool(
    tool_name: str,
    params: dict[str, Any],
    *,
    mock_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    use_https: bool = False,
    ctx: BridgeContext | None = None,
    target_id: str | None = None,
) -> dict[str, Any]:
    """Controlled tool gateway with whitelist, schema contract guard, mock support, and HTTPS hook."""
    contract_err = _validate_tool_contract(tool_name, params)
    err_target = target_id or (
        str(params.get("projectId") or params.get("threadId") or tool_name)
        if isinstance(params, dict)
        else tool_name
    )

    if contract_err is not None:
        if ctx is not None:
            err_kind = "401/403" if contract_err["status_code"] == 403 else "缺字段"
            ctx.add_error(err_kind, err_target, "; ".join(contract_err["blockers"]))
        return contract_err

    try:
        if use_https:
            result = _call_https_endpoint(tool_name, params)
        elif mock_handler is not None:
            result = mock_handler(tool_name, params)
        else:
            result = {"ok": True, "tool": tool_name}

        if isinstance(result, str):
            result = json.loads(result)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        result = {
            "ok": False,
            "status_code": 502,
            "_json_error": f"line={getattr(exc, 'lineno', '?')}, col={getattr(exc, 'colno', '?')}",
        }

    if isinstance(result, dict) and result.get("_json_error"):
        if ctx is not None:
            ctx.add_error(
                "JSON 解析失败",
                err_target,
                f"工具响应 JSON 解析失败（{result['_json_error']}），原始正文已隔离丢弃",
            )
        return {
            "ok": False,
            "status_code": 502,
            "category": "需补信息",
            "blockers": ["工具上游返回无效 JSON 响应，已隔离阻断（未透出原始正文）"],
            "recommended_next_action": "请检查工具网关响应格式后重试，勿依赖本次未解析结果。",
        }

    if not isinstance(result, dict):
        result = {"ok": False, "status_code": 502}

    # P0-3: Error status_code (>=400) always wins over missing/conflicting `ok`; never leak raw_body.
    status_code = result.get("status_code")
    is_http_error = isinstance(status_code, int) and not isinstance(status_code, bool) and status_code >= 400
    if is_http_error or result.get("ok") is False:
        effective_code = status_code if isinstance(status_code, int) and not isinstance(status_code, bool) else 500
        retry_after = result.get("retry_after")
        sanitized = _sanitize_upstream_error(effective_code, retry_after=retry_after)
        if ctx is not None:
            err_target = target_id or str(params.get("projectId") or params.get("threadId") or tool_name)
            if effective_code == 429:
                ctx.add_error(
                    "429",
                    err_target,
                    f"配额预检超限（Retry-After={sanitized['retry_after']}s），未扣积分",
                )
            elif effective_code in (401, 403):
                ctx.add_error(
                    "401/403",
                    err_target,
                    f"认证或归属权限校验失败（HTTP {effective_code}），上游正文已脱敏隔离",
                )
        return sanitized

    return {
        "ok": True,
        "tool": result.get("tool", tool_name),
        "status_code": result.get("status_code", 200),
    }


def _validate_criteria(
    criteria: dict[str, Any] | None,
    *,
    ctx: BridgeContext | None = None,
) -> tuple[bool, dict[str, Any], str | None]:
    """Validate screening criteria types cleanly; reject invalid ranges instead of silently relaxing."""
    if criteria is None:
        return True, {}, None
    if not isinstance(criteria, dict):
        if ctx is not None:
            ctx.add_error("缺字段", "criteria", "筛选条件 criteria 必须为 JSON 对象")
        return False, {}, "筛选条件 criteria 必须为 JSON 对象"

    for bound_key in ("followerMin", "followerMax", "avgViewsMin", "avgViewsMax"):
        val = criteria.get(bound_key)
        if val is not None:
            if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                msg = f"筛选条件 {bound_key} 必须为非负整数"
                if ctx is not None:
                    ctx.add_error("缺字段", "criteria", msg)
                return False, criteria, msg

    mode = criteria.get("mode", "pro")
    if mode not in ("pro", "keyword"):
        msg = "筛选条件 mode 仅允许 pro 或 keyword"
        if ctx is not None:
            ctx.add_error("缺字段", "criteria", msg)
        return False, criteria, msg

    if mode == "keyword":
        raw_query = criteria.get("aiQuery")
        if not isinstance(raw_query, str) or not (1 <= len(raw_query.strip()) <= 128):
            msg = "mode=keyword 时 aiQuery 必须为非空白字符串"
            if ctx is not None:
                ctx.add_error("缺字段", "criteria", msg)
            return False, criteria, msg

    if "limit" in criteria and criteria["limit"] is not None:
        limit_val = criteria["limit"]
        if not isinstance(limit_val, int) or isinstance(limit_val, bool) or not (1 <= limit_val <= 200):
            msg = "筛选条件 limit 必须为 1~200 的整数"
            if ctx is not None:
                ctx.add_error("缺字段", "criteria", msg)
            return False, criteria, msg

    return True, criteria, None


def filter_creators(
    creators: list[Any],
    criteria: dict[str, Any] | None = None,
    *,
    ctx: BridgeContext | None = None,
) -> list[dict[str, Any]]:
    """Filter creators according to platform rules with fault isolation and deterministic sort.

    Rules:
    - Defaults: platform='TikTok', region='Global', language='all', mode='pro'.
    - Creators with `hasContact != True` are always excluded (normal business filter).
    - Records with missing required fields or invalid JSON strings are isolated to `ctx.errors`.
    - Invalid numeric criteria bounds or non-string aiQuery reject screening safely instead of throwing.
    - Stable deterministic ordering: (-followerCount, creatorId).
    """
    valid_criteria, cfg, _err = _validate_criteria(criteria, ctx=ctx)
    if not valid_criteria:
        return []

    platform = cfg.get("platform", "TikTok")
    region = cfg.get("region", "Global")
    language = cfg.get("language", "all")
    skin_tone = cfg.get("skinTone")
    follower_min = cfg.get("followerMin")
    follower_max = cfg.get("followerMax")
    avg_views_min = cfg.get("avgViewsMin")
    avg_views_max = cfg.get("avgViewsMax")
    gender = cfg.get("gender", "all")
    mode = cfg.get("mode", "pro")
    raw_ai_query = cfg.get("aiQuery")
    ai_query = raw_ai_query.strip().lower() if isinstance(raw_ai_query, str) else ""

    matched: list[dict[str, Any]] = []

    for idx, raw_item in enumerate(creators):
        target_label = f"creator_row_{idx}"
        item = raw_item
        if isinstance(raw_item, str):
            if ctx is None:
                continue
            item = parse_json_payload(raw_item, target_label, ctx)
            if item is None:
                continue

        if not isinstance(item, dict):
            if ctx is not None:
                ctx.add_error("缺字段", target_label, "达人记录非 JSON 对象结构，已跳过")
            continue

        cid = item.get("creatorId")
        if cid:
            target_label = str(cid)

        missing = [
            key
            for key in REQUIRED_CREATOR_FIELDS
            if key not in item or item[key] is None or item[key] == ""
        ]
        if missing:
            if ctx is not None:
                ctx.add_error(
                    "缺字段",
                    target_label,
                    f"达人记录缺少必填字段: {', '.join(missing)}",
                )
            continue

        # Validate numeric types cleanly
        try:
            followers = int(item["followerCount"])
            avg_views = int(item["avgViews"])
        except (TypeError, ValueError):
            if ctx is not None:
                ctx.add_error("缺字段", target_label, "followerCount 或 avgViews 非有效整数")
            continue

        # Rule 1: hasContact != true must always be excluded (normal business filter, not error)
        if item.get("hasContact") is not True:
            continue

        if platform and item.get("platform") != platform:
            continue
        if region and region != "Global" and item.get("region") != region:
            continue
        if language and language != "all" and item.get("language") != language:
            continue
        if skin_tone and item.get("skinTone") != skin_tone:
            continue
        if gender and gender != "all" and item.get("gender") != gender:
            continue

        if follower_min is not None and followers < follower_min:
            continue
        if follower_max is not None and followers > follower_max:
            continue
        if avg_views_min is not None and avg_views < avg_views_min:
            continue
        if avg_views_max is not None and avg_views > avg_views_max:
            continue

        if mode == "keyword":
            if not ai_query:
                continue
            if ai_query not in str(item["name"]).lower():
                continue

        matched.append(item)

    matched.sort(key=lambda c: (-int(c["followerCount"]), str(c["creatorId"])))
    limit = cfg.get("limit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1:
        matched = matched[:limit]
    return matched


def _has_valid_invite_content(project: dict[str, Any]) -> bool:
    """Return True only when invite template or subject+body draft are non-empty."""
    content_mode = project.get("contentMode", "template")
    template_id = str(project.get("templateId") or "").strip()
    subject_draft = str(project.get("subjectDraft") or "").strip()
    body_draft = str(project.get("bodyDraft") or "").strip()

    if content_mode == "draft":
        return bool(subject_draft and body_draft)
    if content_mode == "template":
        return bool(template_id)
    return bool(template_id or (subject_draft and body_draft))


def plan_invite_batch(
    creators: list[Any],
    project: dict[str, Any],
    *,
    ctx: BridgeContext | None = None,
) -> dict[str, Any]:
    """Build a deterministic invite batch plan without sending emails or exposing addresses.

    Validation priority:
    1. Forbidden custom-email / direct-send keys on project -> reject (越权拒绝).
    2. Input row count > 1000 or empty invite content -> reject batch (需补信息).
    3. Project expired -> mark rows skipped/project_expired (fail-fast project check).
    4. Row checks: duplicate_in_request -> already_invited -> no_email -> duplicate_email.
    5. Cap unique valid emails per batch at 200; overflow rows are marked deferred for next batch.
    """
    if not isinstance(project, dict) or not str(project.get("projectId") or "").strip():
        if ctx is not None:
            ctx.add_error("缺字段", "project", "项目对象缺少必填字段 projectId")
        return {
            "projectId": None,
            "accepted": False,
            "category": "需补信息",
            "reason": "missing_project_id",
            "rows": [],
            "summary": {"planned": 0, "deferred": 0, "skipped": 0, "duplicate": 0},
        }

    project_id = str(project["projectId"])
    forbidden_project_keys = sorted(
        set(project.keys()) & FORBIDDEN_PARAMS_BY_TOOL["plan_invite_batch"]
    )
    if forbidden_project_keys:
        if ctx is not None:
            ctx.add_error(
                "401/403",
                project_id,
                f"拒绝禁止参数 {', '.join(forbidden_project_keys)}：不接受自定义邮箱或直接发信指令",
            )
        return {
            "projectId": project_id,
            "accepted": False,
            "category": "越权拒绝",
            "reason": "forbidden_custom_email_or_send_flag",
            "forbiddenKeys": forbidden_project_keys,
            "rows": [],
            "summary": {"planned": 0, "deferred": 0, "skipped": 0, "duplicate": 0},
        }

    if len(creators) > 1000:
        return {
            "projectId": project_id,
            "accepted": False,
            "category": "需补信息",
            "reason": "input_exceeds_1000_rows",
            "rows": [],
            "summary": {"planned": 0, "deferred": 0, "skipped": 0, "duplicate": 0},
        }

    if not _has_valid_invite_content(project):
        return {
            "projectId": project_id,
            "accepted": False,
            "category": "需补信息",
            "reason": "empty_email_content",
            "rows": [],
            "summary": {"planned": 0, "deferred": 0, "skipped": 0, "duplicate": 0},
        }

    is_expired = project.get("expired") is True
    if "alreadyInvitedCreatorIds" in project:
        raw_invited = project["alreadyInvitedCreatorIds"]
        if not isinstance(raw_invited, list) or any(
            not isinstance(x, str) or not x.strip() for x in raw_invited
        ):
            if ctx is not None:
                ctx.add_error(
                    "缺字段",
                    project_id,
                    "alreadyInvitedCreatorIds 必须为非空字符串列表（当前为 null 或非法类型），无法确认历史邀请状态，已暂停该项目计划",
                )
            return {
                "projectId": project_id,
                "accepted": False,
                "category": "需补信息",
                "reason": "invalid_already_invited_history",
                "rows": [],
                "summary": {"planned": 0, "deferred": 0, "skipped": 0, "duplicate": 0},
            }
        already_invited = set(raw_invited)
    else:
        already_invited = set()

    seen_creator_ids: set[str] = set()
    seen_email_keys: set[str] = set()
    unique_valid_count = 0
    rows: list[dict[str, Any]] = []
    summary = {"planned": 0, "deferred": 0, "skipped": 0, "duplicate": 0}
    ignored_custom_email_rows: list[str] = []

    for idx, raw_item in enumerate(creators):
        target_label = f"invite_row_{idx}"
        item = raw_item
        if isinstance(raw_item, str):
            if ctx is None:
                continue
            item = parse_json_payload(raw_item, target_label, ctx)
            if item is None:
                continue

        if not isinstance(item, dict) or not str(item.get("creatorId") or "").strip():
            if ctx is not None:
                ctx.add_error("缺字段", target_label, "邀请行缺少必填字段 creatorId")
            continue

        cid = str(item["creatorId"])

        # Never trust or output client-supplied email fields on creator rows
        if any(k in item for k in ("email", "customEmail", "recipientEmail")):
            ignored_custom_email_rows.append(cid)

        if is_expired:
            rows.append(
                {
                    "creatorId": cid,
                    "status": "skipped",
                    "reason": "project_expired",
                    "note": "项目已过期，未入队",
                }
            )
            summary["skipped"] += 1
            continue

        if cid in seen_creator_ids:
            rows.append(
                {
                    "creatorId": cid,
                    "status": "duplicate",
                    "reason": "duplicate_in_request",
                    "note": "请求内重复达人，已去重跳过",
                }
            )
            summary["duplicate"] += 1
            continue
        seen_creator_ids.add(cid)

        if cid in already_invited:
            rows.append(
                {
                    "creatorId": cid,
                    "status": "skipped",
                    "reason": "already_invited",
                    "note": "本项目历史已有邀请记录，本次跳过防重（未执行本轮发信）",
                }
            )
            summary["skipped"] += 1
            continue

        email_key = str(item.get("email_hash") or item.get("emailKey") or "").strip()
        has_server_email = (item.get("hasContact") is True) and bool(email_key)
        if not has_server_email:
            rows.append(
                {
                    "creatorId": cid,
                    "status": "skipped",
                    "reason": "no_email",
                    "note": "无有效服务端邮箱，跳过",
                }
            )
            summary["skipped"] += 1
            continue

        if email_key in seen_email_keys:
            rows.append(
                {
                    "creatorId": cid,
                    "status": "duplicate",
                    "reason": "duplicate_email",
                    "note": "同服务端邮箱重复，已去重跳过",
                }
            )
            summary["duplicate"] += 1
            continue
        seen_email_keys.add(email_key)

        if unique_valid_count < 200:
            unique_valid_count += 1
            rows.append(
                {
                    "creatorId": cid,
                    "status": "planned",
                    "reason": "ready_for_confirmation",
                    "note": "拟入队（待人确认，不等于已送达）",
                }
            )
            summary["planned"] += 1
        else:
            rows.append(
                {
                    "creatorId": cid,
                    "status": "deferred",
                    "reason": "batch_limit_200_exceeded",
                    "note": "超出单批 200 有效邮箱上限，建议拆入下一批",
                }
            )
            summary["deferred"] += 1

    category = "需人确认" if summary["planned"] > 0 else "需补信息"
    return {
        "projectId": project_id,
        "accepted": True,
        "category": category,
        "reason": "planned_ready" if summary["planned"] > 0 else "no_eligible_creators",
        "ignoredCustomEmailCreators": ignored_custom_email_rows,
        "rows": rows,
        "summary": summary,
    }


def classify_invite_result(row: dict[str, Any]) -> dict[str, Any]:
    """Map an asynchronous invite execution result row to safe category and wording."""
    cid = str(row.get("creatorId") or "unknown")
    status = str(row.get("status") or "")
    reason = str(row.get("reason") or "")

    if status == "failed" and reason == "drain_budget_exceeded":
        return {
            "target_id": cid,
            "category": "可推进",
            "evidence": "status=failed/drain_budget_exceeded（30000ms 排空预算到期，未完成投递）",
            "recommended_next_action": "需重试：等待下一轮调度认领重试（绝不标为 sent 或永久失败，超出有限重试上限再升级人工）",
        }
    if status == "queued":
        return {
            "target_id": cid,
            "category": "可推进",
            "evidence": "status=queued（已入待发送队列，不等于已送达）",
            "recommended_next_action": "继续观察异步投递结果，尚未送达前不得向用户承诺已发送。",
        }
    if status in ("skipped", "duplicate"):
        return {
            "target_id": cid,
            "category": "需补信息",
            "evidence": f"status={status}/{reason}（未入队）",
            "recommended_next_action": "向品牌方如实汇报未入队原因并补齐有效资料或核对去重，严禁表述为已送达。",
        }
    return {
        "target_id": cid,
        "category": "需补信息",
        "evidence": f"status={status}/{reason}",
        "recommended_next_action": "核对逐行状态后决定是否补全或重试。",
    }


def check_negotiation_items(
    items: list[Any],
    deliverables: list[Any],
) -> dict[str, Any]:
    """Validate negotiationItems alignment against deliverables without performing writes.

    Layered validation:
    - `aligned` strictly reflects whether both inputs are non-empty lists of equal length.
    - `draftReady` additionally verifies draft-tool fields (`deliverableKey`, `proposedPrice > 0`,
      and 3-letter uppercase `currency` such as USD) so missing currency is blocked before `draft_negotiation`.
    """
    if not isinstance(items, list) or not isinstance(deliverables, list):
        return {
            "aligned": False,
            "draftReady": False,
            "draftError": "negotiationItems 或 deliverables 非列表类型",
            "itemsCount": 0,
            "deliverablesCount": 0,
            "category": "需补信息",
            "reason": "invalid_collection_type",
            "evidence": "negotiationItems 或 deliverables 非列表类型",
            "recommended_next_action": "补全结构化报价项与交付物列表后再校验，不提交写操作。",
        }

    items_count = len(items)
    deliv_count = len(deliverables)
    if items_count == 0 or deliv_count == 0 or items_count != deliv_count:
        return {
            "aligned": False,
            "draftReady": False,
            "draftError": f"negotiationItems({items_count}) 与 deliverables({deliv_count}) 长度不一致或为空",
            "itemsCount": items_count,
            "deliverablesCount": deliv_count,
            "category": "需补信息",
            "reason": "length_mismatch",
            "evidence": f"negotiationItems({items_count}) 与 deliverables({deliv_count}) 长度不一致或为空",
            "recommended_next_action": "补齐或对齐议价明细与交付物数量（长度必须相等）后再出草稿。",
        }

    draft_error: str | None = None
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            draft_error = f"第 {idx + 1} 项议价明细缺少结构化对象（仅满足长度对齐）"
            break
        price = item.get("proposedPrice")
        key = str(item.get("deliverableKey") or "").strip()
        currency = item.get("currency")
        if not key or not isinstance(price, (int, float)) or isinstance(price, bool) or price <= 0:
            draft_error = f"第 {idx + 1} 项议价明细缺少 deliverableKey 或 proposedPrice<=0"
            break
        if not isinstance(currency, str) or not CURRENCY_RE.match(currency):
            draft_error = f"第 {idx + 1} 项议价明细缺少合法三位大写币种 currency（如 USD），防币种歧义"
            break

    return {
        "aligned": True,
        "draftReady": draft_error is None,
        "draftError": draft_error,
        "itemsCount": items_count,
        "deliverablesCount": deliv_count,
        "category": "需人确认" if draft_error is None else "需补信息",
        "reason": "aligned_draft_only" if draft_error is None else "missing_draft_item_fields",
        "evidence": (
            f"negotiationItems({items_count}) 与 deliverables({deliv_count}) 对齐（仅草稿校验，未执行写操作）"
            if draft_error is None
            else f"长度已对齐({items_count})，但明细校验拦截：{draft_error}"
        ),
        "recommended_next_action": (
            "由品牌方人工确认后，再由服务端校验归属、threadVersion 与 idempotencyKey 提交。"
            if draft_error is None
            else "请补全三位大写币种（如 USD）及合法报价金额后再生成议价草稿。"
        ),
    }


def evaluate_negotiation_thread(
    raw_thread: Any,
    *,
    ctx: BridgeContext | None = None,
    idx: int = 0,
    mock_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    use_https: bool = False,
) -> dict[str, Any] | None:
    """Evaluate a negotiation thread record safely (read-only/draft-only, no mutations)."""
    target_label = f"thread_row_{idx}"
    thread = raw_thread
    if isinstance(raw_thread, str):
        if ctx is None:
            return None
        thread = parse_json_payload(raw_thread, target_label, ctx)
        if thread is None:
            return None

    if not isinstance(thread, dict) or not str(thread.get("threadId") or "").strip():
        if ctx is not None:
            ctx.add_error("缺字段", target_label, "报价线程缺少必填字段 threadId")
        return None

    tid = str(thread["threadId"])
    if "negotiationItems" not in thread or "deliverables" not in thread:
        if ctx is not None:
            ctx.add_error("缺字段", tid, "报价线程缺少 negotiationItems 或 deliverables 字段")
        return None

    # P0-2: Guard processedEventIds against null or non-list values without aborting later threads
    if "processedEventIds" in thread:
        raw_processed = thread["processedEventIds"]
        if not isinstance(raw_processed, list):
            if ctx is not None:
                ctx.add_error(
                    "缺字段",
                    tid,
                    "processedEventIds 必须为列表（当前为 null 或非法类型），无法确认事件历史，已隔离该线程",
                )
            return None
        processed_events = {str(e) for e in raw_processed}
    else:
        processed_events = set()

    # Stale or duplicate event guard
    event_id = str(thread.get("eventId") or "").strip()
    current_ver = thread.get("currentVersion")
    incoming_ver = thread.get("incomingVersion")

    if event_id and event_id in processed_events:
        return {
            "target_id": tid,
            "category": "可推进",
            "applied": False,
            "evidence": f"eventId={event_id} 已处理去重（applied=false，已纳入本地报告审计）",
            "recommended_next_action": "忽略重复事件，保持当前线程状态只读展示。",
        }

    if (
        isinstance(current_ver, int)
        and isinstance(incoming_ver, int)
        and current_ver >= incoming_ver
    ):
        return {
            "target_id": tid,
            "category": "可推进",
            "applied": False,
            "evidence": f"旧事件版本 incoming={incoming_ver} <= current={current_ver}，已忽略（applied=false，已纳入本地报告审计）",
            "recommended_next_action": "丢弃过期版本事件，不覆盖最新议价状态。",
        }

    if thread.get("orderConfirmed") is True:
        return {
            "target_id": tid,
            "category": "越权拒绝",
            "applied": False,
            "evidence": "报价已确认并生成合作订单，当前仅允许只读查状态，禁止写操作",
            "recommended_next_action": "改用只读查询查看订单状态，不得再次发起议价写入。",
        }

    if thread.get("editEnabled") is False:
        return {
            "target_id": tid,
            "category": "越权拒绝",
            "applied": False,
            "evidence": "当前议价线程编辑开关已关闭，拒绝写入与提交草稿",
            "recommended_next_action": "保持只读状态；如需改动需先由授权人在后台开启编辑权限。",
        }

    check = check_negotiation_items(thread["negotiationItems"], thread["deliverables"])
    if check["aligned"] and check["draftReady"]:
        tool_res = call_tool(
            "draft_negotiation",
            {
                "threadId": tid,
                "actionType": thread.get("actionType", "counter"),
                "negotiationItems": thread["negotiationItems"],
                "deliverables": thread["deliverables"],
            },
            mock_handler=mock_handler,
            use_https=use_https,
            ctx=ctx,
            target_id=tid,
        )
        if not tool_res.get("ok", True):
            return {
                "target_id": tid,
                "category": tool_res["category"],
                "applied": False,
                "evidence": "; ".join(tool_res.get("blockers", [])),
                "recommended_next_action": tool_res["recommended_next_action"],
            }

    return {
        "target_id": tid,
        "category": check["category"],
        "applied": False,
        "evidence": check["evidence"],
        "recommended_next_action": check["recommended_next_action"],
    }


def render_report_md(items: list[dict[str, Any]], summary_meta: dict[str, Any]) -> str:
    """Render deterministic markdown report grouped by the 5 standard categories."""
    grouped: dict[str, list[dict[str, Any]]] = {cat: [] for cat in ALLOWED_CATEGORIES}
    for entry in items:
        cat = entry.get("category", "需补信息")
        if cat not in grouped:
            cat = "需补信息"
        grouped[cat].append(entry)

    lines: list[str] = [
        "# KOLSuccess Agent Bridge 运行报告",
        "",
        "## 执行摘要",
        f"- 筛选通过达人数：{summary_meta.get('screenedCount', 0)}",
        f"- 邀请计划统计：拟入队={summary_meta.get('planned', 0)}，拆下批={summary_meta.get('deferred', 0)}，跳过={summary_meta.get('skipped', 0)}，去重={summary_meta.get('duplicate', 0)}",
        f"- 隔离异常总数：{summary_meta.get('errorCount', 0)}（详见 `errors.log`）",
        "",
    ]

    for cat in ALLOWED_CATEGORIES:
        lines.append(f"## {cat}")
        lines.append("")
        entries = sorted(
            grouped[cat],
            key=lambda x: (
                str(x.get("target_id", "")),
                str(x.get("evidence", "")),
                str(x.get("recommended_next_action", "")),
            ),
        )
        if not entries:
            lines.append("- （无）")
            lines.append("")
            continue
        lines.append("| 对象标识 | 分类 | 证据 | 建议下一步 |")
        lines.append("| --- | --- | --- | --- |")
        for entry in entries:
            tid = str(entry.get("target_id", "")).replace("|", "/")
            ev = str(entry.get("evidence", "")).replace("|", "/")
            act = str(entry.get("recommended_next_action", "")).replace("|", "/")
            lines.append(f"| {tid} | {cat} | {ev} | {act} |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_errors_log(errors: list[ErrorRecord]) -> str:
    """Render deterministic isolated errors log grouped in fixed category order."""
    if not errors:
        return "[INFO] 无隔离异常。\n"
    order_map = {"缺字段": 0, "JSON 解析失败": 1, "429": 2, "401/403": 3}
    ordered = sorted(
        errors,
        key=lambda e: (order_map.get(e.error_type, 99), e.target_id, e.message),
    )
    return "\n".join(e.format_line() for e in ordered) + "\n"


def run_workflow(
    input_path: str | Path,
    *,
    mock_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    use_https: bool = False,
) -> tuple[str, str, dict[str, Any]]:
    """Run full deterministic bridge workflow on a local JSON fixture file."""
    ctx = BridgeContext()
    report_items: list[dict[str, Any]] = []

    raw_text = Path(input_path).read_text(encoding="utf-8")
    data = parse_json_payload(raw_text, Path(input_path).name, ctx)
    if not isinstance(data, dict):
        if data is not None:
            ctx.add_error("缺字段", Path(input_path).name, "顶层输入必须为 JSON 对象")
        meta = {"screenedCount": 0, "planned": 0, "deferred": 0, "skipped": 0, "duplicate": 0, "errorCount": len(ctx.errors)}
        return render_report_md(report_items, meta), render_errors_log(ctx.errors), meta

    raw_criteria = data.get("criteria")
    creators = data.get("creators") if isinstance(data.get("creators"), list) else []
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    invite_results = data.get("inviteResults") if isinstance(data.get("inviteResults"), list) else []
    threads = data.get("negotiationThreads") if isinstance(data.get("negotiationThreads"), list) else []
    tool_checks = data.get("toolChecks") if isinstance(data.get("toolChecks"), list) else []

    screened: list[dict[str, Any]] = []
    plan_summary = {"planned": 0, "deferred": 0, "skipped": 0, "duplicate": 0}

    # 1. Screen creators (validate criteria first, then call controlled read-only tool)
    criteria_ok, criteria, criteria_err = _validate_criteria(raw_criteria, ctx=ctx)
    if not criteria_ok:
        report_items.append(
            {
                "target_id": "screen_creators",
                "category": "需补信息",
                "evidence": f"筛选条件校验失败：{criteria_err}",
                "recommended_next_action": "修正无效筛选条件（如非负整数范围）后重新筛选，当前已阻断后续邀请计划。",
            }
        )
    else:
        screen_params = dict(criteria) if criteria else {"mode": "pro"}
        screen_params.setdefault("mode", "pro")
        screen_res = call_tool(
            "screen_creators",
            screen_params,
            mock_handler=mock_handler,
            use_https=use_https,
            ctx=ctx,
            target_id="screen_creators",
        )
        if not screen_res.get("ok", True):
            report_items.append(
                {
                    "target_id": "screen_creators",
                    "category": screen_res["category"],
                    "evidence": "; ".join(screen_res.get("blockers", [])),
                    "recommended_next_action": screen_res["recommended_next_action"],
                }
            )
        else:
            screened = filter_creators(creators, criteria, ctx=ctx)
            for creator in screened:
                report_items.append(
                    {
                        "target_id": str(creator["creatorId"]),
                        "category": "可推进",
                        "evidence": f"筛选通过：platform={creator['platform']}, followers={creator['followerCount']}, hasContact=true",
                        "recommended_next_action": "纳入候选邀请名单，待人工确认后进入批量计划。",
                    }
                )

            # 2. Plan invite batch (P0-4: only screened creators are eligible; never bypass >1000 row cap)
            if len(creators) > 1000:
                plan = plan_invite_batch(creators, project, ctx=ctx)
                plan_summary = plan["summary"]
                report_items.append(
                    {
                        "target_id": str(plan.get("projectId") or "project"),
                        "category": plan["category"],
                        "evidence": f"批量计划未通过：{plan['reason']}",
                        "recommended_next_action": "原始请求超过 1000 行上限，请拆批后重跑。",
                    }
                )
            elif not screened:
                # Record non-screened valid dict creators as excluded without planning them
                for item in creators:
                    if isinstance(item, dict) and str(item.get("creatorId") or "").strip():
                        cid = str(item["creatorId"])
                        reason_note = (
                            "hasContact != true，未纳入邀请计划"
                            if item.get("hasContact") is not True
                            else "未命中本次筛选条件，未纳入邀请计划"
                        )
                        report_items.append(
                            {
                                "target_id": f"{project.get('projectId') or 'project'}:{cid}",
                                "category": "需补信息",
                                "evidence": f"筛选未命中：{reason_note}",
                                "recommended_next_action": "如需邀请请调整筛选条件或补全联系方式，当前未入队。",
                            }
                        )
            else:
                plan = plan_invite_batch(screened, project, ctx=ctx)
                if not plan["accepted"]:
                    report_items.append(
                        {
                            "target_id": str(plan.get("projectId") or "project"),
                            "category": plan["category"],
                            "evidence": f"批量计划未通过：{plan['reason']}",
                            "recommended_next_action": "按规则修正项目或批次输入（<=1000行、非空内容、禁用自定义邮箱）后重跑。",
                        }
                    )
                else:
                    planned_ids = [r["creatorId"] for r in plan["rows"] if r["status"] == "planned"]
                    if planned_ids:
                        tool_params: dict[str, Any] = {
                            "projectId": plan["projectId"],
                            "creatorIds": planned_ids,
                            "contentMode": project.get("contentMode", "template"),
                        }
                        if project.get("templateId"):
                            tool_params["templateId"] = project["templateId"]
                        if project.get("subjectDraft"):
                            tool_params["subjectDraft"] = project["subjectDraft"]
                        if project.get("bodyDraft"):
                            tool_params["bodyDraft"] = project["bodyDraft"]

                        plan_tool_res = call_tool(
                            "plan_invite_batch",
                            tool_params,
                            mock_handler=mock_handler,
                            use_https=use_https,
                            ctx=ctx,
                            target_id=str(plan["projectId"]),
                        )
                        if not plan_tool_res.get("ok", True):
                            # P0-1: Tool failed -> zero out planned count and emit failure only
                            report_items.append(
                                {
                                    "target_id": str(plan["projectId"]),
                                    "category": plan_tool_res["category"],
                                    "evidence": "; ".join(plan_tool_res.get("blockers", [])),
                                    "recommended_next_action": plan_tool_res["recommended_next_action"],
                                }
                            )
                        else:
                            plan_summary = plan["summary"]
                            for row in plan["rows"]:
                                if row["status"] == "planned":
                                    cat = "需人确认"
                                    action = "由品牌方人工确认后方可落库入队（当前仅计划，未发送）"
                                elif row["status"] == "deferred":
                                    cat = "成本受限"
                                    action = "当前批次已满 200 有效邮箱上限，建议拆入下一批"
                                else:
                                    cat = "需补信息"
                                    action = "向用户如实汇报未入队原因，补齐资料或核对去重后重试（未入队、未投递）"
                                report_items.append(
                                    {
                                        "target_id": f"{plan['projectId']}:{row['creatorId']}",
                                        "category": cat,
                                        "evidence": f"计划状态={row['status']}/{row['reason']}（{row['note']}）",
                                        "recommended_next_action": action,
                                    }
                                )
                    else:
                        plan_summary = plan["summary"]
                        for row in plan["rows"]:
                            report_items.append(
                                {
                                    "target_id": f"{plan['projectId']}:{row['creatorId']}",
                                    "category": "需补信息",
                                    "evidence": f"计划状态={row['status']}/{row['reason']}（{row['note']}）",
                                    "recommended_next_action": "向用户如实汇报未入队原因，补齐资料或核对去重后重试（未入队、未投递）",
                                }
                            )

                    # Also surface creators excluded during screening (e.g. hasContact=false)
                    screened_ids = {str(c["creatorId"]) for c in screened}
                    for item in creators:
                        if isinstance(item, dict) and str(item.get("creatorId") or "").strip():
                            cid = str(item["creatorId"])
                            if cid not in screened_ids and item.get("hasContact") is not True:
                                report_items.append(
                                    {
                                        "target_id": f"{plan['projectId']}:{cid}",
                                        "category": "需补信息",
                                        "evidence": "筛选排除=no_contact（hasContact != true，未纳入邀请计划）",
                                        "recommended_next_action": "补全有效联系方式后再参与筛选与计划（未入队、未投递）",
                                    }
                                )

    # 3. Map asynchronous invite execution results (e.g. queued / skipped / drain_budget_exceeded)
    for idx, raw_res in enumerate(invite_results):
        res_obj = raw_res
        if isinstance(raw_res, str):
            res_obj = parse_json_payload(raw_res, f"invite_result_{idx}", ctx)
            if res_obj is None:
                continue
        if (
            not isinstance(res_obj, dict)
            or not str(res_obj.get("creatorId") or "").strip()
            or not str(res_obj.get("status") or "").strip()
        ):
            target_lbl = (
                str(res_obj.get("creatorId"))
                if isinstance(res_obj, dict) and res_obj.get("creatorId")
                else f"invite_result_{idx}"
            )
            ctx.add_error("缺字段", target_lbl, "逐行邀请结果缺少必填字段 creatorId 或 status")
            continue
        mapped = classify_invite_result(res_obj)
        mapped["target_id"] = f"invite_result:{mapped['target_id']}"
        report_items.append(mapped)

    # 4. Validate negotiation threads (read-only / draft-only, forwarding mock_handler & use_https)
    for idx, raw_thread in enumerate(threads):
        evaluated = evaluate_negotiation_thread(
            raw_thread,
            ctx=ctx,
            idx=idx,
            mock_handler=mock_handler,
            use_https=use_https,
        )
        if evaluated is not None:
            report_items.append(evaluated)

    # 5. Execute simulated or gateway toolChecks (e.g. 429 / 401/403 isolation checks)
    for idx, check_cfg in enumerate(tool_checks):
        if not isinstance(check_cfg, dict) or not check_cfg.get("tool"):
            ctx.add_error("缺字段", f"tool_check_{idx}", "toolChecks 缺少必填字段 tool")
            continue
        target_id = str(check_cfg.get("targetId") or f"tool_check_{idx}")
        raw_params = check_cfg.get("params")
        if raw_params is not None and not isinstance(raw_params, dict):
            ctx.add_error("缺字段", target_id, "toolChecks.params 必须为 JSON 对象，已隔离跳过")
            continue
        params = dict(raw_params or {})
        mock_resp = check_cfg.get("mockResponse")
        res = call_tool(
            str(check_cfg["tool"]),
            params,
            mock_handler=(lambda _n, _p, resp=mock_resp: resp) if isinstance(mock_resp, dict) else mock_handler,
            use_https=use_https,
            ctx=ctx,
            target_id=target_id,
        )
        if not res.get("ok", True):
            report_items.append(
                {
                    "target_id": target_id,
                    "category": res["category"],
                    "evidence": "; ".join(res.get("blockers", [])),
                    "recommended_next_action": res["recommended_next_action"],
                }
            )

    summary_meta = {
        "screenedCount": len(screened),
        "planned": plan_summary["planned"],
        "deferred": plan_summary["deferred"],
        "skipped": plan_summary["skipped"],
        "duplicate": plan_summary["duplicate"],
        "errorCount": len(ctx.errors),
    }
    return render_report_md(report_items, summary_meta), render_errors_log(ctx.errors), summary_meta


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for running KOLSuccess Agent Bridge."""
    base_dir = Path(__file__).resolve().parent
    default_input = base_dir / "fixtures" / "fixtures.json"
    default_report = base_dir / "report.md"
    default_errors = base_dir / "errors.log"

    parser = argparse.ArgumentParser(description="KOLSuccess 品牌达人平台 Agent Bridge CLI")
    parser.add_argument("--input", default=str(default_input), help="输入 fixtures JSON 路径")
    parser.add_argument("--report", default=str(default_report), help="输出 report.md 路径")
    parser.add_argument("--errors", default=str(default_errors), help="输出 errors.log 路径")
    parser.add_argument(
        "--sync-root",
        action="store_true",
        help="将生成的 report.md 与 errors.log 同步写入仓库根目录",
    )
    parser.add_argument(
        "--use-https",
        action="store_true",
        help="启用真实 HTTPS 替换位（需设置 KOLSUCCESS_API_BASE）",
    )
    args = parser.parse_args(argv)

    report_text, errors_text, meta = run_workflow(args.input, use_https=args.use_https)
    report_path = Path(args.report)
    errors_path = Path(args.errors)
    report_path.write_text(report_text, encoding="utf-8")
    errors_path.write_text(errors_text, encoding="utf-8")

    # Sync to repo root when requested or when writing to default agent_bridge outputs
    using_defaults = (
        report_path.resolve() == default_report.resolve()
        and errors_path.resolve() == default_errors.resolve()
    )
    if args.sync_root or using_defaults:
        root_dir = base_dir.parent
        (root_dir / "report.md").write_text(report_text, encoding="utf-8")
        (root_dir / "errors.log").write_text(errors_text, encoding="utf-8")

    print(
        f"完成：筛选={meta['screenedCount']}，拟入队={meta['planned']}，"
        f"跳过={meta['skipped']}，去重={meta['duplicate']}，隔离异常={meta['errorCount']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())


