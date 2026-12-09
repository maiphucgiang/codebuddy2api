#!/usr/bin/env python3
"""Test Chat SSE boundaries with in-memory data and MockTransport."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Allow direct execution.

import gzip
import json
import unittest
from unittest.mock import patch

import httpx

from app import upstream_io
from app.upstream_io import ChatSSEAccumulator, UpstreamResponseError


def event(delta=None, finish=None, **fields):
    return {"choices": [{"delta": {} if delta is None else delta,
                         "finish_reason": finish}], **fields}


def feed(tracker, *chunks, done=True):
    for chunk in chunks:
        tracker.feed_line("data:" + json.dumps(chunk, ensure_ascii=False))
    if done:
        tracker.feed_line("data: [DONE]")
    return tracker.result()


class AccumulatorTests(unittest.TestCase):
    def test_empty_terminal_choices_fail_with_both_collection_modes(self):
        for collect in (True, False):
            for finish in (None, "stop", "tool_calls", "length"):
                for delta in ({}, {"role": "assistant"}, {"content": ""},
                              {"reasoning_content": ""}, {"refusal": ""},
                              {"tool_calls": []}, {"tool_calls": [{}]},
                              {"tool_calls": [{"index": 0, "type": "function"}]}):
                    with self.subTest(collect=collect, finish=finish, delta=delta):
                        with self.assertRaises(UpstreamResponseError) as caught:
                            feed(ChatSSEAccumulator(collect=collect), event(delta, finish))
                        self.assertEqual(caught.exception.status, 502)
                        self.assertEqual(json.loads(caught.exception.raw)["error"]["code"], "empty_response")

    def test_empty_objects_and_usage_only_are_not_output(self):
        for chunks in ((), ({},), ({"choices": []},), ({"choices": None},),
                       ({"choices": [], "usage": {"total_tokens": 1}},),
                       (event(finish="stop"), {"usage": {"total_tokens": 1}})):
            with self.subTest(chunks=chunks):
                with self.assertRaises((httpx.RemoteProtocolError, UpstreamResponseError)):
                    feed(ChatSSEAccumulator(), *chunks)

    def test_finish_without_done_still_requires_output(self):
        with self.assertRaises(UpstreamResponseError):
            feed(ChatSSEAccumulator(), event(finish="stop"), done=False)

    def test_normal_sse_and_usage_trailer(self):
        tracker = ChatSSEAccumulator()
        for line in (": keepalive", "event: message", "", "id: synthetic"):
            tracker.feed_line(line)
        usage = {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3,
                 "completion_tokens_details": {"reasoning_tokens": 1}}
        result = feed(tracker, event({"role": "assistant"}, model="synthetic"),
                      event({"content": "你好"}), event({"content": "世界"}, "stop"),
                      {"choices": [], "usage": usage})
        self.assertEqual(result["content"], "你好世界")
        self.assertEqual(result["model"], "synthetic")
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(result["usage"], usage)
        self.assertIsNone(result["reasoning_content"])
        self.assertIsNone(result["tool_calls"])

    def test_finish_with_content_without_done_remains_valid(self):
        for collect in (True, False):
            with self.subTest(collect=collect):
                tracker = ChatSSEAccumulator(collect=collect)
                result = feed(tracker, event({"content": "ok"}, "stop"), done=False)
                self.assertEqual(result["content"], "ok" if collect else "")
                self.assertFalse(tracker.done)

    def test_done_with_content_without_finish_remains_valid(self):
        result = feed(ChatSSEAccumulator(), event({"content": "ok"}))
        self.assertEqual(result["content"], "ok")
        self.assertIsNone(result["finish_reason"])

    def test_reasoning_only_is_valid(self):
        for collect in (True, False):
            with self.subTest(collect=collect):
                tracker = ChatSSEAccumulator(collect=collect)
                result = feed(tracker, event({"reasoning_content": "思考"}),
                              event({"reasoning_content": "完毕"}, "stop"))
                self.assertEqual(result["content"], "")
                self.assertEqual(result["reasoning_content"], "思考完毕" if collect else None)
                self.assertTrue(tracker.saw_output)

    def test_tool_only_is_valid_and_arguments_are_collected_conditionally(self):
        for collect in (True, False):
            with self.subTest(collect=collect):
                tracker = ChatSSEAccumulator(collect=collect)
                result = feed(tracker,
                              event({"tool_calls": [{"index": 0, "id": "call-1", "function": {
                                  "name": "synthetic_tool", "arguments": "{"}}]}),
                              event({"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]}),
                              event(finish="tool_calls"))
                self.assertTrue(tracker.saw_output)
                self.assertEqual(result["content"], "")
                self.assertEqual(result["tool_calls"], [{"id": "call-1", "type": "function",
                                 "function": {"name": "synthetic_tool",
                                              "arguments": "{}" if collect else ""}}])

    def test_tool_metadata_completeness_remains_callers_responsibility(self):
        result = feed(ChatSSEAccumulator(), event({"tool_calls": [{
            "function": {"arguments": "{"}}]}, "tool_calls"))
        self.assertEqual(result["tool_calls"][0]["function"]["arguments"], "{")
        self.assertIsNone(result["tool_calls"][0]["id"])

    def test_collect_false_does_not_buffer_text(self):
        tracker = ChatSSEAccumulator(collect=False)
        feed(tracker, event({"content": "body", "reasoning_content": "reason",
                             "refusal": "rejection"}, "stop"))
        self.assertTrue(tracker.saw_output)
        self.assertEqual((tracker.content, tracker.reasoning, tracker.refusal), ([], [], []))

    def test_eof_without_any_completion_marker_is_always_error(self):
        for collect in (True, False):
            for chunks in ((), ({},), (event({"content": "partial"}),),
                           (event({"reasoning_content": "partial"}),),
                           (event({"refusal": "partial"}),),
                           (event({"tool_calls": [{"id": "partial"}]}),)):
                with self.subTest(collect=collect, chunks=chunks):
                    with self.assertRaisesRegex(httpx.RemoteProtocolError, "completion marker"):
                        feed(ChatSSEAccumulator(collect=collect), *chunks, done=False)

    def test_lines_after_done_are_ignored(self):
        tracker = ChatSSEAccumulator()
        result = feed(tracker, event({"content": "ok"}, "stop"))
        tracker.feed_line("data: not-json")
        self.assertEqual(tracker.result(), result)

    def test_invalid_json_and_top_level_objects_are_protocol_errors(self):
        for raw in ("", "not-json", "null", "[]", "true", "1", '"text"'):
            with self.subTest(raw=raw):
                with self.assertRaises(httpx.RemoteProtocolError):
                    ChatSSEAccumulator().feed_line("data: " + raw)

    def test_malformed_field_types_are_controlled_protocol_errors(self):
        invalid = [True, False, 0, 1, "", "bad", [], [1]]
        chunks = [{"choices": None}, {"choices": {}}, {"model": {}},
                  {"choices": [{"delta": None, "finish_reason": "stop"}]}]
        chunks += [{key: value} for key in ("choices", "usage", "model")
                  for value in invalid
                  if not isinstance(value, {"choices": list, "usage": dict, "model": str}[key])]
        chunks += [{"choices": [value]} for value in [None, *invalid]]
        chunks += [event(value, "stop") for value in invalid]
        chunks += [event({key: value}, "stop") for key in ("content", "reasoning_content", "refusal")
                   for value in (False, 0, [], {})]
        chunks += [event({"tool_calls": value}, "stop") for value in (None, False, 0, "", {})]
        chunks += [event({"tool_calls": [value]}, "stop") for value in [None, *invalid]]
        chunks += [event({"tool_calls": [{"function": value}]}, "stop") for value in [None, *invalid]]
        chunks += [event({"tool_calls": [{"index": value}]}, "stop")
                   for value in (None, True, -1, "0", 0.5, [])]
        chunks += [event({"tool_calls": [{"id": value}]}, "stop") for value in (False, 0, [], {})]
        chunks += [event({"tool_calls": [{"function": {key: value}}]}, "stop")
                   for key in ("name", "arguments") for value in (False, 0, [], {})]
        chunks += [event({"content": "ok"}, value) for value in (False, 0, [], {})]
        for collect in (True, False):
            for chunk in chunks:
                with self.subTest(collect=collect, chunk=chunk):
                    with self.assertRaises(httpx.RemoteProtocolError):
                        feed(ChatSSEAccumulator(collect=collect), chunk)

    def test_malformed_usage_nested_fields_are_protocol_errors(self):
        usages = [{key: value} for key in ("prompt_tokens_details", "completion_tokens_details")
                  for value in (False, 0, "", "bad", [], [1], {"reasoning_tokens": "bad"})]
        usages += [{key: value} for key in ("prompt_tokens", "completion_tokens", "total_tokens",
                                           "input_tokens", "output_tokens", "cache_read_input_tokens",
                                           "cache_creation_input_tokens")
                   for value in (None, True, -1, 1.5, "1", [], {})]
        for collect in (True, False):
            for usage in usages:
                with self.subTest(collect=collect, usage=usage):
                    with self.assertRaises(httpx.RemoteProtocolError):
                        feed(ChatSSEAccumulator(collect=collect), event({"content": "ok"}, "stop"),
                             {"usage": usage, "choices": []})

    def test_error_events_preserve_payload_and_never_succeed(self):
        for error in ({"message": "synthetic rejection"}, {}, [], "failure", "", False, 0):
            for collect in (True, False):
                with self.subTest(error=error, collect=collect):
                    with self.assertRaises(UpstreamResponseError) as caught:
                        feed(ChatSSEAccumulator(collect=collect), event({"content": "partial"}),
                             {"error": error})
                    self.assertEqual(caught.exception.status, 502)
                    self.assertEqual(json.loads(caught.exception.raw), {"error": error})

    def test_null_error_and_optional_fields_remain_compatible(self):
        result = feed(ChatSSEAccumulator(), {"error": None, "choices": [], "usage": None},
                      event({"content": None, "reasoning_content": None, "refusal": None}),
                      event({"content": "ok"}, "stop"))
        self.assertEqual(result["content"], "ok")

    def test_explicit_rejection_without_text_is_structured_error(self):
        for finish in ("content_filter", "refusal"):
            for collect in (True, False):
                for done in (True, False):
                    with self.subTest(finish=finish, collect=collect, done=done):
                        with self.assertRaises(UpstreamResponseError) as caught:
                            feed(ChatSSEAccumulator(collect=collect), event(finish=finish), done=done)
                        self.assertEqual(caught.exception.status, 502)
                        self.assertEqual(json.loads(caught.exception.raw)["error"]["code"], finish)

    def test_refusal_text_and_content_filter_text_are_preserved(self):
        for finish in ("stop", "content_filter", "refusal"):
            for collect in (True, False):
                with self.subTest(finish=finish, collect=collect):
                    result = feed(ChatSSEAccumulator(collect=collect), event({"refusal": "不能"}),
                                  event({"refusal": "协助"}, finish))
                    self.assertEqual(result["refusal"], "不能协助" if collect else None)
                    self.assertEqual(result["finish_reason"], finish)
        result = feed(ChatSSEAccumulator(), event({"content": "合法拒绝文本"}, "content_filter"))
        self.assertEqual(result["content"], "合法拒绝文本")
        self.assertEqual(result["finish_reason"], "content_filter")


def tool(call_id=None, name=None, arguments=None, **fields):
    function = {key: value for key, value in (("name", name), ("arguments", arguments)) if value is not None}
    return {**fields, **({"id": call_id} if call_id is not None else {}), "function": function}


def snapshot(**message):
    return {"choices": [{"message": {"role": "assistant", **message}}]}


class CollectedMessageTests(unittest.TestCase):
    def test_role_delta_does_not_hide_complete_message(self):
        fields = {"content": "答", "reasoning_content": "想", "refusal": "拒",
                  "tool_calls": [tool("c1", "lookup", "{}", type="function")]}
        frame = snapshot(**fields)
        frame["choices"][0].update(delta={"role": "assistant"}, finish_reason="length")
        result = feed(ChatSSEAccumulator(), event({"content": ""}), frame, {"usage": {"total_tokens": 7}})
        self.assertEqual({key: result[key] for key in fields}, fields)
        self.assertEqual((result["finish_reason"], result["usage"]), ("length", {"total_tokens": 7}))

    def test_snapshot_adds_only_missing_utf8_bytes_per_field(self):
        first = event({"content": "答", "refusal": "拒", "tool_calls": [tool("call_", "查", "{", index=3)]})
        full = snapshot(content="答案", refusal="拒", reasoning_content="想",
                        tool_calls=[tool("call_a", "查询", "{}", index=3)])
        size = len("答案拒想call_a查询{}".encode())
        tracker = ChatSSEAccumulator(max_collect_bytes=size)
        result = feed(tracker, first, full, full)
        self.assertEqual(tracker.collected_bytes, size)
        self.assertEqual(result["content"], "答案")
        self.assertEqual(result["tool_calls"], [tool("call_a", "查询", "{}", type="function")])
        with self.assertRaises(UpstreamResponseError) as caught:
            feed(ChatSSEAccumulator(max_collect_bytes=size - 1), first, full)
        self.assertIn(b"response_too_large", caught.exception.raw)

    def test_repeated_id_and_name_are_charged_only_once(self):
        entries = [tool("调用", "查", "{", index=0), tool("调用", "查", "}", index=0)]
        chunks = [event({"tool_calls": [entry]}) for entry in entries]
        size = len("调用查{}".encode())
        acc = ChatSSEAccumulator(max_collect_bytes=size)
        self.assertEqual(feed(acc, *chunks)["tool_calls"], [tool("调用", "查", "{}", type="function")])
        self.assertEqual(acc.collected_bytes, size)
        with self.assertRaises(UpstreamResponseError):
            feed(ChatSSEAccumulator(max_collect_bytes=size - 1), *chunks)

    def test_interleaved_indexless_ids_keep_order_and_arguments(self):
        a, b = tool("a", "first", "{"), tool("b", "second", "{")
        for frames in (([a, b],), ([a], [b])):
            with self.subTest(frames=frames):
                chunks = [event({"tool_calls": items}) for items in frames]
                result = feed(ChatSSEAccumulator(), *chunks, event({"tool_calls": [
                    tool("b", arguments='"b":2}'), tool("a", arguments='"a":1}')]}))
                self.assertEqual(result["tool_calls"], [tool("a", "first", '{"a":1}', type="function"),
                                                       tool("b", "second", '{"b":2}', type="function")])

    def test_indexed_fragments_then_stable_references(self):
        items = [tool("call_", "syn", index=4), tool("abc", "thetic", "{", index=4),
                 tool("call_abc", arguments='"x"', index=4), tool("call_abc", arguments=":"),
                 tool(arguments="1}")]
        result = feed(ChatSSEAccumulator(), *(event({"tool_calls": [item]}) for item in items))
        self.assertEqual(result["tool_calls"], [tool("call_abc", "synthetic", '{"x":1}', type="function")])

    def test_ambiguous_ownership_and_contradictory_snapshots_fail(self):
        a = tool("a", "lookup", "{", index=0)
        b = tool("b", "lookup", "{", index=1)
        first = event({"tool_calls": [a, b]})
        for tail, code in (
            (event({"tool_calls": [tool(arguments="}")]}), "invalid_tool_identity"),
            (event({"tool_calls": [tool("b", index=0)]}), "invalid_tool_identity"),
            (event({"tool_calls": [tool("a", index=2)]}), "invalid_tool_identity"),
            (snapshot(tool_calls=[a]), "invalid_tool_identity"),
            (snapshot(tool_calls=[a, tool("b", "other", "{}", index=1)]), "invalid_tool_identity"),
            (snapshot(tool_calls=[a, tool("b", "lookup", "[]", index=1)]), "invalid_tool_arguments"),
        ):
            with self.subTest(tail=tail):
                with self.assertRaises(upstream_io.SSEFormatError) as caught:
                    feed(ChatSSEAccumulator(), first, tail)
                self.assertEqual(caught.exception.code, code)

    def test_snapshot_matches_original_slots_before_updating_any_id(self):
        first = event({"tool_calls": [tool("call_", "look", "{", index=3)]})
        complete = tool("call_a", "lookup", "{}", type="function")
        result = feed(ChatSSEAccumulator(), first, snapshot(tool_calls=[complete]))
        self.assertEqual(result["tool_calls"], [complete])
        with self.assertRaises(httpx.RemoteProtocolError):
            feed(ChatSSEAccumulator(), first, snapshot(tool_calls=[complete, {**complete, "id": "call_b"}]))
        with self.assertRaises(httpx.RemoteProtocolError):
            feed(ChatSSEAccumulator(), snapshot(tool_calls=[complete]),
                 snapshot(tool_calls=[{**complete, "id": "call_ab", "index": 0}]))

    def test_stable_reference_and_snapshot_reject_later_identity_changes(self):
        first = tool("piece", "look", "{", index=0)
        for reference in (event({"tool_calls": [tool("piece")]}), snapshot(tool_calls=[first])):
            for changed in (tool("changed", index=0), tool(name="up", index=0)):
                with self.subTest(reference=reference, changed=changed):
                    with self.assertRaises(upstream_io.SSEFormatError) as caught:
                        feed(ChatSSEAccumulator(), event({"tool_calls": [first]}),
                             reference, event({"tool_calls": [changed]}))
                    self.assertEqual(caught.exception.code, "invalid_tool_identity")

    def test_id_collision_before_arguments_is_not_an_indexed_fragment(self):
        first = event({"tool_calls": [tool("call_a", "first", index=0), tool("call_b", "second", index=1)]})
        with self.assertRaises(httpx.RemoteProtocolError):
            feed(ChatSSEAccumulator(), first, event({"tool_calls": [tool("call_b", arguments="{}", index=0)]}))

    def test_snapshot_filter_text_is_checked_once(self):
        refusal = "抱歉，系统检测到您当前输入的信息存在敏感内容，我无法响应您的请求，请检查后重新输入"
        acc = ChatSSEAccumulator()
        feed(acc, event({"refusal": refusal[:8]}), snapshot(refusal=refusal))
        self.assertTrue(acc.filter_detector.retry_safe)

    def test_collected_slot_limit_applies_even_without_a_byte_limit(self):
        calls = [tool(str(i), "lookup", "{}") for i in range(upstream_io.MAX_TOOL_CALLS)]
        self.assertEqual(len(feed(ChatSSEAccumulator(), snapshot(tool_calls=calls))["tool_calls"]), len(calls))
        for frame in (snapshot, lambda **fields: event(fields)):
            with self.subTest(frame=frame), self.assertRaises(httpx.RemoteProtocolError):
                feed(ChatSSEAccumulator(), frame(tool_calls=calls + [tool("extra", "lookup", "{}")]))

    def test_snapshot_must_preserve_every_populated_field(self):
        missing = object()
        for key in ("content", "reasoning_content", "refusal"):
            for value in (missing, None, "", "changed"):
                fields = {} if value is missing else {key: value}
                with self.subTest(key=key, value=value):
                    with self.assertRaises(upstream_io.SSEFormatError) as caught:
                        feed(ChatSSEAccumulator(), event({key: "old"}), snapshot(**fields))
                    self.assertEqual(caught.exception.code, "invalid_sse")
        for key in ("tool_calls", "id", "name", "arguments"):
            for value in (missing, None, [] if key == "tool_calls" else ""):
                call = tool("a", "lookup", "{}", index=0)
                first = event({"tool_calls": [call]})
                fields = {"tool_calls": [tool("a", "lookup", "{}", index=0)]}
                row = fields["tool_calls"][0]
                target = fields if key == "tool_calls" else row if key == "id" else row["function"]
                if value is missing:
                    del target[key]
                else:
                    target[key] = value
                with self.subTest(key=key, value=value):
                    with self.assertRaises(upstream_io.SSEFormatError) as caught:
                        feed(ChatSSEAccumulator(), first, snapshot(**fields))
                    expected = "invalid_tool_arguments" if key == "arguments" else "invalid_tool_identity"
                    self.assertEqual(caught.exception.code, expected)

    def test_new_identity_clues_cannot_claim_an_unrelated_slot(self):
        first = tool("a", "lookup", "{")
        for frames in (([first, tool("a", arguments="}")],),
                       ([first], [tool(arguments="}", index=4)]),
                       ([tool(name="lookup", arguments="{", index=4)], [tool("a", arguments="}")])):
            with self.subTest(frames=frames):
                with self.assertRaises(upstream_io.SSEFormatError) as caught:
                    feed(ChatSSEAccumulator(), *(event({"tool_calls": rows}) for rows in frames))
                self.assertEqual(caught.exception.code, "invalid_tool_identity")
        common = event({"tool_calls": [tool("prefix", "f", index=0), tool("prefix", "g", index=1)]})
        tails = event({"tool_calls": [tool("A", arguments="{}", index=0), tool("B", arguments="{}", index=1)]})
        self.assertEqual([t["id"] for t in feed(ChatSSEAccumulator(), common, tails)["tool_calls"]],
                         ["prefixA", "prefixB"])

    def test_indexed_snapshot_can_resolve_only_a_unique_unsealed_prefix(self):
        first = event({"tool_calls": [tool("prefix", "look", "{")]})
        complete = tool("prefixA", "lookup", "{}", index=4)
        result = feed(ChatSSEAccumulator(), first, snapshot(tool_calls=[complete]))
        self.assertEqual(result["tool_calls"], [tool("prefixA", "lookup", "{}", type="function")])
        for tail in ((snapshot(tool_calls=[complete, {**complete, "id": "prefixB", "index": 5}]),),
                     (event({"tool_calls": [tool("prefix")]}), snapshot(tool_calls=[complete]))):
            with self.subTest(tail=tail):
                with self.assertRaises(upstream_io.SSEFormatError) as caught:
                    feed(ChatSSEAccumulator(), first, *tail)
                self.assertEqual(caught.exception.code, "invalid_tool_identity")
        overlapping = event({"tool_calls": [tool("pre", "look", "{"), tool("prefix", "look", "{")]})
        with self.assertRaises(upstream_io.SSEFormatError) as caught:
            feed(ChatSSEAccumulator(), overlapping, snapshot(tool_calls=[complete]))
        self.assertEqual(caught.exception.code, "invalid_tool_identity")

    def test_name_references_only_charge_new_utf8_bytes(self):
        for name, declared in (("查", "查"), ("看", "看看")):
            with self.subTest(declared=declared):
                size = len(("a" + declared + "{}").encode())
                acc = ChatSSEAccumulator(max_collect_bytes=size, declared_names=[declared])
                first = event({"tool_calls": [tool("a", name, "{", index=0)]})
                tail = event({"tool_calls": [tool(name=name, arguments="}", index=0)]})
                self.assertEqual(feed(acc, first, tail)["tool_calls"], [tool("a", declared, "{}", type="function")])
                self.assertEqual(acc.collected_bytes, size)

    def test_text_and_nested_history_never_become_tool_calls(self):
        fields = {"content": json.dumps(tool("sample", "lookup", "{}")),
                  "messages": [{"role": "assistant", "tool_calls": [tool("nested", "lookup", "{}")]}]}
        result = feed(ChatSSEAccumulator(), snapshot(**fields))
        self.assertEqual(result["content"], fields["content"])
        self.assertIsNone(result["tool_calls"])


class OutputBudgetTests(unittest.TestCase):
    """Test collection budgets and bounded error-body reads."""

    def test_collect_budget_aborts_oversized_aggregation(self):
        acc = ChatSSEAccumulator(max_collect_bytes=10)  # The second eight-byte chunk exceeds the budget.
        acc.feed_line('data: {"choices":[{"index":0,"delta":{"content":"12345678"}}]}')
        with self.assertRaises(UpstreamResponseError) as caught:
            acc.feed_line('data: {"choices":[{"index":0,"delta":{"content":"12345678"}}]}')
        self.assertEqual(caught.exception.status, 502)
        self.assertIn(b"response_too_large", caught.exception.raw)
        # Within-budget output remains valid.
        acc = ChatSSEAccumulator(max_collect_bytes=1024)
        acc.feed_line('data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}')
        acc.feed_line("data: [DONE]")
        self.assertEqual(acc.result()["content"], "ok")

    def test_error_body_read_is_bounded(self):
        import asyncio

        class BigError:
            async def aiter_bytes(self):
                for _ in range(8):
                    yield b"x" * 1024 * 1024

        raw = asyncio.run(upstream_io.read_bounded_error(BigError(), limit=1024))
        self.assertEqual(len(raw), 1024)


class BoundedErrorReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_filling_the_limit_never_pulls_another_chunk_and_closes_response(self):
        for chunks in ((b"abcdefgh",), (b"abcd", b"efgh"), (b"abcd", b"efgh-tail")):
            with self.subTest(chunks=chunks):
                class CappedStream(httpx.AsyncByteStream):
                    closed = False

                    async def __aiter__(self):
                        for chunk in chunks:
                            yield chunk
                        raise AssertionError("reader waited for data after reaching its budget")

                    async def aclose(self):
                        self.closed = True

                stream = CappedStream()
                transport = httpx.MockTransport(lambda request: httpx.Response(500, stream=stream))
                async with httpx.AsyncClient(transport=transport) as client:
                    async with client.stream("POST", "https://synthetic.invalid") as response:
                        raw = await upstream_io.read_bounded_error(response, limit=8)
                        self.assertEqual(raw, b"abcdefgh")
                    self.assertTrue(stream.closed)

    async def test_short_error_body_is_preserved(self):
        response = httpx.Response(400, content=b"short")
        self.assertEqual(await upstream_io.read_bounded_error(response, limit=8), b"short")

    async def test_zero_budget_does_not_open_the_iterator(self):
        class NoRead:
            def aiter_bytes(self):
                raise AssertionError("zero budget must not read upstream")

        self.assertEqual(await upstream_io.read_bounded_error(NoRead(), limit=0), b"")



class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_or_malformed_stream_never_replays_post(self):
        raw_cases = [b"", b"data: {}\n\ndata: [DONE]\n\n",
                     b'data: {"error": {"message": "synthetic rejection"}}\n\n',
                     b'data: {"choices": [1]}\n\n',
                     ("data: " + json.dumps(event(finish="stop")) + "\n\ndata: [DONE]\n\n").encode()]
        real_client = httpx.AsyncClient
        for collect in (True, False):
            for raw in raw_cases:
                with self.subTest(collect=collect, raw=raw):
                    requests = []

                    def handler(request):
                        requests.append(request)
                        return httpx.Response(200, content=raw)

                    transport = httpx.MockTransport(handler)
                    with patch.object(upstream_io.httpx, "AsyncClient",
                                      side_effect=lambda **kw: real_client(transport=transport, **kw)):
                        with self.assertRaises((httpx.RemoteProtocolError, UpstreamResponseError)):
                            async with upstream_io.open_backend_stream("https://synthetic.invalid", {}, {}) as response:
                                tracker = ChatSSEAccumulator(collect=collect)
                                async for line in response.aiter_lines():
                                    tracker.feed_line(line)
                                    if tracker.done:
                                        break
                                tracker.result()
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(requests[0].method, "POST")

    async def test_body_not_accepted_is_replayed_on_a_fresh_connection(self):
        """Retry connection failures once before any request body is accepted."""
        real_client = httpx.AsyncClient
        for error_type in (httpx.ConnectError, httpx.ConnectTimeout):
            with self.subTest(error=error_type.__name__):
                attempts = []

                def handler(request):
                    attempts.append(request)
                    if len(attempts) == 1:
                        raise error_type("synthetic failure before the body was accepted")
                    return httpx.Response(200, content=b"data: [DONE]\n\n")

                transport = httpx.MockTransport(handler)
                with patch.object(upstream_io.httpx, "AsyncClient",
                                  side_effect=lambda **kw: real_client(transport=transport, **kw)):
                    async with upstream_io.open_backend_stream("https://synthetic.invalid", {}, {}) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(await response.aread(), b"data: [DONE]\n\n")
                self.assertEqual(len(attempts), 2, "只允许重放一次")
                self.assertEqual([request.method for request in attempts], ["POST", "POST"])

    async def test_write_timeout_is_not_replayed_without_the_opt_in(self):
        """Do not replay incomplete writes by default because accepted bytes may be processed."""
        real_client = httpx.AsyncClient
        for error_type in upstream_io.WRITE_TIMEOUT:
            with self.subTest(error=error_type.__name__):
                attempts = []

                def handler(request):
                    attempts.append(request)
                    raise error_type("synthetic write timeout")

                transport = httpx.MockTransport(handler)
                with patch.object(upstream_io.httpx, "AsyncClient",
                                  side_effect=lambda **kw: real_client(transport=transport, **kw)):
                    with self.assertRaises(error_type):
                        async with upstream_io.open_backend_stream("https://synthetic.invalid", {}, {}) as response:
                            await response.aread()
                self.assertEqual(len(attempts), 1, "默认必须一次都不重放")

    async def test_write_timeout_is_replayed_only_when_opted_in(self):
        """Allow explicit write-timeout replay with acknowledged billing ambiguity."""
        real_client = httpx.AsyncClient
        for error_type in upstream_io.WRITE_TIMEOUT:
            with self.subTest(error=error_type.__name__):
                attempts = []

                def handler(request):
                    attempts.append(request)
                    if len(attempts) == 1:
                        raise error_type("synthetic write timeout")
                    return httpx.Response(200, content=b"data: [DONE]\n\n")

                transport = httpx.MockTransport(handler)
                with patch.object(upstream_io.httpx, "AsyncClient",
                                  side_effect=lambda **kw: real_client(transport=transport, **kw)):
                    async with upstream_io.open_backend_stream(
                            "https://synthetic.invalid", {}, {}, retry_write_timeout=True) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(await response.aread(), b"data: [DONE]\n\n")
                self.assertEqual(len(attempts), 2, "只允许重放一次")
                self.assertEqual([request.method for request in attempts], ["POST", "POST"])

    async def test_ambiguous_transport_failures_never_replay_post(self):
        """Propagate ambiguous post-send failures without automatic replay."""
        real_client = httpx.AsyncClient
        for error_type in (httpx.ReadError, httpx.ReadTimeout, httpx.WriteError,
                           httpx.RemoteProtocolError):
            with self.subTest(error=error_type.__name__):
                attempts = []

                def handler(request):
                    attempts.append(request)
                    raise error_type("synthetic failure after the body was sent")

                transport = httpx.MockTransport(handler)
                with patch.object(upstream_io.httpx, "AsyncClient",
                                  side_effect=lambda **kw: real_client(transport=transport, **kw)):
                    with self.assertRaises(error_type):
                        async with upstream_io.open_backend_stream("https://synthetic.invalid", {}, {}) as response:
                            await response.aread()
                self.assertEqual(len(attempts), 1, "歧义请求不得重放 POST")

    def test_sync_profile_body_uses_gzip(self):
        body = {"messages": [{"role": "user", "content": "你好"}]}
        headers = {"X-Domain": "www.codebuddy.cn", "X-IDE-Type": "CLI"}

        def handler(request):
            self.assertEqual(request.headers["Content-Encoding"], "gzip")
            self.assertEqual(json.loads(gzip.decompress(request.content)), body)
            return httpx.Response(200, content=b"data: [DONE]\n\n")

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with upstream_io.open_backend_stream_sync(client, "https://synthetic.invalid/v2/chat/completions", headers, body) as (response, _):
                self.assertEqual(response.status_code, 200)

    def test_non_chat_json_keeps_the_original_transport_contract(self):
        body = {"query": "synthetic", "type": "text2text"}
        headers = {"X-Domain": "www.codebuddy.cn", "X-IDE-Type": "CLI"}

        def handler(request):
            self.assertNotIn("Content-Encoding", request.headers)
            self.assertNotEqual(request.headers.get("Accept-Encoding"), "identity")
            self.assertEqual(json.loads(request.content), body)
            return httpx.Response(200, json={"code": 0, "data": {}})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with upstream_io.open_backend_stream_sync(
                    client, "https://synthetic.invalid/agenttool/v1/search", headers, body) as (response, _):
                self.assertEqual(response.status_code, 200)

    async def test_gzip_contract_and_retry_body_are_stable(self):
        real_client = httpx.AsyncClient
        profiles = {
            "cn-cli": {"X-Domain": "www.codebuddy.cn", "X-IDE-Type": "CLI"},
            "cn-work": {"X-Domain": "www.workbuddy.cn", "X-IDE-Type": "WorkBuddy"},
            "intl-cli": {"X-Domain": "www.codebuddy.ai", "X-IDE-Type": "CLI"},
            "intl-work": {"X-Domain": "www.workbuddy.ai", "X-IDE-Type": "WorkBuddy"},
        }
        large = {"messages": [{"role": "user", "content": "x" * 1400}]}
        small = {"messages": [{"role": "user", "content": "small"}]}
        cases = (("cn-cli", small, True), ("intl-cli", small, True),
                 ("intl-work", small, True), ("cn-work", small, False),
                 ("cn-work", large, True), (None, large, False))
        for profile, body, expected_gzip in cases:
            with self.subTest(profile=profile, compressed=expected_gzip):
                attempts = []

                def handler(request):
                    attempts.append(request)
                    if len(attempts) == 1:
                        raise httpx.ConnectError("synthetic retry")
                    return httpx.Response(200, content=b"data: [DONE]\n\n")

                transport = httpx.MockTransport(handler)
                with patch.object(upstream_io.httpx, "AsyncClient",
                                  side_effect=lambda **kw: real_client(transport=transport, **kw)):
                    async with upstream_io.open_backend_stream(
                            "https://synthetic.invalid/v2/chat/completions", profiles.get(profile, {}), body) as response:
                        await response.aread()
                self.assertEqual(len(attempts), 2)
                self.assertEqual(attempts[0].content, attempts[1].content)
                for request in attempts:
                    self.assertEqual(request.headers["Accept-Encoding"], "identity")
                    self.assertEqual("content-encoding" in request.headers, expected_gzip)
                    raw = gzip.decompress(request.content) if expected_gzip else request.content
                    self.assertEqual(json.loads(raw), body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
