"""Exercise Hy4 markup through the public routes with synthetic upstream SSE."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import converter
from app.audit_store import AuditStore
from app.observability import AuditMiddleware
from tests import test_region_routing as routing
from tests import test_server_tools as web_tools


HY4 = "hy4flash-free"
PUBLIC = "fixture-alias"
OTHER = "fixture-model"
CLOSERS = "</parameter>\n</invoke>\n</function_results>"
USAGE = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
TOOL = {"type": "function", "function": {"name": "inspect_value", "parameters": {
    "type": "object", "required": ["label"], "properties": {
        "label": {"type": "string"}, "options": {"type": "object"}, "items": {"type": "array"},
        "enabled": {"type": "boolean"}, "count": {"type": "integer"}, "ambiguous": {},
    }}}}
NATIVE = {"id": "call_fixture", "type": "function", "function": {
    "name": "inspect_value", "arguments": '{"label":"native"}'}}


def call(name, fields, suffix="opensource"):
    pairs = "".join(f"<arg_key:{suffix}>{key}</arg_key:{suffix}>"
                    f"<arg_value:{suffix}>{value}</arg_value:{suffix}>" for key, value in fields)
    return f"<tool_call:{suffix}>{name}{pairs}</tool_call:{suffix}>"


def block(*calls, suffix="opensource"):
    return f"<tool_calls:{suffix}>" + "\n".join(calls) + f"</tool_calls:{suffix}>"


BLOCK = block(call("inspect_value", [("label", "true")]))


def completion(content, finish="stop", **delta):
    # Split tags across SSE frames; the response model deliberately differs from the routed one.
    first = len(content) // 3
    parts = (content[:first], content[first:2 * first], content[2 * first:])
    frames = [{"choices": [{"delta": {"content": part}, "finish_reason": None}]} for part in parts]
    frames.append({"model": "fixture-wire-label", "choices": [{"delta": delta, "finish_reason": finish}],
                   "usage": USAGE})
    return web_tools.sse(frames)


class Hy4RouteTests(unittest.TestCase):
    def setUp(self):
        self.fx = web_tools.ServerToolEndpointTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.fx.configure(profiles=("cn-cli",), tables={"cn-cli": [routing.model(HY4), routing.model(OTHER)]})
        self.enterContext(patch.dict(converter.CONFIG, model_route_aliases={PUBLIC: HY4}, tool_call_max_retry=0))
        self.enterContext(patch.object(converter, "_log"))

    def post(self, content, *, finish="stop", delta=None, model=PUBLIC, routed=HY4,
             endpoint="chat/completions", stream=False, continuation=None, **fields):
        self.fx.chat_requests.clear()
        self.fx.chat_rounds = [completion(content, finish, **(delta or {}))]
        if continuation is not None:
            self.fx.chat_rounds.append(completion(continuation))
        body = self.fx.payload(endpoint, model, stream=stream)
        response = self.fx.client.post("/v1/" + endpoint, json={**body, **fields})
        self.assertEqual([routing.request_json(req)["model"] for req in self.fx.chat_requests],
                         [routed] * (1 if continuation is None else 2))
        return response

    def choice(self, content, **kwargs):
        response = self.post(content, **kwargs)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["usage"], USAGE)
        return response.json()["choices"][0]

    def test_both_edges_preserve_answer_and_native_call(self):
        answer = "\n  fixture answer  \r\n\r\nsecond line  "
        text = CLOSERS.replace("\n", "\r\n") + "\r\n" + answer + "\r\n</mm:think>"
        for finish, delta in (("stop", {}), ("tool_calls", {"tool_calls": [NATIVE]})):
            with self.subTest(finish=finish):
                choice = self.choice(text, finish=finish, delta=delta, tools=[TOOL])
                self.assertEqual(choice["message"], {"role": "assistant", "content": answer, **delta})
                self.assertEqual(choice["finish_reason"], finish)

    def test_leading_bare_closers_and_one_separator(self):
        answer = "合成正文。\n\n第二段  "
        for prefix in (CLOSERS + "\n\n", "</parameter>\n", "</invoke>\n\n", "</function_results>\n",
                       "</invoke>\n</function_results>\n", "</function_results>\r\n</parameter>\r\n\r\n",
                       "</invoke>\n</parameter>\n</function_results>\n"):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.choice(prefix + answer)["message"]["content"], answer)
        self.assertEqual(self.choice(CLOSERS + "\n\n\n" + answer)["message"]["content"], "\n" + answer)

    def test_attached_orphan_keeps_answer_and_native_calls(self):
        for answer, tag in (("合成答复。", "</mm:think>"), ("fixture answer", "</think>"), ("合成答复", "</think>")):
            for finish, delta in (("stop", {}), ("tool_calls", {"tool_calls": [NATIVE]})):
                with self.subTest(answer=answer, finish=finish):
                    choice = self.choice(answer + tag, finish=finish, delta=delta, tools=[TOOL])
                    self.assertEqual(choice["message"], {"role": "assistant", "content": answer, **delta})
                    self.assertEqual(choice["finish_reason"], finish)

    def test_terminal_orphan_accepts_prose_punctuation_spaces_and_colons(self):
        for answer in ("记录完成）", "任务完成 ✅", "保留空白 \t", "见 https://example.org/status",
                       "完成时间 10:30", "状态：就绪", "Status:", "上一行：\n下一行",
                       "```text\nExample: done\n```\n记录完成）"):
            with self.subTest(answer=answer):
                self.assertEqual(self.choice(answer + "</mm:think> \r\n")["message"]["content"], answer)
        answer = "首段\r\n\r\n  记录完成）  \r\n"
        self.assertEqual(self.choice(answer + "\r\n</think>")["message"]["content"], answer)

    def test_same_line_reasoning_preserves_answer_bytes(self):
        for tag, answer in (("think", "中文答案"), ("mm:think", "  带缩进的答案  "),
                            ("think:opensource", "答案。\r\n\r\n下一段  "), ("think:6124c78e", "another answer")):
            with self.subTest(tag=tag):
                text = f"<{tag}>fixture plan</{tag}>" + answer
                self.assertEqual(self.choice(text)["message"], {"role": "assistant", "reasoning_content": "fixture plan",
                                                                "content": answer})

    def test_tool_block_attached_to_a_sentence(self):
        suffix = "6124c78e"
        markup = block(call("inspect_value", [("label", "fixture")], suffix), suffix=suffix)
        for answer in ("合成的说明。", "Previous paragraph.\n\n  Ready."):
            with self.subTest(answer=answer):
                choice = self.choice(answer + markup, tools=[TOOL])
                self.assertEqual(choice["finish_reason"], "tool_calls")
                self.assertEqual(choice["message"]["content"], answer)
                calls = choice["message"]["tool_calls"]
                self.assertEqual([c["function"] for c in calls],
                                 [{"name": "inspect_value", "arguments": '{"label":"fixture"}'}])

    def test_attached_examples_and_nonleading_closers_remain_literal(self):
        for tail in ("</mm:think>", BLOCK):
            for prefix in ("    缩进示例。", "上一行\n\t缩进示例。", "> 引用。", "说明中的“引文。", 'literal "answer.',
                           "示例：模拟答复。", "Example:\nSample.", "markup <code>example.", "inline `example.", "```xml\nexample."):
                with self.subTest(prefix=prefix, tail=tail[:12]):
                    self.assertEqual(self.choice(prefix + tail, tools=[TOOL])["message"],
                                     {"role": "assistant", "content": prefix + tail})
        for text in ("正文\n" + CLOSERS + "\n下一段", "> </invoke>\n> </parameter>\n引用", "`</invoke>`\n说明",
                     '{"example":"<think>plan</think>答案"}', "`<think>plan</think>答案`",
                     "<think:one>plan</think:other>答案"):
            with self.subTest(text=text):
                self.assertEqual(self.choice(text)["message"]["content"], text)

    def test_leading_reasoning_preserves_native_fields_and_answer_bytes(self):
        answer = "\n  actual answer  \n\nlast line\t"
        for tag in ("think", "mm:think", "think:opensource", "think:6124c78e"):
            text = f"<{tag}>\r\nfixture reasoning\r\n</{tag}>\r\n" + answer
            for delta in ({}, {"reasoning_content": "fixture reasoning", "refusal": "fixture refusal"},
                          {"reasoning_content": "authoritative field"}):
                with self.subTest(tag=tag, delta=delta):
                    choice = self.choice(text, delta=delta)
                    self.assertEqual(choice["message"], {"role": "assistant", "content": answer,
                                                         "reasoning_content": "fixture reasoning", **delta})
                    self.assertEqual(choice["finish_reason"], "stop")
        message = self.choice("<think:opensource>only reasoning</think:opensource>")["message"]
        self.assertEqual(message, {"role": "assistant", "content": None, "reasoning_content": "only reasoning"})

    def test_orphan_only_errors_unless_there_is_a_valid_output_or_terminal(self):
        for text in (CLOSERS, "</invoke>", "</parameter>\n</function_results>", "</think>", CLOSERS + "\n\n</mm:think>\n"):
            with self.subTest(text=text):
                response = self.post(text)
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()["error"]["code"], "empty_response")
        blank = self.post(CLOSERS, delta={"reasoning_content": "  ", "refusal": "\t"})
        self.assertEqual(blank.status_code, 502, blank.text)
        self.assertEqual(blank.json()["error"]["code"], "empty_response")
        for delta, finish in (({"reasoning_content": "native thought"}, "stop"),
                              ({"refusal": "native refusal"}, "refusal"), ({}, "length"), ({}, "content_filter")):
            with self.subTest(finish=finish):
                choice = self.choice("</think>", finish=finish, delta=delta)
                self.assertEqual(choice["finish_reason"], finish)
                self.assertEqual(choice["message"], {"role": "assistant", "content": None, **delta})

    def test_local_empty_response_audits_upstream_usage_once(self):
        store = AuditStore(self.fx.root / "hy4-audit.sqlite3")
        self.addCleanup(store.close)
        self.fx.client = self.enterContext(TestClient(AuditMiddleware(converter.app, store)))
        with patch.object(converter, "observe_usage", wraps=converter.observe_usage) as observed:
            response = self.post(CLOSERS)
            self.assertEqual(response.status_code, 502, response.text)
            self.assertEqual(response.json()["error"]["code"], "empty_response")
            row = self.fx.only_record(store)
            self.assertEqual((row["status_code"], row["total_tokens"]), (502, 10))
            observed.assert_called_once_with(USAGE)
            observed.reset_mock()
            self.choice("合成的正常回复。")
            observed.assert_called_once_with(USAGE)
            observed.reset_mock()
            with patch.dict(USAGE, clear=True):
                missing = self.post(CLOSERS)
            self.assertEqual(missing.status_code, 502, missing.text)
            observed.assert_not_called()
        self.assertCountEqual([(r["status_code"], r["total_tokens"]) for r in store.list_records()["items"]],
                              [(502, 10), (200, 10), (502, None)])

    def test_recovered_calls_honor_choice_argument_types_and_order(self):
        suffix = "6124c78e"
        fields = [("label", '  {"keep":true}  '), ("options", '{"depth":2}'), ("count", "7"),
                  ("enabled", "false"), ("items", '["a",null]')]
        calls = block(call("inspect_value", fields, suffix), call("inspect_value", [("label", "null")], suffix),
                      suffix=suffix)
        prefix = "  retained text  \n\n"
        text = "<think:6124c78e>plan</think:6124c78e>\n" + prefix + calls + "\r\n"
        choice = self.choice(text, tools=[TOOL], tool_choice={"type": "function", "function": {"name": "inspect_value"}})
        self.assertEqual(choice["finish_reason"], "tool_calls")
        message = choice["message"]
        self.assertEqual((message["content"], message["reasoning_content"]), (prefix, "plan"))
        restored = message["tool_calls"]
        self.assertEqual(len({item["id"] for item in restored if item["id"]}), 2)
        self.assertEqual([(item["type"], item["function"]["name"]) for item in restored],
                         [("function", "inspect_value")] * 2)
        self.assertEqual([json.loads(item["function"]["arguments"]) for item in restored], [
            {"label": fields[0][1], "options": {"depth": 2}, "count": 7, "enabled": False, "items": ["a", None]},
            {"label": "null"}])

    def test_tool_block_and_trailing_orphan_are_independent(self):
        text = BLOCK + "\n</think>"
        choice = self.choice(text, tools=[TOOL])
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertIsNone(choice["message"]["content"])
        self.assertEqual([json.loads(c["function"]["arguments"]) for c in choice["message"]["tool_calls"]],
                         [{"label": "true"}])
        native = self.choice(text, delta={"tool_calls": [NATIVE]}, finish="tool_calls", tools=[TOOL])
        self.assertEqual(native["message"], {"role": "assistant", "content": BLOCK, "tool_calls": [NATIVE]})

    def test_structured_arguments_keep_json_precision_and_escapes(self):
        raw = r'{"amount":0.1234567890123456789,"escape":"\ud800"}'
        text = block(call("inspect_value", [("label", "true"), ("options", raw)]))
        choice = self.choice(text, tools=[TOOL])
        args = choice["message"]["tool_calls"][0]["function"]["arguments"]
        self.assertIn(raw, args)
        self.assertEqual(json.loads(args)["label"], "true")

    def test_recovered_arguments_must_match_the_nested_declaration(self):
        options = {"type": "object", "required": ["enabled"], "additionalProperties": False, "properties": {
            "enabled": {"type": "boolean"}, "amount": {"type": "number"}, "text": {"type": "string"},
            "rows": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
            "counts": {"type": "object", "additionalProperties": {"type": "integer"}},
        }}
        tool = {"type": "function", "function": {"name": "inspect_value", "parameters": {
            "type": "object", "properties": {"options": options}, "required": ["options"],
            "additionalProperties": {"type": "string"}}}}
        for raw in ('{"enabled":"false"}', '{"enabled":0}', '{"rows":[]}', '{"enabled":true,"extra":0}',
                    '{"enabled":false,"rows":[[1,true]]}', '{"enabled":true,"rows":[1]}',
                    '{"enabled":true,"amount":false}', '{"enabled":true,"counts":{"x":true}}'):
            with self.subTest(raw=raw):
                markup = block(call("inspect_value", [("options", raw)]))
                self.assertEqual(self.choice(markup, tools=[tool])["message"], {"role": "assistant", "content": markup})

        valid = (r'{"enabled":false,"rows":[[1],[]],"counts":{"x":2},'
                 r'"amount":0.1234567890123456789,"text":"\ud800"}')
        markup = block(call("inspect_value", [("options", valid), ("note", "true")]))
        choice = self.choice(markup, tools=[tool])
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["tool_calls"][0]["function"]["arguments"],
                         '{"options":' + valid + ',"note":"true"}')

    def test_unchecked_root_and_property_constraints_keep_the_block_literal(self):
        field = {"type": "integer"}
        for root_rules, declaration in (({"minProperties": 2}, field), ({"oneOf": [{"required": ["other"]}]}, field),
                                        ({}, {**field, "minimum": 2}), ({}, {**field, "enum": [2]}),
                                        ({}, {**field, "const": True}), ({}, {**field, "$ref": "#/$defs/value"}),
                                        ({}, {"type": "string", "minLength": 3})):
            with self.subTest(root=root_rules, field=declaration):
                tool = {"type": "function", "function": {"name": "inspect_value", "parameters": {
                    "type": "object", "properties": {"value": declaration}, **root_rules}}}
                markup = block(call("inspect_value", [("value", "1")]))
                self.assertEqual(self.choice(markup, tools=[tool])["message"], {"role": "assistant", "content": markup})

    def test_dsml_still_recovers_after_leading_fragment(self):
        dsml = ('<|DSML| calls><|DSML| invoke name="inspect_value"><|DSML| parameter name="label" string="true">'
                '42</|DSML| parameter></|DSML| invoke></|DSML| calls>')
        choice = self.choice(CLOSERS + "\n" + dsml, tools=[TOOL])
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertIsNone(choice["message"]["content"])
        self.assertEqual(choice["message"]["tool_calls"][0]["function"],
                         {"name": "inspect_value", "arguments": '{"label":"42"}'})

    def test_recovery_precedes_hosted_tool_loop(self):
        text = block(call("WebSearch", [("query", "fixture query")]))
        response = self.post(text, tools=[{"type": "web_search"}], tool_choice={"type": "web_search"},
                             continuation=CLOSERS + "\nfixture result\n</think>")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([routing.request_json(req)["query"] for req in self.fx.tool_requests], ["fixture query"])
        second = routing.request_json(self.fx.chat_requests[1])["messages"]
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-1]["tool_call_id"], second[-2]["tool_calls"][0]["id"])
        self.assertEqual(response.json()["choices"][0]["message"], {"role": "assistant", "content": "fixture result"})
        self.assertEqual(response.json()["usage"]["total_tokens"], 2 * USAGE["total_tokens"])

    def configure_failover(self):
        self.fx.add_account("second", "cn-cli")
        self.fx.allowed_profiles.add("second")
        self.fx.configure(profiles=("cn-cli", "second"), tables={"cn-cli": [routing.model(HY4), routing.model(OTHER)]})
        self.enterContext(patch.dict(converter.CONFIG, failover_max=1, max_inflight_per_account=1))

    def test_dispatched_recovered_search_does_not_replay_on_another_account(self):
        self.configure_failover()
        store = AuditStore(self.fx.root / "hy4-audit.sqlite3")
        self.addCleanup(store.close)
        client = self.enterContext(TestClient(AuditMiddleware(converter.app, store)))
        query = "fixture query"
        search = completion(block(call("WebSearch", [("query", query)])))
        error = {"error": {"code": "busy", "message": "fixture continuation failure"}}
        self.fx.chat_rounds = [search, httpx.Response(503, json=error, headers={"Retry-After": "17"}),
                               search, completion("replayed")]
        payload = self.fx.payload(selected_model=PUBLIC)
        response = client.post("/v1/chat/completions", json={**payload, "web_search_options": {}})
        self.assertEqual((len(self.fx.chat_requests), [routing.request_json(r)["query"] for r in self.fx.tool_requests]),
                         (2, [query]))
        self.assertEqual((response.status_code, response.json(), response.headers.get("Retry-After")), (503, error, "17"))
        record = self.fx.only_record(store)
        self.assertEqual((record["status_code"], record["total_tokens"], record["error_code"]),
                         (503, USAGE["total_tokens"], "busy"))
        attempts = [a for a in record["attempts"] if a["stage"] == "server_tool"]
        self.assertEqual([(a["model"], a["outcome"]) for a in attempts], [("web-search", "success")])
        self.assertEqual(self.fx.held(), {})

    def test_dispatched_recovered_fetch_blocks_model_failover_across_native_rounds(self):
        groups = {HY4: [{"upstream_id": HY4}, {"upstream_id": OTHER}]}
        tools = [{"type": "web_search"}, {"type": "web_fetch_20250910"}]
        self.fx.chat_rounds = [completion(block(call("WebFetch", [("url", web_tools.URL)]))),
                               web_tools.tool_call_round("WebSearch", {"query": "native query"}), 503]
        payload = {**self.fx.payload(selected_model=PUBLIC), "tools": tools}
        with patch.dict(converter.CONFIG, model_route_groups=groups, failover_max=0):
            response = self.fx.client.post("/v1/chat/completions", json=payload)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual([routing.request_json(r)["model"] for r in self.fx.chat_requests], [HY4] * 3)
        self.assertEqual([r.url.path for r in self.fx.tool_requests], ["/agenttool/v1/webfetch", "/agenttool/v1/search"])
        self.assertEqual(self.fx.held(), {})

    def test_first_round_model_failover_uses_the_replacement_models_markup_rules(self):
        search = block(call("WebSearch", [("query", "fixture query")]))
        for first, next_model in ((OTHER, HY4), (HY4, OTHER)):
            groups = {HY4: [{"upstream_id": first}, {"upstream_id": next_model}]}
            with self.subTest(first=first), patch.dict(converter.CONFIG, model_route_groups=groups, failover_max=0):
                self.fx.chat_requests.clear()
                self.fx.tool_requests.clear()
                self.fx.chat_rounds = [503, completion(search), completion("found")]
                payload = {**self.fx.payload(selected_model=PUBLIC), "web_search_options": {}}
                response = self.fx.client.post("/v1/chat/completions", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                recovered = next_model == HY4
                self.assertEqual([routing.request_json(r)["model"] for r in self.fx.chat_requests],
                                 [OTHER, HY4, HY4] if recovered else [HY4, OTHER])
                self.assertEqual([routing.request_json(r)["query"] for r in self.fx.tool_requests],
                                 ["fixture query"] if recovered else [])
                self.assertEqual(response.json()["choices"][0]["message"]["content"], "found" if recovered else search)

    def test_first_round_failure_still_switches_accounts_with_client_tools(self):
        self.configure_failover()
        self.fx.chat_rounds = [503, completion(BLOCK)]
        payload = self.fx.payload(selected_model=PUBLIC)
        response = self.fx.client.post("/v1/chat/completions", json={**payload, "tools": [TOOL]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["choices"][0]["finish_reason"], "tool_calls")
        self.assertCountEqual([r.headers["x-user-id"] for r in self.fx.chat_requests], ["cn-cli", "second"])
        self.assertEqual(self.fx.tool_requests, [])
        self.assertEqual(self.fx.held(), {})

    def test_undispatched_recovery_does_not_disable_replay_after_a_native_search(self):
        self.configure_failover()
        self.fx.chat_rounds = [completion(block(call("WebSearch", [("query", " ")]))),
                               web_tools.tool_call_round("WebSearch", {"query": "native query"}), 503, completion("ok")]
        payload = self.fx.payload(selected_model=PUBLIC)
        response = self.fx.client.post("/v1/chat/completions", json={**payload, "web_search_options": {}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([routing.request_json(r)["query"] for r in self.fx.tool_requests], ["native query"])
        first, rejected, continuation, replay = self.fx.chat_requests
        self.assertIn("query is required", routing.request_json(rejected)["messages"][-1]["content"])
        self.assertEqual(routing.request_json(continuation)["messages"][-1]["role"], "tool")
        self.assertNotEqual(replay.headers["x-user-id"], first.headers["x-user-id"])
        self.assertEqual(routing.request_json(replay)["messages"], routing.request_json(first)["messages"])
        self.assertEqual(self.fx.held(), {})

    def test_partial_blocks_literals_and_ambiguous_schemas_are_not_calls(self):
        second = call("unknown_tool", [("label", "x")])
        examples = [BLOCK[:-1], BLOCK + " trailing prose", BLOCK.replace("</arg_key:opensource>", "</arg_key:other>"),
                    block(call("inspect_value", [("label", "ok")]), second),
                    *(block(call("inspect_value", fields)) for fields in (
                        [("label", "x"), ("label", "y")], [("unknown", "x")], [("label", "x"), ("ambiguous", "false")],
                        [("label", "x"), ("options", "[1]")], [("label", "x"), ("count", "true")], [("count", "2")],
                        [("label", "x"), ("options", '{"k":1,"k":2}')], [("label", "x"), ("items", "[NaN]")])),
                    '"' + BLOCK + '"', json.dumps({"example": BLOCK}), "`" + BLOCK + "`", "> " + BLOCK,
                    "    " + BLOCK, "example: " + BLOCK, "Example:\n" + BLOCK, "```xml\n" + BLOCK + "\n```",
                    "~~~~xml\n" + BLOCK,
                    "<arg_value:other>\n" + BLOCK, "<tool_call:opensource>\n" + BLOCK,
                    "<think:opensource>\n" + BLOCK, ("<tool_calls:opensource>\n" * 2048) + BLOCK,
                    block(call("inspect_value", [("label", "v" * (256 * 1024))]))]
        for text in examples:
            with self.subTest(sample=text[:80]):
                choice = self.choice(text, tools=[TOOL])
                self.assertEqual(choice["message"], {"role": "assistant", "content": text})
                self.assertEqual(choice["finish_reason"], "stop")

    def test_history_native_calls_tool_choice_and_terminals_do_not_authorize_recovery(self):
        history = [{"role": "assistant", "content": None, "tool_calls": [NATIVE]},
                   {"role": "tool", "tool_call_id": NATIVE["id"], "content": "done"},
                   {"role": "user", "content": "fixture request"}]
        for fields in ({"messages": history}, {"tools": [TOOL], "tool_choice": "none"},
                       {"tools": [TOOL], "delta": {"tool_calls": [NATIVE]}},
                       {"tools": [TOOL], "finish": None}, {"tools": [TOOL], "finish": "length"},
                       {"tools": [TOOL], "finish": "content_filter"}, {"tools": [TOOL], "delta": {"refusal": "declined"}}):
            with self.subTest(fields=fields):
                choice = self.choice(BLOCK, **fields)
                self.assertEqual(choice["message"], {"role": "assistant", "content": BLOCK, **fields.get("delta", {})})
                self.assertEqual(choice["finish_reason"], fields.get("finish") or "stop")

    def test_literals_mismatches_and_ordinary_whitespace_stay_byte_exact(self):
        samples = ("   \n\t", "</invoke> example", CLOSERS + " inline\nmore",
                   "  code\n    </think>", "> </think>", "`</think>`", '"</think>"', '{"tag":"</mm:think>"}',
                   r"\</think>", "- </mm:think>", "1. </think>", '{"example":"literal </think>',
                   "```xml\n</think>\n```", "example\n```xml\n</think>", "Closing tag:\n</think>",
                   "```\n" + CLOSERS + "\n```", "<think>\n    </think>\nindented example",
                   "<think>unfinished", "<think:one>reason\n</think:two>\nanswer", "<think>reason\n</mm:think>",
                   "example: <think>text\n</think>", "> <think:opensource>demo</think:opensource>\nexplanation")
        for text in samples:
            with self.subTest(text=text):
                self.assertEqual(self.choice(text)["message"], {"role": "assistant", "content": text})

    def test_other_models_streams_and_protocols_keep_markup(self):
        text = CLOSERS + "\nanswer\n</think>"
        with patch.dict(converter.CONFIG, model_route_aliases={HY4: OTHER}):
            self.assertEqual(self.choice(text, model=HY4, routed=OTHER)["message"]["content"], text)
        for mode in ("compatible", "realtime"):
            for tools in ([], [TOOL]):
                with self.subTest(mode=mode, tools=bool(tools)), patch.dict(converter.CONFIG, stream_mode=mode):
                    response = self.post(text, stream=True, tools=tools)
                    self.assertEqual(response.status_code, 200, response.text)
                    chunks = web_tools.sse_events(response.text)
                    self.assertEqual("".join(c["delta"].get("content") or "" for frame in chunks
                                             for c in frame["choices"]), text)
        hosted = block(call("WebSearch", [("query", "fixture query")]))
        response = self.post(hosted, stream=True, web_search_options={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(self.fx.tool_requests)
        self.assertEqual("".join(c["delta"].get("content") or "" for frame in web_tools.sse_events(response.text)
                                 for c in frame["choices"]), hosted)
        for endpoint in ("responses", "messages"):
            with self.subTest(endpoint=endpoint):
                response = self.post(text, endpoint=endpoint)
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                parts = result["output"][0]["content"] if endpoint == "responses" else result["content"]
                self.assertEqual("".join(part["text"] for part in parts), text)


if __name__ == "__main__":
    unittest.main()
