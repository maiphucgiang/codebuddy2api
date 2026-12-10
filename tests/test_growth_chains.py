#!/usr/bin/env python3
"""Test growth automation chains: payload shapes, orchestration and guard rails."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Allow direct execution.

import json
import unittest
from unittest.mock import Mock, patch

import httpx

from app import growth_chains, growth_events, growth_tasks

def envelope(data, code=0):
    return {"code": code, "msg": "ok" if code == 0 else "synthetic rejection", "data": data}


def raw_task(code, *, current=0, target=1, accept="accepted", locked=False):
    return {"task_code": code, "title": code, "task_desc": "", "locked": locked,
            "accept_status": accept, "current": current, "target": target,
            "reward_credit": 100, "reward_energy": 5}


def default_tasks():
    return [raw_task("chat_5", current=3, target=5),
            raw_task("RichMeow_Chat", current=0, target=1),
            raw_task("Library_read", current=0, target=1)]

class ChainHarness(unittest.TestCase):
    def setUp(self):
        self.posts = []
        self.tasks_table = default_tasks()
        self.claims = {}
        self.real = httpx.Client

    def transport(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.posts.append({"method": method, "path": path, "host": request.url.host,
                           "body": json.loads(request.read().decode("utf-8")) if request.content else None,
                           "headers": {key.lower(): value for key, value in request.headers.items()}})
        if method == "GET" and path == growth_tasks.TASKS_PATH:
            return httpx.Response(200, json=envelope({"tasks": self.tasks_table}))
        if method == "POST" and path == growth_tasks.ACCEPT_PATH:
            # 上游 accept 成功即登记：后续回读的 accept_status 已变化。
            codes = (json.loads(request.content.decode()).get("task_codes") or []) if request.content else []
            for task in self.tasks_table:
                if task["task_code"] in codes:
                    task["accept_status"] = "accepted"
            return httpx.Response(200, json=envelope({}))
        if method == "POST" and path.endswith("/claim"):
            code = request.url.path.split("/")[-2]
            payload = self.claims.get(code, {"already_claimed": False, "credit": 100, "energy": 5})
            return httpx.Response(200, json=envelope(payload))
        if method == "POST" and path == "/v2/report":
            return httpx.Response(200, json=envelope({}))
        return httpx.Response(404, json=envelope({}, code=404))

    def run_chain(self, code, *, base="https://www.workbuddy.cn", task_table=None,
                  claims=None, real_chat=None):
        self.tasks_table = task_table if task_table is not None else self.tasks_table
        self.claims = claims or {}
        transport = httpx.MockTransport(self.transport)

        def make_client(**kwargs):
            kwargs["transport"] = transport
            return self.real(**kwargs)

        ctx = growth_chains.Context(base=base, token="tok", uid="u1", domain="workbuddy.cn",
                                    nickname="tester", headers={"X-User-Id": "u1"}, lock_key="acct")
        patches = [patch.object(growth_tasks.httpx, "Client", make_client),
                   patch.object(growth_events.httpx, "Client", make_client)]
        if real_chat is not None:
            patches.append(patch.object(growth_events, "desktop_chat", side_effect=real_chat))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return growth_chains.run(code, ctx)


class BehaviorChainTests(ChainHarness):
    def setUp(self):
        super().setUp()
        # 全部 runner 的节奏间隔在测试中不真实等待。
        self.enterContext(patch.object(growth_events, "REPORT_GAP_S", 0))
        self.enterContext(patch.object(growth_chains, "POLL_ATTEMPTS", 1))
        self.enterContext(patch.object(growth_chains, "POLL_GAP_S", 0))

    def test_rich_meow_posts_six_event_desktop_chain(self):
        result = self.run_chain("RichMeow_Chat")
        self.assertEqual(result["outcome"], "pending")
        reports = [post for post in self.posts if post["path"] == "/v2/report"]
        self.assertEqual(len(reports), 1)
        events = reports[0]["body"]
        codes = [event["eventCode"] for event in events]
        self.assertEqual(codes, ["agent_task_created", "chat_message_send", "chat_request_send",
                                 "chat_message_response", "chat_message_status", "chat_request_response"])
        for event in events:
            self.assertEqual(event["extName"], "workbuddy-desktop")
            self.assertEqual(event["userId"], "u1")
        # machineId 稳定：同一 uid 两次派生一致（面板幂等口径）。
        self.assertEqual(events[0]["machineId"], growth_events.derive_id("u1", "machine"))

    def test_business_field_wins_over_fingerprint(self):
        seen = {}

        def capture(base, token, uid, nickname="", domain="", events=()):
            seen.update(events[0])
            return None

        with patch.object(growth_events, "report_desktop", capture):
            growth_chains.run_rich_meow(growth_chains.Context(base="b", token="t", uid="u1"), None)
        self.assertEqual(seen["conversationId"].startswith("wb2api-rm-"), True)

    def test_chat_5_reports_only_the_gap(self):
        result = self.run_chain("chat_5")
        self.assertEqual(result["outcome"], "pending")
        reports = [post for post in self.posts if post["path"] == "/v2/report"]
        self.assertEqual(len(reports), 2)      # 3/5 → 补 2 条
        self.assertEqual(reports[0]["body"][0]["eventCode"], "chat_request_send")
        self.assertEqual(reports[0]["body"][0]["userId"], "u1")
        event = reports[0]["body"][0]
        self.assertEqual(event["ideVersion"], "5.9.3")
        self.assertEqual(event["sdk_version"], "5.9.3")
        self.assertEqual(event["platform"], "windows")
        self.assertEqual(event["chat_session_uuid"], event["conversationId"])
        self.assertEqual(event["title"], "对话")
        self.assertEqual(event["temperature"], 0.7)
        self.assertEqual(event["maxRetries"], 2)
        self.assertEqual(event["cpuCores"], 24)
        self.assertIn("WorkBuddyDesktop/5.9.3", reports[0]["headers"]["user-agent"])

    def test_library_read_uses_web_shape_on_account_domain(self):
        result = self.run_chain("Library_read")
        self.assertEqual(result["outcome"], "pending")
        report = [post for post in self.posts if post["path"] == "/v2/report"][0]
        self.assertEqual(report["host"], "www.workbuddy.cn")
        event = report["body"][0]
        self.assertEqual(event["eventCode"], "web_element_click")
        self.assertEqual(event["elementId"], "library_doc_intro_click")
        self.assertEqual(event["machineId"], growth_events.derive_id("u1", "webmachine"))

    def test_desktop_report_falls_back_to_cli_domain(self):
        result = self.run_chain("RichMeow_Chat")
        fallback = [post for post in self.posts
                    if post["path"] == "/v2/report" and post["host"] == "copilot.tencent.com"]
        # 账号域 200 时不产生兜底请求。
        self.assertEqual(fallback, [])
        # 账号域 404 时兜底到 CLI 域。
        self.run_chain("RichMeow_Chat")
        original_transport = self.transport

        def reject_account_domain(request):
            if request.url.host == "www.workbuddy.cn" and request.url.path == "/v2/report":
                return httpx.Response(404)
            return original_transport(request)

        self.transport = reject_account_domain
        result = self.run_chain("RichMeow_Chat")
        self.assertEqual(result["outcome"], "pending")
        fallback = [post for post in self.posts
                    if post["path"] == "/v2/report" and post["host"] == "copilot.tencent.com"]
        self.assertGreaterEqual(len(fallback), 1)


class OrchestrationTests(ChainHarness):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(growth_chains, "POLL_ATTEMPTS", 1))
        self.enterContext(patch.object(growth_chains, "POLL_GAP_S", 0))

    def test_claimed_task_is_skipped_without_requests(self):
        self.tasks_table = [raw_task("RichMeow_Chat", accept="claimed")]
        result = self.run_chain("RichMeow_Chat")
        self.assertTrue(result["skipped"])
        self.assertEqual(result.get("outcome"), "already_claimed")
        self.assertEqual([post for post in self.posts if post["path"] == "/v2/report"], [])

    def test_unknown_task_reports_missing(self):
        self.tasks_table = []
        result = self.run_chain("RichMeow_Chat")
        self.assertTrue(result["skipped"])
        self.assertEqual(result.get("outcome"), "skipped")
        self.assertIn("没有此任务", result["message"])

    def test_skill_gate_never_calls_runner_or_paid_chat(self):
        code = "skill_1"
        for name, fields in (
                ("locked", {"locked": True, "current": 1}),
                ("claimed", {"accept_status": "claimed", "current": 1}),
                ("unknown lock", {"locked": None}),
                ("unknown state", {"accept_status": "unavailable", "current": 1}),
                ("unknown target", {"target": 0}),
                ("missing count", {"current": None}),
                ("negative count", {"current": -1}),
                ("boolean count", {"current": False}),
                ("oversized count", {"current": 2**31}),
                ("partial progress", {"current": 1, "progress": {"target": 1}}),
                ("invalid progress", {"current": 1, "progress": {"current": "1", "target": 0}}),
                ("status ahead", {"accept_status": "completed", "current": 0}),
                ("ready", {"current": 1, "accept_status": "not_accepted"})):
            runner = Mock(wraps=growth_chains.run_skill_1)
            with (self.subTest(name=name), patch.dict(growth_chains.RUNNERS, {code: runner}),
                  patch.object(growth_chains, "_real_chat", side_effect=AssertionError("unexpected paid chat")) as chat):
                self.posts.clear()
                result = self.run_chain(code, task_table=[{**raw_task(code), **fields}])
                runner.assert_not_called()
                chat.assert_not_called()
                writes = [p["path"] for p in self.posts if p["method"] == "POST"]
                self.assertEqual(writes, [f"/activity/growth/tasks/{code}/claim"] if name == "ready" else [])
                self.assertEqual(bool(result.get("claimed")), name == "ready")

    def test_post_action_claim_uses_new_state(self):
        code = "automation_1"
        for locked, already in ((True, False), (False, True), (False, False)):
            def change_state(ctx, task):
                self.tasks_table = [raw_task(code, current=1, locked=locked)]
                return "测试占位"

            with self.subTest(locked=locked, already=already), patch.dict(
                    growth_chains.RUNNERS, {code: change_state}):
                self.posts.clear()
                result = self.run_chain(code, task_table=[raw_task(code)],
                                        claims={code: {"already_claimed": already, "credit": 100}})
                writes = [p["path"] for p in self.posts if p["method"] == "POST"]
                self.assertEqual(writes, [] if locked else [f"/activity/growth/tasks/{code}/claim"])
                self.assertEqual(bool(result.get("claimed")), not locked and not already)

    def test_outcome_requires_comparable_observations(self):
        code = "skill_1"
        for current, target, expected in ((2, 4, "progressed"), (1, 4, "pending"), (0, 4, "pending"),
                                          (2, 2, "pending"), (None, 4, "pending"), (None, None, "pending")):
            def no_activity(ctx, task):
                self.tasks_table = [] if target is None else [raw_task(code, current=current, target=target)]
                return "untrusted provider text"

            runner = Mock(side_effect=no_activity)
            with self.subTest(current=current, target=target), patch.dict(growth_chains.RUNNERS, {code: runner}):
                self.posts.clear()
                result = self.run_chain(code, task_table=[raw_task(code, current=1, target=4)])
                runner.assert_called_once()
                self.assertEqual(result.get("outcome"), expected)
                self.assertEqual(result["ok"], expected == "progressed")
                self.assertEqual(result["before"], {"current": 1, "target": 4})
                self.assertEqual(result["after"], None if current is None else {"current": current, "target": target})
                self.assertNotIn("untrusted", str(result))
                self.assertFalse(any(p["method"] == "POST" for p in self.posts))

    def test_read_error_after_runner_is_not_replayed_or_published(self):
        code = "skill_1"
        ctx = growth_chains.Context(base="local", token="fixture", uid="fixture")
        before = growth_tasks._parse_task(raw_task(code))
        runner = Mock(return_value="no work")
        for error in (httpx.ReadTimeout("private text"), growth_tasks.Failure("http", 503, message="private text")):
            with self.subTest(error=type(error)), patch.dict(growth_chains.RUNNERS, {code: runner}), patch.object(
                    growth_chains, "_read_task", side_effect=[before, error]) as read_task:
                runner.reset_mock()
                result = growth_chains.run(code, ctx)
                runner.assert_called_once()
                self.assertEqual(read_task.call_count, 2)
                self.assertFalse(result["ok"])
                self.assertEqual(result["outcome"], "pending")
                self.assertIsNone(result["after"])
                self.assertNotIn("private text", str(result))

    def test_claim_requires_a_trustworthy_receipt(self):
        code = "skill_1"
        for receipt, expected in ((None, "pending"), ({}, "pending"), ({"already_claimed": False}, "pending"),
                                  ({"already_claimed": "false", "credit": 4}, "pending"),
                                  ({"credit": True}, "pending"), ({"credit": 4, "energy": -1}, "pending"),
                                  ({"credit": 0, "energy": 0}, "claimed"), ({"energy": 2}, "claimed"),
                                  ({"already_claimed": True}, "already_claimed")):
            with self.subTest(receipt=receipt):
                self.posts.clear()
                result = self.run_chain(code, task_table=[raw_task(code, current=1)], claims={code: receipt})
                self.assertEqual(result.get("outcome"), expected)
                self.assertEqual(bool(result.get("claimed")), expected == "claimed")
                self.assertEqual(result["ok"], expected != "pending")
                self.assertEqual(len([p for p in self.posts if p["method"] == "POST"]), 1)

    def test_restriction_after_runner_preserves_code_without_upstream_text(self):
        code = "skill_1"
        ctx = growth_chains.Context(base="local", token="fixture", uid="fixture")
        runner = Mock()
        error = growth_tasks.Failure("business", 200, 11140, "private restriction text")
        with patch.dict(growth_chains.RUNNERS, {code: runner}), patch.object(
                growth_chains, "_read_task", side_effect=[growth_tasks._parse_task(raw_task(code)), error]):
            with self.assertRaises(growth_tasks.Failure) as raised:
                growth_chains.run(code, ctx)
        runner.assert_called_once()
        self.assertEqual(raised.exception.details["code"], 11140)
        self.assertNotIn("private restriction text", str(raised.exception))

    def test_official_restriction_on_report_never_uses_fallback(self):
        transport = self.transport

        def deny(request):
            response = transport(request)
            if request.method == "POST":
                return httpx.Response(403, json=envelope({}, code=11140))
            return response

        self.transport = deny
        with self.assertRaises(growth_tasks.Failure) as error:
            self.run_chain("RichMeow_Chat")
        self.assertEqual(error.exception.details["code"], 11140)
        self.assertEqual(len([p for p in self.posts if p["method"] == "POST"]), 1)

    def test_claimable_task_uses_web_claim(self):
        self.tasks_table = [raw_task("automation_1", current=1, target=1)]
        result = self.run_chain("automation_1")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result.get("claimed"))
        self.assertIn("已自动领奖 +100c +5e", result["message"])
        claims = [post for post in self.posts if post["path"].endswith("/automation_1/claim")]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]["headers"]["x-client-platform"], "web")

    def test_missing_upstream_progress_reports_failure(self):
        self.tasks_table = [raw_task("automation_1", current=0, target=0)]
        result = self.run_chain("automation_1")
        self.assertFalse(result["ok"])
        self.assertIn("上游任务进度数据缺失", result["message"])
    def test_busy_account_is_skipped(self):
        self.assertTrue(growth_chains.try_lock("acct"))
        try:
            result = self.run_chain("RichMeow_Chat")
            self.assertTrue(result["skipped"])
            self.assertIn("正在执行", result["message"])
        finally:
            growth_chains.unlock("acct")

    def test_real_chat_request_id_shape(self):
        # SERVER_ID_RE 是 requestId 的硬校验（自造 id 不计数，须为服务端 id）。
        self.assertFalse(growth_events.SERVER_ID_RE.match("wb2api-conv-x"))
        self.assertTrue(growth_events.SERVER_ID_RE.match("cmb-" + "a" * 32))
        self.assertTrue(growth_events.SERVER_ID_RE.match("a" * 32))


class NamedExpertTests(ChainHarness):
    def exercise(self, code, expert):
        reports, seen = [], {}

        def real_chat(_ctx, expert_id="", model=growth_chains.DEFAULT_CHAT_MODEL):
            seen["expert_id"] = expert_id
            return "wb2api-conv-x", "cmb-" + "a" * 32

        # Same-name market entries must never replace the task-specific expert id.
        wrong = {"expert_id": "ex_wrong", "display_name_zh": expert["display_name_zh"]}
        ctx = growth_chains.Context(base="https://www.workbuddy.cn", token="tok", uid="u1")
        with patch.object(growth_events, "market_expert_list", return_value=[wrong]), \
                patch.object(growth_chains, "_real_chat", side_effect=real_chat), \
                patch.object(growth_chains, "_report_desktop",
                             side_effect=lambda _ctx, events: reports.append(events)):
            message = growth_chains.RUNNERS[code](ctx, raw_task(code))
        return message, reports, seen

    def test_cloud_expert_tasks_keep_their_verified_ids(self):
        for code, expert in growth_chains.NAMED_EXPERT_TASKS.items():
            with self.subTest(code=code):
                message, reports, seen = self.exercise(code, expert)
                self.assertEqual(seen["expert_id"], expert["expert_id"])
                self.assertEqual(growth_tasks.GROUPS[code], "chat")
                self.assertIn(expert["display_name_zh"], message)
                summoned = next(event for report in reports for event in report
                                if event["eventCode"] == "expert_summoned")
                actual = next(event for report in reports for event in report
                              if event["eventCode"] == "expert_actual_use")
                self.assertEqual(summoned["id"], expert["expert_id"])
                self.assertEqual(actual["id"], expert["expert_id"])
                self.assertEqual(actual["name"], expert["display_name_zh"])
                self.assertEqual(actual["version"], expert["version"])
                self.assertEqual(actual["type"], expert["categories"][0])
                self.assertEqual(actual["mode"], "craft")

    def test_lighthouse_keeps_its_local_event_shape(self):
        expert = {"expert_id": growth_chains.LIGHTHOUSE_EXPERT_ID,
                  "display_name_zh": "腾讯轻量云专家"}
        _message, reports, seen = self.exercise("Expert_lighthouse", expert)
        self.assertEqual(seen["expert_id"], growth_chains.LIGHTHOUSE_EXPERT_ID)
        actual = next(event for report in reports for event in report
                      if event["eventCode"] == "expert_actual_use")
        self.assertEqual(actual["mode"], "LOCAL")
        self.assertEqual(actual["type"], "")
        self.assertEqual(actual["cost"], 0)




class MiniProgramTests(ChainHarness):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(growth_chains, "POLL_ATTEMPTS", 1))
        self.enterContext(patch.object(growth_chains, "POLL_GAP_S", 0))
        self.enterContext(patch.object(growth_chains, "MP_CHAT_GAP_S", 0))
        self.enterContext(patch.object(growth_chains, "ACCEPT_VERIFY_GAP_S", 0))

    def mp_tasks(self):
        return [raw_task("Sequential_Tasks_1", current=0, target=1, accept="not_accepted")]

    def test_sequential_1_accepts_and_reports_mp_chat(self):
        self.tasks_table = self.mp_tasks()
        result = self.run_chain("Sequential_Tasks_1")
        self.assertEqual(result["outcome"], "pending")
        accept = [post for post in self.posts if post["path"] == growth_tasks.ACCEPT_PATH]
        self.assertEqual(accept[-1]["headers"]["x-client-platform"], growth_tasks.MP_PLATFORM)
        report = [post for post in self.posts if post["path"] == "/v2/report"][-1]
        self.assertEqual(report["host"], "www.codebuddy.cn")     # mp 指纹走 CodeBuddy CN 域
        self.assertEqual(report["headers"]["x-client-platform"], "mp-weixin")
        event = report["body"][0]
        self.assertEqual(event["eventCode"], "chat_request_send")
        self.assertEqual(event["platform"], "mini_program")

    def test_accept_reread_is_authoritative(self):
        code = "Sequential_Tasks_1"
        transport = self.transport
        for name, rows in (
                ("missing", []),
                ("locked", [raw_task(code, current=1, locked=True)]),
                ("claimed", [raw_task(code, current=1, accept="claimed")]),
                ("unknown target", [raw_task(code, current=1, target=0)]),
                ("unknown count", [raw_task(code, current=False)]),
                ("unknown status", [raw_task(code, current=1, accept="unavailable")]),
                ("completed only", [raw_task(code, accept="completed")]),
                ("ready", [raw_task(code, current=1, accept="not_accepted")])):
            def change_on_accept(request):
                response = transport(request)
                if request.url.path == growth_tasks.ACCEPT_PATH:
                    self.tasks_table = rows
                return response

            with self.subTest(name=name), patch.object(self, "transport", change_on_accept), patch.object(
                    growth_chains, "_report_mp", side_effect=AssertionError("unexpected report")):
                self.posts.clear()
                result = self.run_chain(code, task_table=self.mp_tasks())
                writes = [(p["path"], p["headers"]["x-client-platform"]) for p in self.posts if p["method"] == "POST"]
                expected = [(growth_tasks.ACCEPT_PATH, growth_tasks.MP_PLATFORM)]
                if name == "ready":
                    expected.append((f"/activity/growth/tasks/{code}/claim", growth_tasks.MP_PLATFORM))
                self.assertEqual(writes, expected)
                self.assertEqual(bool(result.get("claimed")), name == "ready")

    def test_mp_runner_claims_only_against_the_latest_target(self):
        code = "Sequential_Tasks_1"
        for target in (1, 2):
            def update_progress(ctx, events):
                self.tasks_table = [raw_task(code, current=1, target=target)]

            with (self.subTest(target=target), patch.object(growth_chains, "_mini_chat_event", return_value={}),
                  patch.object(growth_chains, "_report_mp", side_effect=update_progress) as provider):
                self.posts.clear()
                result = self.run_chain(code, task_table=[raw_task(code)])
                provider.assert_called_once()
                writes = [p["path"] for p in self.posts if p["method"] == "POST"]
                self.assertEqual(writes, [f"/activity/growth/tasks/{code}/claim"] if target == 1 else [])
                self.assertEqual(bool(result.get("claimed")), target == 1)

    def test_missing_mp_task_does_not_claim_web_progress(self):
        code = "Sequential_Tasks_1"
        transport = self.transport

        def web_only(request):
            response = transport(request)
            if request.method == "GET" and request.headers["x-client-platform"] == growth_tasks.MP_PLATFORM:
                return httpx.Response(200, json=envelope({"tasks": []}))
            return response

        self.transport = web_only
        self.run_chain(code, task_table=[raw_task(code, current=1)])
        self.assertEqual([p["path"] for p in self.posts if p["method"] == "POST"], [])

    def test_web_account_restriction_precedes_mp_claim(self):
        code = "Sequential_Tasks_1"
        transport = self.transport

        def restricted(request):
            if request.method == "GET" and request.headers["x-client-platform"] == growth_tasks.WEB_PLATFORM:
                return httpx.Response(403, json=envelope({}, code=11140))
            return transport(request)

        self.transport = restricted
        with self.assertRaises(growth_tasks.Failure) as error:
            self.run_chain(code, task_table=[raw_task(code, current=1)])
        self.assertEqual(error.exception.details["code"], 11140)
        self.assertEqual(self.posts, [])

    def test_accept_not_registered_waits_for_next_round(self):
        self.tasks_table = self.mp_tasks()
        original = self.transport

        def stale_accept(request):
            response = original(request)
            if request.url.path == growth_tasks.ACCEPT_PATH:
                # accept 永不落账：回读仍为 not_accepted。
                self.tasks_table = [raw_task("Sequential_Tasks_1", current=0, target=1, accept="not_accepted")]
            return response

        self.transport = stale_accept
        result = self.run_chain("Sequential_Tasks_1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "pending")
        self.assertIn("accept 未登记生效", result["message"])
        self.assertEqual([post for post in self.posts if post["path"] == "/v2/report"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
