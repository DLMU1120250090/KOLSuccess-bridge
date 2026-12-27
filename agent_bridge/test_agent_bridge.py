import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from agent_bridge import (
    BridgeContext,
    call_tool,
    check_negotiation_items,
    classify_invite_result,
    evaluate_negotiation_thread,
    filter_creators,
    main,
    plan_invite_batch,
    run_workflow,
)


FIXTURES_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "fixtures.json")


class TestModuleBScreeningAndIsolation(unittest.TestCase):
    """Independent Test Oracle tests for Module B (filter_creators + call_tool)."""

    def test_filter_creators_excludes_no_contact_and_sorts_deterministically(self) -> None:
        with open(FIXTURES_PATH, encoding="utf-8") as f:
            data = json.load(f)

        ctx = BridgeContext()
        result = filter_creators(data["creators"], data["criteria"], ctx=ctx)

        # c_003 (hasContact=false) excluded normally; c_001 comes before c_002 on tie (85000)
        self.assertEqual([c["creatorId"] for c in result], ["c_001", "c_002"])

        # Fault isolation: missing-field row & malformed JSON string logged without aborting A/B
        error_types = [e.error_type for e in ctx.errors]
        self.assertEqual(error_types, ["缺字段", "JSON 解析失败"])

    def test_has_contact_must_be_strict_boolean_true(self) -> None:
        creators = [
            {
                "creatorId": "c_str_true",
                "name": "Fake True",
                "platform": "TikTok",
                "followerCount": 50000,
                "avgViews": 2000,
                "hasContact": "true",
            },
            {
                "creatorId": "c_missing_contact",
                "name": "Missing Contact",
                "platform": "TikTok",
                "followerCount": 50000,
                "avgViews": 2000,
            },
        ]
        result = filter_creators(creators, {"platform": "TikTok"})
        self.assertEqual(result, [])

    def test_call_tool_rejects_forbidden_params(self) -> None:
        res = call_tool(
            "plan_invite_batch",
            {"projectId": "p1", "creatorIds": ["c_001"], "customEmails": ["a@b.com"]},
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["category"], "越权拒绝")

    def test_call_tool_sanitizes_429_and_401_without_raw_body_leakage(self) -> None:
        ctx = BridgeContext()

        def mock_429(_name: str, _params: dict) -> dict:
            return {
                "ok": False,
                "status_code": 429,
                "retry_after": 42,
                "raw_body": "INTERNAL_SECRET_QUOTA_STACKTRACE",
            }

        def mock_403(_name: str, _params: dict) -> dict:
            return {
                "ok": False,
                "status_code": 403,
                "raw_body": "INTERNAL_DB_UID_9981_FORBIDDEN",
            }

        r429 = call_tool("screen_creators", {"mode": "pro"}, mock_handler=mock_429, ctx=ctx)
        self.assertEqual(r429["category"], "成本受限")
        self.assertEqual(r429["retry_after"], 42)
        self.assertNotIn("INTERNAL_SECRET_QUOTA_STACKTRACE", json.dumps(r429, ensure_ascii=False))

        r403 = call_tool("screen_creators", {"mode": "pro"}, mock_handler=mock_403, ctx=ctx)
        self.assertEqual(r403["category"], "越权拒绝")
        self.assertNotIn("INTERNAL_DB_UID_9981_FORBIDDEN", json.dumps(r403, ensure_ascii=False))

        self.assertEqual([e.error_type for e in ctx.errors], ["429", "401/403"])

    def test_filter_creators_handles_contradictory_range_and_empty_keyword(self) -> None:
        sample = [
            {
                "creatorId": "c_010",
                "name": "Alice",
                "platform": "TikTok",
                "followerCount": 50000,
                "avgViews": 3000,
                "hasContact": True,
            }
        ]
        # Contradictory range returns empty safely without crashing
        self.assertEqual(
            filter_creators(sample, {"followerMin": 100000, "followerMax": 10000}),
            [],
        )
        # keyword mode without aiQuery returns empty safely
        self.assertEqual(
            filter_creators(sample, {"mode": "keyword", "aiQuery": "   "}),
            [],
        )


class TestModuleCInvitePlanning(unittest.TestCase):
    """Independent Test Oracle tests for Module C (plan_invite_batch & result classification)."""

    def test_rejects_over_1000_rows_or_empty_content(self) -> None:
        too_many = [
            {"creatorId": f"c_{i}", "hasContact": True, "email_hash": f"h_{i}"}
            for i in range(1001)
        ]
        res_over = plan_invite_batch(
            too_many,
            {"projectId": "p1", "contentMode": "template", "templateId": "tpl_1"},
        )
        self.assertFalse(res_over["accepted"])
        self.assertEqual(res_over["reason"], "input_exceeds_1000_rows")

        res_empty = plan_invite_batch(
            [{"creatorId": "c_1", "hasContact": True, "email_hash": "h_1"}],
            {"projectId": "p1", "contentMode": "draft", "subjectDraft": "  ", "bodyDraft": ""},
        )
        self.assertFalse(res_empty["accepted"])
        self.assertEqual(res_empty["reason"], "empty_email_content")

    def test_priority_dedup_expired_and_no_custom_email_output(self) -> None:
        # Expired project fails fast before row-level dedup/no_email
        expired_res = plan_invite_batch(
            [
                {"creatorId": "c_1", "hasContact": False},
                {"creatorId": "c_1", "hasContact": False},
            ],
            {"projectId": "p_exp", "expired": True, "templateId": "tpl_1"},
        )
        self.assertEqual([r["reason"] for r in expired_res["rows"]], ["project_expired", "project_expired"])

        # Project with customEmails must be rejected as 越权拒绝
        rejected = plan_invite_batch(
            [{"creatorId": "c_1", "hasContact": True, "email_hash": "h_1"}],
            {"projectId": "p1", "templateId": "tpl_1", "customEmails": ["x@y.com"]},
        )
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["category"], "越权拒绝")

        # Mixed valid, duplicate_in_request, already_invited, no_email, duplicate_email, customEmail ignored
        mixed_res = plan_invite_batch(
            [
                {"creatorId": "c_1", "hasContact": True, "email_hash": "h_1", "customEmail": "bad@leak.com"},
                {"creatorId": "c_1", "hasContact": True, "email_hash": "h_1"},
                {"creatorId": "c_old", "hasContact": True, "email_hash": "h_old"},
                {"creatorId": "c_nomail", "hasContact": False},
                {"creatorId": "c_2", "hasContact": True, "email_hash": "h_1"},
            ],
            {
                "projectId": "p1",
                "templateId": "tpl_1",
                "alreadyInvitedCreatorIds": ["c_old"],
            },
        )
        reasons = [(r["creatorId"], r["status"], r["reason"]) for r in mixed_res["rows"]]
        self.assertEqual(
            reasons,
            [
                ("c_1", "planned", "ready_for_confirmation"),
                ("c_1", "duplicate", "duplicate_in_request"),
                ("c_old", "skipped", "already_invited"),
                ("c_nomail", "skipped", "no_email"),
                ("c_2", "duplicate", "duplicate_email"),
            ],
        )
        serialized = json.dumps(mixed_res, ensure_ascii=False)
        self.assertNotIn("bad@leak.com", serialized)
        self.assertNotIn("已发送", serialized)

    def test_splits_batches_at_200_unique_emails(self) -> None:
        creators = [
            {"creatorId": f"c_{i:03d}", "hasContact": True, "email_hash": f"h_{i:03d}"}
            for i in range(205)
        ]
        res = plan_invite_batch(creators, {"projectId": "p_big", "templateId": "tpl_1"})
        self.assertTrue(res["accepted"])
        self.assertEqual(res["summary"]["planned"], 200)
        self.assertEqual(res["summary"]["deferred"], 5)
        self.assertEqual(res["rows"][-1]["reason"], "batch_limit_200_exceeded")

    def test_drain_budget_exceeded_requires_retry_never_sent(self) -> None:
        mapped = classify_invite_result(
            {"creatorId": "c_timeout", "status": "failed", "reason": "drain_budget_exceeded"}
        )
        self.assertEqual(mapped["category"], "可推进")
        self.assertIn("需重试", mapped["recommended_next_action"])
        self.assertNotIn("已发送", json.dumps(mapped, ensure_ascii=False))


class TestModuleDNegotiationAndWorkflow(unittest.TestCase):
    """Independent Test Oracle tests for Module D (negotiation check + deterministic report & errors)."""

    def test_check_negotiation_items_and_thread_guards(self) -> None:
        mismatch = check_negotiation_items(
            [{"deliverableKey": "v1", "proposedPrice": 100}],
            ["v1", "v2"],
        )
        self.assertFalse(mismatch["aligned"])
        self.assertEqual(mismatch["category"], "需补信息")

        # Layered negotiation validation: length aligned without currency -> aligned=True, draftReady=False (需补信息)
        no_currency = check_negotiation_items(
            [
                {"deliverableKey": "v1", "proposedPrice": 100},
                {"deliverableKey": "v2", "proposedPrice": 200},
            ],
            ["v1", "v2"],
        )
        self.assertTrue(no_currency["aligned"])
        self.assertFalse(no_currency["draftReady"])
        self.assertEqual(no_currency["category"], "需补信息")

        # Missing currency must NOT trigger draft_negotiation tool call
        draft_calls = []
        blocked_thread = evaluate_negotiation_thread(
            {
                "threadId": "t_nocurrency",
                "editEnabled": True,
                "deliverables": ["v1"],
                "negotiationItems": [{"deliverableKey": "v1", "proposedPrice": 450}],
            },
            mock_handler=lambda name, params: draft_calls.append(name) or {"ok": True},
        )
        self.assertEqual(blocked_thread["category"], "需补信息")
        self.assertEqual(draft_calls, [])

        # Full valid draft items with 3-letter uppercase currency -> aligned=True, draftReady=True (需人确认)
        aligned = check_negotiation_items(
            [
                {"deliverableKey": "v1", "proposedPrice": 100, "currency": "USD"},
                {"deliverableKey": "v2", "proposedPrice": 200, "currency": "USD"},
            ],
            ["v1", "v2"],
        )
        self.assertTrue(aligned["aligned"])
        self.assertTrue(aligned["draftReady"])
        self.assertEqual(aligned["category"], "需人确认")

        # Stale version event ignored (applied=false)
        stale = evaluate_negotiation_thread(
            {
                "threadId": "t_stale",
                "currentVersion": 5,
                "incomingVersion": 5,
                "deliverables": ["v1"],
                "negotiationItems": [{"deliverableKey": "v1", "proposedPrice": 100}],
            }
        )
        self.assertFalse(stale["applied"])
        self.assertIn("applied=false", stale["evidence"])

        # Confirmed order or disabled edit switch is read-only / rejected for writes
        readonly = evaluate_negotiation_thread(
            {
                "threadId": "t_ro",
                "orderConfirmed": True,
                "deliverables": ["v1"],
                "negotiationItems": [{"deliverableKey": "v1", "proposedPrice": 100}],
            }
        )
        self.assertEqual(readonly["category"], "越权拒绝")

    def test_report_groups_categories_and_forbids_misleading_words(self) -> None:
        report_md, _errors_log, _meta = run_workflow(FIXTURES_PATH)
        for cat in ("## 可推进", "## 需补信息", "## 需人确认", "## 越权拒绝", "## 成本受限"):
            self.assertIn(cat, report_md)

        # skipped / duplicate lines must never contain "已发送"
        for line in report_md.splitlines():
            if "skipped/" in line or "duplicate/" in line:
                self.assertNotIn("已发送", line)
            if "drain_budget_exceeded" in line:
                self.assertIn("需重试", line)

    def test_errors_log_isolates_all_four_error_classes_without_aborting(self) -> None:
        report_md, errors_log, _meta = run_workflow(FIXTURES_PATH)
        for prefix in ("[缺字段]", "[JSON 解析失败]", "[429]", "[401/403]"):
            self.assertIn(prefix, errors_log)
        # Sensitive upstream bodies must never leak into report or errors.log
        self.assertNotIn("INTERNAL_QUOTA_BUCKET_EXHAUSTED", errors_log)
        self.assertNotIn("INTERNAL_OWNER_MISMATCH_UID_42", report_md)
        # Normal creators still present despite bad rows
        self.assertIn("c_001", report_md)

    def test_deterministic_double_run_produces_identical_report_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            r1 = Path(tmp) / "r1.md"
            e1 = Path(tmp) / "e1.log"
            r2 = Path(tmp) / "r2.md"
            e2 = Path(tmp) / "e2.log"

            main(["--input", FIXTURES_PATH, "--report", str(r1), "--errors", str(e1)])
            main(["--input", FIXTURES_PATH, "--report", str(r2), "--errors", str(e2)])

            self.assertEqual(r1.read_text(encoding="utf-8"), r2.read_text(encoding="utf-8"))
            self.assertEqual(e1.read_text(encoding="utf-8"), e2.read_text(encoding="utf-8"))


class TestP0P1ContractAndRegression(unittest.TestCase):
    """Regression suite covering P0 review probes, P1 contract enforcement, and HTTPS stub."""

    def test_tool_whitelist_and_additional_properties_guard(self) -> None:
        called: list[str] = []

        def spy_handler(name: str, _params: dict) -> dict:
            called.append(name)
            return {"ok": True}

        unknown = call_tool("other_tool", {}, mock_handler=spy_handler)
        self.assertEqual(unknown["category"], "越权拒绝")
        self.assertEqual(called, [])

        extra = call_tool(
            "screen_creators",
            {"mode": "pro", "unexpectedField": 123},
            mock_handler=spy_handler,
        )
        self.assertEqual(extra["category"], "越权拒绝")
        self.assertEqual(called, [])

    def test_conditional_required_fields_on_tools(self) -> None:
        kw_blank = call_tool("screen_creators", {"mode": "keyword", "aiQuery": "   "})
        self.assertEqual(kw_blank["category"], "需补信息")

        tpl_missing = call_tool(
            "plan_invite_batch",
            {"projectId": "p1", "creatorIds": ["c_1"], "contentMode": "template"},
        )
        self.assertEqual(tpl_missing["category"], "需补信息")

        draft_missing = call_tool(
            "plan_invite_batch",
            {
                "projectId": "p1",
                "creatorIds": ["c_1"],
                "contentMode": "draft",
                "subjectDraft": "Hello",
            },
        )
        self.assertEqual(draft_missing["category"], "需补信息")

        no_curr = call_tool(
            "draft_negotiation",
            {
                "threadId": "t1",
                "actionType": "counter",
                "deliverables": ["v1"],
                "negotiationItems": [{"deliverableKey": "v1", "proposedPrice": 100}],
            },
        )
        self.assertEqual(no_curr["category"], "需补信息")

    def test_p0_tool_failure_halts_dependent_steps_and_forwards_mock(self) -> None:
        with open(FIXTURES_PATH, encoding="utf-8") as f:
            base = json.load(f)
        creator = base["creators"][0]
        thread = next(t for t in base["negotiationThreads"] if t["threadId"] == "thread_ok")

        def run_case(fail_tool: str | None = None, code: int = 403, **overrides):
            calls: list[tuple[str, dict]] = []

            def mock(name: str, params: dict) -> dict:
                calls.append((name, params))
                if name == fail_tool:
                    return {
                        "status_code": code,
                        "raw_body": "MOCK_SECRET",
                        "retry_after": 25,
                    }
                return {"ok": True}

            payload = {
                "criteria": base["criteria"],
                "project": base["project"],
                "creators": [creator],
                "negotiationThreads": [thread],
                "inviteResults": [{"creatorId": "control", "status": "queued"}],
            }
            payload.update(overrides)
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "case.json"
                p.write_text(json.dumps(payload), encoding="utf-8")
                report, log, meta = run_workflow(p, mock_handler=mock)
                return calls, report, log, meta

        # P0-1: screen_creators 429 stops plan_invite_batch, keeps independent thread & receipt
        calls, report, log, meta = run_case("screen_creators", 429)
        self.assertEqual([c[0] for c in calls], ["screen_creators", "draft_negotiation"])
        self.assertEqual(meta["planned"], 0)
        self.assertIn("control", report)
        self.assertIn("[429]", log)
        self.assertNotIn("MOCK_SECRET", report + log)

        # P0-1: plan_invite_batch 403 zeros planned and never emits 需人确认 for planned rows
        calls, report, log, meta = run_case("plan_invite_batch", 403)
        self.assertEqual(meta["planned"], 0)
        self.assertNotIn("planned/ready_for_confirmation", report)
        self.assertIn("[401/403]", log)

        # P0-5: draft_negotiation 401 receives mock_handler & blocks thread_ok
        calls, report, log, meta = run_case("draft_negotiation", 401)
        self.assertIn("draft_negotiation", [c[0] for c in calls])
        self.assertIn("target=thread_ok", log)
        self.assertIn("| thread_ok | 越权拒绝 |", report)

        # P0-4: excluded creator results in 0 screened and skips plan_invite_batch tool call
        calls, report, _log, meta = run_case(creators=[dict(creator, name="Other")])
        self.assertEqual(meta["screenedCount"], 0)
        self.assertEqual(meta["planned"], 0)
        self.assertNotIn("plan_invite_batch", [c[0] for c in calls])

        # P0-2: null processedEventIds, non-dict toolChecks.params, bad followerMin, missing status
        _calls, report, log, _meta = run_case(
            negotiationThreads=[dict(thread, threadId="bad_t", processedEventIds=None), thread],
            toolChecks=[{"tool": "screen_creators", "params": 1}],
            criteria={"followerMin": "bad"},
            inviteResults=[{"creatorId": "missing"}],
        )
        self.assertIn("target=bad_t", log)
        self.assertIn("target=tool_check_0", log)
        self.assertIn("target=criteria", log)
        self.assertIn("target=missing", log)
        self.assertIn("| thread_ok | 需人确认 |", report)

    def test_status_code_overrides_missing_or_conflicting_ok_and_https_stub(self) -> None:
        for code, expected_cat in ((401, "越权拒绝"), (403, "越权拒绝"), (429, "成本受限")):
            r_no_ok = call_tool(
                "screen_creators",
                {"mode": "pro"},
                mock_handler=lambda *_, c=code: {"status_code": c, "raw_body": "MOCK_SECRET"},
            )
            r_conflict = call_tool(
                "screen_creators",
                {"mode": "pro"},
                mock_handler=lambda *_, c=code: {"ok": True, "status_code": c, "raw_body": "MOCK_SECRET"},
            )
            for res in (r_no_ok, r_conflict):
                self.assertEqual(res["category"], expected_cat)
                self.assertNotIn("MOCK_SECRET", json.dumps(res, ensure_ascii=False))

        # Verify use_https=True routing against local HTTP stub without real credentials
        class StubHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length > 0:
                    self.rfile.read(length)
                self.send_response(429)
                self.send_header("Retry-After", "19")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"INTERNAL_HTTPS_SECRET_BODY"}')

            def log_message(self, format: str, *args) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), StubHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            with patch.dict(os.environ, {"KOLSUCCESS_API_BASE": base_url}, clear=False):
                res = call_tool("screen_creators", {"mode": "pro"}, use_https=True)
                self.assertEqual(res["category"], "成本受限")
                self.assertEqual(res["retry_after"], 19)
                self.assertNotIn("INTERNAL_HTTPS_SECRET_BODY", json.dumps(res, ensure_ascii=False))
        finally:
            server.shutdown()
            server.server_close()


class TestRound2ReviewFixes(unittest.TestCase):
    """Regression tests for Round-2 review findings (Sections 7.2 & 7.3)."""

    def test_non_string_ai_query_and_null_already_invited_isolate_without_crashing(self) -> None:
        with open(FIXTURES_PATH, encoding="utf-8") as f:
            base = json.load(f)
        creator = base["creators"][0]
        thread = next(t for t in base["negotiationThreads"] if t["threadId"] == "thread_ok")

        def run_with_override(**overrides):
            calls: list[str] = []

            def spy(name: str, _params: dict) -> dict:
                calls.append(name)
                return {"ok": True}

            payload = {
                "criteria": base["criteria"],
                "project": base["project"],
                "creators": [creator],
                "negotiationThreads": [thread],
                "inviteResults": [{"creatorId": "control", "status": "queued"}],
            }
            payload.update(overrides)
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "case.json"
                p.write_text(json.dumps(payload), encoding="utf-8")
                report, log, meta = run_workflow(p, mock_handler=spy)
                return calls, report, log, meta

        # 7.2-1: numeric aiQuery must not crash with AttributeError; blocks screening/planning only
        calls, report, log, meta = run_with_override(criteria={"mode": "keyword", "aiQuery": 123})
        self.assertEqual(meta["screenedCount"], 0)
        self.assertEqual(meta["planned"], 0)
        self.assertIn("target=criteria", log)
        self.assertIn("control", report)
        self.assertIn("| thread_ok | 需人确认 |", report)
        self.assertEqual(calls, ["draft_negotiation"])

        # 7.2-2: explicit null alreadyInvitedCreatorIds pauses project plan instead of assuming empty
        null_proj = dict(base["project"], alreadyInvitedCreatorIds=None)
        calls, report, log, meta = run_with_override(project=null_proj)
        self.assertEqual(meta["planned"], 0)
        self.assertIn("target=proj_summer_2026", log)
        self.assertIn("invalid_already_invited_history", report)
        self.assertIn("control", report)
        self.assertIn("| thread_ok | 需人确认 |", report)
        self.assertNotIn("plan_invite_batch", calls)

    def test_schema_contract_consistency_rejects_limit_null_ids_and_nested_extra_keys(self) -> None:
        downstream_calls: list[str] = []

        def spy(name: str, _params: dict) -> dict:
            downstream_calls.append(name)
            return {"ok": True}

        # 7.3-1: screen_creators limit > 200 rejected before handler
        bad_limit = call_tool("screen_creators", {"limit": 201}, mock_handler=spy)
        self.assertEqual(bad_limit["category"], "需补信息")

        # 7.3-2: plan_invite_batch creatorIds containing null rejected before handler
        bad_ids = call_tool(
            "plan_invite_batch",
            {"projectId": "p", "creatorIds": [None], "contentMode": "template", "templateId": "t"},
            mock_handler=spy,
        )
        self.assertEqual(bad_ids["category"], "需补信息")

        # 7.3-3: draft_negotiation nested item with threadVersion rejected as 越权拒绝 before handler
        bad_nested = call_tool(
            "draft_negotiation",
            {
                "threadId": "t",
                "deliverables": ["a"],
                "actionType": "counter",
                "negotiationItems": [
                    {"deliverableKey": "a", "currency": "USD", "proposedPrice": 1, "threadVersion": 1}
                ],
            },
            mock_handler=spy,
        )
        self.assertEqual(bad_nested["category"], "越权拒绝")
        self.assertEqual(downstream_calls, [])

        # Control group: valid calls for all three tools reach downstream handler cleanly
        ok_s = call_tool("screen_creators", {"mode": "pro", "limit": 50}, mock_handler=spy)
        ok_p = call_tool(
            "plan_invite_batch",
            {"projectId": "p", "creatorIds": ["c_1"], "contentMode": "template", "templateId": "t"},
            mock_handler=spy,
        )
        ok_d = call_tool(
            "draft_negotiation",
            {
                "threadId": "t",
                "deliverables": ["a"],
                "actionType": "counter",
                "negotiationItems": [{"deliverableKey": "a", "currency": "USD", "proposedPrice": 1}],
            },
            mock_handler=spy,
        )
        self.assertTrue(ok_s["ok"] and ok_p["ok"] and ok_d["ok"])
        self.assertEqual(downstream_calls, ["screen_creators", "plan_invite_batch", "draft_negotiation"])


class TestRound3ReviewFixes(unittest.TestCase):
    """Regression tests for Round-3 review findings (Sections 8.1 & 8.2)."""

    def test_tool_response_invalid_json_isolated_on_https_and_mock(self) -> None:
        with open(FIXTURES_PATH, encoding="utf-8") as f:
            base = json.load(f)
        creator = base["creators"][0]
        t1 = next(t for t in base["negotiationThreads"] if t["threadId"] == "thread_ok")
        t2 = dict(t1, threadId="thread_ok_2")

        # 1) Local HTTP stub returns {bad on first draft_negotiation call, valid JSON on all others
        draft_calls = {"count": 0}

        class BadJsonOnceHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length > 0:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if self.path.endswith("/draft_negotiation"):
                    draft_calls["count"] += 1
                    if draft_calls["count"] == 1:
                        self.wfile.write(b"{bad_SECRET_JSON_PAYLOAD")
                        return
                self.wfile.write(b'{"ok": true}')

            def log_message(self, format: str, *args) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), BadJsonOnceHandler)
        bg = threading.Thread(target=server.serve_forever, daemon=True)
        bg.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            payload = {
                "criteria": base["criteria"],
                "project": base["project"],
                "creators": [creator],
                "negotiationThreads": [t1, t2],
                "inviteResults": [{"creatorId": "control", "status": "queued"}],
            }
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "case.json"
                p.write_text(json.dumps(payload), encoding="utf-8")
                with patch.dict(os.environ, {"KOLSUCCESS_API_BASE": base_url}, clear=False):
                    report, log, meta = run_workflow(p, use_https=True)

            self.assertIn("[JSON 解析失败] target=thread_ok", log)
            self.assertNotIn("bad_SECRET_JSON_PAYLOAD", report + log)
            self.assertIn("| thread_ok | 需补信息 |", report)
            self.assertIn("| thread_ok_2 | 需人确认 |", report)
            self.assertIn("control", report)
            self.assertEqual(meta["planned"], 1)
        finally:
            server.shutdown()
            server.server_close()

        # 2) mock_handler raising JSONDecodeError on screen_creators halts downstream planning safely
        def bad_mock(name: str, _params: dict) -> dict:
            if name == "screen_creators":
                raise json.JSONDecodeError("bad", "{bad", 1)
            return {"ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "case2.json"
            p.write_text(
                json.dumps(
                    {
                        "criteria": base["criteria"],
                        "project": base["project"],
                        "creators": [creator],
                        "inviteResults": [{"creatorId": "control", "status": "queued"}],
                    }
                ),
                encoding="utf-8",
            )
            report, log, meta = run_workflow(p, mock_handler=bad_mock)
        self.assertEqual(meta["planned"], 0)
        self.assertIn("[JSON 解析失败] target=screen_creators", log)
        self.assertIn("control", report)

    def test_criteria_limit_truncates_sorted_results_and_downstream_plan(self) -> None:
        with open(FIXTURES_PATH, encoding="utf-8") as f:
            base = json.load(f)
        # First two creators in fixtures both match ("c_002" and "c_001"), sorted deterministically -> c_001 first
        two_creators = base["creators"][:2]
        plan_calls: list[dict] = []

        def spy(name: str, params: dict) -> dict:
            if name == "plan_invite_batch":
                plan_calls.append(params)
            return {"ok": True}

        payload = {
            "criteria": dict(base["criteria"], limit=1),
            "project": base["project"],
            "creators": two_creators,
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "limit_case.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            report, _log, meta = run_workflow(p, mock_handler=spy)

        self.assertEqual(meta["screenedCount"], 1)
        self.assertEqual(meta["planned"], 1)
        self.assertEqual(len(plan_calls), 1)
        self.assertEqual(plan_calls[0]["creatorIds"], ["c_001"])
        self.assertIn("c_001", report)


if __name__ == "__main__":
    unittest.main()
