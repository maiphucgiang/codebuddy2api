#!/usr/bin/env python3
"""Preserve upstream HTTP errors before streaming starts and report midstream failures in-band."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Allow direct execution.

import asyncio
import json
import unittest
from unittest.mock import patch

import anyio
import httpx
from fastapi.testclient import TestClient

import converter
from app import upstream_io
from app.inbound_limits import ConcurrencyLimitMiddleware

ROUTES = ("/v1/chat/completions", "/v1/responses", "/v1/messages")
TOOLS = [{"type": "function", "function": {"name": "synthetic_tool", "parameters": {"type": "object"}}}]
# Retry pre-send connection failures once; ambiguous post-send failures do not replay by default.
REPLAYABLE = (httpx.ConnectError, httpx.ConnectTimeout)
AMBIGUOUS = (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.WriteError,
             httpx.WriteTimeout)
HTTP_STATUSES = (400, 403, 429, 503)
TERMINALS = ("data: [DONE]", '"response.completed"', '"message_stop"')


def sse_body(text="ok"):
    chunks = [{"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}], "model": "auto"},
              {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "model": "auto",
               "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}]
    return "".join("data: " + json.dumps(c) + "\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"


def decoded_calls(route, stream, response):
    if stream:
        events = [json.loads(line[5:]) for line in response.iter_lines()
                  if line.startswith("data:") and line[5:].strip() != "[DONE]"]
    if route == "/v1/responses":
        body = next(e["response"] for e in events if e["type"] == "response.completed") if stream else response.json()
        return [(item["call_id"], item["name"], json.loads(item["arguments"]))
                for item in body["output"] if item["type"] == "function_call"]
    if route == "/v1/messages":
        if not stream:
            return [(b["id"], b["name"], b["input"]) for b in response.json()["content"] if b["type"] == "tool_use"]
        blocks = {}
        for e in events:
            if e["type"] == "content_block_start" and e["content_block"]["type"] == "tool_use":
                block = e["content_block"]
                blocks[e["index"]] = [block["id"], block["name"], ""]
            elif e["type"] == "content_block_delta" and e["delta"]["type"] == "input_json_delta":
                blocks[e["index"]][2] += e["delta"]["partial_json"]
        return [(call_id, name, json.loads(args)) for _, (call_id, name, args) in sorted(blocks.items())]
    if not stream:
        return [(t["id"], t["function"]["name"], json.loads(t["function"]["arguments"]))
                for t in response.json()["choices"][0]["message"]["tool_calls"]]
    slots = {}
    for e in events:
        for choice in e["choices"]:
            for t in choice["delta"].get("tool_calls", []):
                slot = slots.setdefault(t["index"], ["", "", ""])
                slot[0] += t.get("id") or ""
                slot[1] += t["function"].get("name") or ""
                slot[2] += t["function"].get("arguments") or ""
    return [(call_id, name, json.loads(args)) for _, (call_id, name, args) in sorted(slots.items())]


class StreamStatusTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(converter.CONFIG, {
            "api_key": "", "cred": None, "cred_pool": None, "model_guard": False,
            "max_images": 16, "image_policy": "truncate", "max_request_bytes": 32 * 1024 * 1024,
            "log_body_limit": 65536, "log_path": None, "desensitize": False, "no_compact": False}))
        self.enterContext(patch.object(converter, "_cred_for", return_value=(None, {})))
        self.enterContext(patch.object(converter, "_log"))
        self.enterContext(patch.object(converter, "_note_cred_status"))
        self.requests = []
        self.respond = lambda request: httpx.Response(200, content=sse_body())
        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(self.handle)
        self.enterContext(patch.object(upstream_io.httpx, "AsyncClient",
                                       side_effect=lambda **kw: real_client(transport=transport, **kw)))
        self.client = self.enterContext(TestClient(converter.app))

    def handle(self, request):
        self.requests.append(request)
        return self.respond(request)

    def post(self, route, *, stream, tools=False, model="auto"):
        if route == "/v1/responses":
            payload = {"model": model, "stream": stream, "input": [{"role": "user", "content": "hi"}]}
            if tools:
                payload["tools"] = TOOLS
        elif route == "/v1/messages":
            payload = {"model": model, "max_tokens": 16,
                       "messages": [{"role": "user", "content": "hi"}]}
            if stream is False:
                payload["stream"] = False
            else:
                payload["stream"] = True
            if tools:
                payload["tools"] = [{"name": "synthetic_tool", "input_schema": {"type": "object"}}]
        else:
            payload = {"model": model, "stream": stream, "messages": [{"role": "user", "content": "hi"}]}
            if tools:
                payload["tools"] = TOOLS
        return self.client.post(route, json=payload)

    def test_complete_message_calls_reach_all_aggregate_routes(self):
        expected = [("call_1", "lookup", {"query": "one"}), ("call_2", "count", {"limit": 2})]
        calls = [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                 for call_id, name, args in expected]
        choice = {"message": {"role": "assistant", "tool_calls": calls}, "finish_reason": "tool_calls"}
        wire = "data: " + json.dumps({"choices": [choice]}) + "\n\ndata: [DONE]\n\n"
        self.respond = lambda request: httpx.Response(200, text=wire)
        for route in ROUTES:
            for stream in (False, True):
                with self.subTest(route=route, stream=stream):
                    self.requests.clear()
                    schema = {"type": "object"}
                    body = {"model": "auto", "stream": stream, "messages": [{"role": "user", "content": "hi"}]}
                    if route == "/v1/responses":
                        body["input"] = body.pop("messages")
                        body["tools"] = [{"type": "function", "name": n, "parameters": schema} for _, n, _ in expected]
                    elif route == "/v1/messages":
                        body.update(max_tokens=32, tools=[{"name": n, "input_schema": schema} for _, n, _ in expected])
                    else:
                        body["tools"] = [{"type": "function", "function": {"name": n, "parameters": schema}}
                                         for _, n, _ in expected]
                    response = self.client.post(route, json=body)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(len(self.requests), 1)
                    self.assertEqual(decoded_calls(route, stream, response), expected)

    def test_indexed_identity_and_arguments_can_arrive_in_the_same_fragments(self):
        parts = [("call_", "look", "{"), ("A", "up", '"x":"A"}')]
        choices = [{"delta": {"tool_calls": [{"index": 0, "id": call_id, "function": {
            "name": name, "arguments": args}}]}} for call_id, name, args in parts]
        choices.append({"delta": {}, "finish_reason": "tool_calls"})
        wire = "".join("data: " + json.dumps({"choices": [c]}) + "\n\n" for c in choices) + "data: [DONE]\n\n"
        self.respond = lambda request: httpx.Response(200, text=wire)
        body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}], "tools": [
            {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]}
        response = self.client.post(ROUTES[0], json=body)
        self.assertEqual(response.status_code, 200, response.text)
        choice, = response.json()["choices"]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["tool_calls"], [{"id": "call_A", "type": "function",
                         "function": {"name": "lookup", "arguments": '{"x":"A"}'}}])
        self.assertEqual(len(self.requests), 1)

    def test_aggregate_resolves_repeated_name_from_request_declarations(self):
        for name, names, expected in (("lookup", ["lookup"], "lookup"), ("ha", ["haha"], "haha"),
                                      ("ha", ["ha", "haha"], None)):
            with self.subTest(names=names):
                self.requests.clear()
                first = {"index": 0, "id": "a", "function": {"name": name, "arguments": "{"}}
                last = {"index": 0, "function": {"name": name, "arguments": "}"}}
                choices = [{"delta": {"tool_calls": [first]}},
                           {"delta": {"tool_calls": [last]}, "finish_reason": "tool_calls"}]
                wire = "".join("data: " + json.dumps({"choices": [c]}) + "\n\n" for c in choices) + "data: [DONE]\n\n"
                self.respond = lambda request: httpx.Response(200, text=wire)
                body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}], "tools": [
                    {"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in names]}
                response = self.client.post(ROUTES[0], json=body)
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(response.status_code, 200 if expected else 502, response.text)
                if expected:
                    self.assertEqual(decoded_calls(ROUTES[0], False, response), [("a", expected, {})])

    def test_collected_failure_attempts_in_sqlite(self):
        from tempfile import TemporaryDirectory
        from app.audit_store import AuditStore
        from app.observability import AuditMiddleware

        class Broken(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"private-text"}}]}\n\n'
                raise httpx.RemoteProtocolError("private-read-error")

        def before_headers(request):
            raise httpx.ReadTimeout("private-open-error")

        def frame(*calls):
            return ("data: " + json.dumps({"choices": [{"delta": {"tool_calls": calls}}]}) + "\n\n").encode()

        def message(**fields):
            return ("data: " + json.dumps({"choices": [{"message": {"role": "assistant", **fields}}]}) + "\n\n").encode()

        def response(data):
            return lambda request: httpx.Response(200, content=data)

        call = {"index": 0, "id": "private-id", "function": {"name": "WebSearch", "arguments": "{"}}
        second = {**call, "index": 1, "id": "other-id"}
        valid = {**call, "function": {"name": "WebSearch", "arguments": '{"query":"private-query"}'}}
        sibling = {**valid, "index": 1, "id": "other-id"}
        done = b"data: [DONE]\n\n"
        cases = [
            (before_headers, "transport", "before_headers", 1),
            (lambda req: httpx.Response(200, stream=Broken()), "transport", "read_interrupted", 1),
            (response(frame(call)), "transport", "read_interrupted", 1),
            (response(b"data: not-json\n\n"), "upstream_sse", "invalid_sse", 1),
            (response(frame(call, second) + frame({"function": {"arguments": "}"}}) + done),
             "upstream_sse", "invalid_tool_identity", 1),
            (response(frame(call) + frame({**second, "index": 0}) + done), "upstream_sse", "invalid_tool_identity", 1),
            (response(frame(valid, sibling) + frame({"index": 0, "id": "other-id"}) + done),
             "upstream_sse", "invalid_tool_identity", 1),
            (response(frame(valid, {**valid, "index": 1}) + done), "upstream_sse", "invalid_tool_identity", 1),
            (response(frame(valid) + frame({"id": "private-id"}) + frame({"index": 0, "id": "changed"}) + done),
             "upstream_sse", "invalid_tool_identity", 1),
            (response(frame({"index": 0, "function": valid["function"]}) + done),
             "tool_args_exhausted", "invalid_tool_identity", 2),
            (response(frame({**valid, "function": {"arguments": "{}"}}) + done),
             "tool_args_exhausted", "invalid_tool_identity", 2),
            (response(frame({"index": 0, "type": "function"}) + done), "upstream_sse", "invalid_tool_identity", 1),
            (response(frame(valid) + message(content="final") + done), "upstream_sse", "invalid_tool_identity", 1),
            (response(frame(valid) + message(tool_calls=[{**valid, "function": {"name": "WebSearch"}}]) + done),
             "upstream_sse", "invalid_tool_arguments", 1),
            (response(frame({"id": "private-id", "function": call["function"]},
                            {"id": "private-id", "function": {"arguments": '"query":"private-query"}'}}) + done),
             "upstream_sse", "invalid_tool_identity", 1),
            (response(frame({"id": "private-id", "function": call["function"]}) +
                      frame({"index": 4, "function": {"arguments": '"query":"private-query"}'}}) + done),
             "upstream_sse", "invalid_tool_identity", 1),
            (response(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n' + done),
             "upstream_sse", "invalid_sse", 1),
            (response(frame({**valid, "function": {"name": "WebSearch", "arguments": []}}) + done),
             "upstream_sse", "invalid_tool_arguments", 1),
            (response(frame(call) + done), "tool_args_exhausted", "invalid_tool_arguments", 2),
        ]
        payload = {"model": "auto", "messages": [{"role": "user", "content": "hi"}], "tools": [{"type": "web_search"}]}
        directory = self.enterContext(TemporaryDirectory())
        store = AuditStore(Path(directory) / "logs.sqlite3")
        self.addCleanup(store.close)
        client = self.enterContext(TestClient(AuditMiddleware(converter.app, {"audit_store": store})))
        search = self.enterContext(patch.object(converter, "_web_search"))
        converter.CONFIG["tool_call_max_retry"] = 1
        for responder, stage, code, expected in cases:
            with self.subTest(stage=stage, code=code, responder=responder):
                store.clear("all")
                self.respond = responder
                self.requests.clear()
                result = client.post(ROUTES[0], json=payload)
                self.assertEqual(result.status_code, 502, result.text)
                self.assertEqual(len(self.requests), expected)
                search.assert_not_called()
                record, = store.list_records()["items"]
                entries = record["attempts"]
                self.assertEqual([(e["stage"], e.get("code")) for e in entries if e["stage"] in
                                  ("transport", "upstream_sse", "tool_args_exhausted")], [(stage, code)])
                self.assertEqual(any(e["stage"] == "upstream_http" for e in entries), code != "before_headers")
                if expected == 2:
                    self.assertIn(("tool_args_retry", code), [(e["stage"], e.get("code")) for e in entries])
                for private in ("private-", "other-id", "WebSearch", '"arguments":'):
                    self.assertNotIn(private, json.dumps(entries))

    # Preserve upstream rejection status before streaming starts.
    def test_upstream_http_status_is_not_swallowed_by_streaming(self):
        for route in ROUTES:
            for status in HTTP_STATUSES:
                for tools in (False, True):
                    with self.subTest(route=route, status=status, tools=tools):
                        self.respond = lambda request: httpx.Response(
                            status, json={"error": {"message": "synthetic rejection", "code": "rate_limit"}})
                        self.requests.clear()
                        streamed = self.post(route, stream=True, tools=tools)
                        self.requests.clear()
                        plain = self.post(route, stream=False, tools=tools)
                        self.assertEqual(streamed.status_code, status, streamed.text)
                        self.assertEqual(plain.status_code, status, plain.text)
                        self.assertEqual(len(self.requests), 1, "失败不得重放上游")

    def test_aggregated_429_preserves_retry_after_without_replay(self):
        self.respond = lambda request: httpx.Response(429, headers={"Retry-After": "17"}, json={"error": "limited"})
        for route in ROUTES:
            for stream in (True, False):
                with self.subTest(route=route, stream=stream):
                    self.requests.clear()
                    response = self.post(route, stream=stream, tools=True)
                    self.assertEqual((response.status_code, response.headers.get("Retry-After")), (429, "17"))
                    self.assertEqual(len(self.requests), 1)

    # Surface transport failures consistently across response modes.
    def test_transport_failure_is_502_on_both_stream_modes(self):
        real_sleep = asyncio.sleep
        async def no_wait(_delay):
            await real_sleep(0)
        self.enterContext(patch("asyncio.sleep", new=no_wait))
        for route in ROUTES:
            for error_type in REPLAYABLE + AMBIGUOUS:
                expected = 2 if error_type in REPLAYABLE else 1
                with self.subTest(route=route, error=error_type.__name__):
                    def raise_transport(request):
                        raise error_type("synthetic transport failure")
                    self.respond = raise_transport
                    for stream in (True, False):
                        with self.subTest(stream=stream):
                            self.requests.clear()
                            response = self.post(route, stream=stream)
                            self.assertEqual(response.status_code, 502, response.text)
                            self.assertIn(error_type.__name__, response.text, response.text)
                            self.assertEqual(len(self.requests), expected, response.text)

    # Pre-response failures must not produce a successful stream.
    def test_failed_stream_never_carries_a_success_terminal(self):
        self.respond = lambda request: httpx.Response(429, json={"error": {"message": "slow down"}})
        for route in ROUTES:
            for tools in (False, True):
                with self.subTest(route=route, tools=tools):
                    response = self.post(route, stream=True, tools=tools)
                    self.assertEqual(response.status_code, 429, response.text)
                    self.assertNotEqual(response.headers.get("content-type", "").split(";")[0],
                                        "text/event-stream")
                    for marker in TERMINALS:
                        self.assertNotIn(marker, response.text)

    # Midstream failures remain in-band because headers are already committed.
    def test_break_after_first_byte_stays_in_band(self):
        class Partial(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n\n'
                raise httpx.ReadError("synthetic mid-stream reset")

        for route in ROUTES:
            if route == "/v1/responses":
                continue   # Responses aggregation fails before sending bytes and returns HTTP 502.
            with self.subTest(route=route):
                self.respond = lambda request: httpx.Response(200, stream=Partial(),
                                                              headers={"content-type": "text/event-stream"})
                response = self.post(route, stream=True)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("ReadError", response.text)
                self.assertIn("partial", response.text)
                self.assertNotIn("data: [DONE]", response.text)
                self.assertNotIn('"message_stop"', response.text)

    # Preflight must retain the first successful segment.
    def test_happy_stream_still_delivers_every_event_once(self):
        for route in ROUTES:
            for tools in (False, True):
                with self.subTest(route=route, tools=tools):
                    self.requests.clear()
                    response = self.post(route, stream=True, tools=tools)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.headers["content-type"].split(";")[0], "text/event-stream")
                    self.assertEqual(len(self.requests), 1)
                    if route == "/v1/responses":
                        self.assertEqual(response.text.count('"response.created"'), 1)
                        self.assertEqual(response.text.count('"response.completed"'), 1)
                    elif route == "/v1/messages":
                        self.assertEqual(response.text.count("event: message_start"), 1)
                        self.assertEqual(response.text.count("event: message_stop"), 1)
                    else:
                        self.assertIn("ok", response.text)
                        self.assertIn("data: [DONE]", response.text)


class PreflightDisconnectTests(unittest.IsolatedAsyncioTestCase):
    """Cancel preflight reads and release concurrency slots on downstream disconnect."""

    PAYLOAD = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}

    def setUp(self):
        self.enterContext(patch.dict(converter.CONFIG, {
            "api_key": "", "cred": None, "cred_pool": None, "model_guard": False,
            "max_images": 16, "image_policy": "truncate", "max_request_bytes": 32 * 1024 * 1024,
            "log_body_limit": 65536, "log_path": None, "desensitize": False, "no_compact": False,
            "max_concurrent": 1, "max_collect_bytes": 0}))
        self.enterContext(patch.object(converter, "_cred_for", return_value=(None, {})))
        self.enterContext(patch.object(converter, "_log"))
        self.enterContext(patch.object(converter, "_note_cred_status"))
        self.enterContext(patch.object(converter, "_note_cred_model_ok"))
        # Match production middleware order with a private concurrency gate for each test.
        self.app = ConcurrencyLimitMiddleware(converter.app.build_middleware_stack(),
                                              converter.CONFIG)
        self.stuck = asyncio.Event()
        self.closed = 0
        self.mode = "before-first-segment"

    async def upstream(self, url, headers, body, model_name="?", t0=0.0, rid="", cred=None):
        """Block synthetic upstream reads before or after the first segment with async cleanup."""
        try:
            if self.mode != "before-first-segment":
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "ok"}}],
                                             "model": model_name}) + "\n\n"
            self.stuck.set()      # Signal that the upstream is pending.
            if self.mode == "done":
                yield "data: [DONE]\n\n"
                return
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            self.closed += 1

    async def drive(self, *, disconnect):
        """Return response status and whether disconnect cleanup completed within the deadline."""
        sent, queue = [], asyncio.Queue()

        async def receive():
            return await queue.get()

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": "/v1/chat/completions",
                 "raw_path": b"/v1/chat/completions", "query_string": b"", "headers": [],
                 "scheme": "http", "http_version": "1.1", "server": ("test", 80),
                 "client": ("127.0.0.1", 1234), "asgi": {"version": "3.0", "spec_version": "2.3"}}
        await queue.put({"type": "http.request", "body": json.dumps(self.PAYLOAD).encode(),
                         "more_body": False})
        with patch.object(converter, "_stream_upstream", new=self.upstream):
            task = asyncio.create_task(self.app(scope, receive, send))
            try:
                await asyncio.wait_for(self.stuck.wait(), 2)
                if self.mode == "after-first-segment":   # Wait until headers are sent.
                    for _ in range(400):
                        if any(m["type"] == "http.response.start" for m in sent):
                            break
                        await asyncio.sleep(0.005)
                if disconnect:
                    await queue.put({"type": "http.disconnect"})
                await asyncio.wait_for(task, 2)          # Cleanup must release capacity promptly.
            finally:
                task.cancel()
        start = next((m for m in sent if m["type"] == "http.response.start"), None)
        return start["status"] if start else None, sent

    async def test_disconnect_before_first_segment_aborts_without_a_response(self):
        """Close upstream work without emitting bytes when preflight is cancelled."""
        status, sent = await self.drive(disconnect=True)
        self.assertIsNone(status, f"客户端已经走了， yet 发出了响应头：{sent}")
        self.assertEqual(self.closed, 1)

    async def test_slot_is_returned_so_the_next_request_still_runs(self):
        """Release admission capacity so a request after disconnect can succeed."""
        await self.drive(disconnect=True)
        self.stuck = asyncio.Event()
        self.mode = "done"
        status, _ = await self.drive(disconnect=False)
        self.assertEqual(status, 200)

    async def test_disconnect_after_streaming_started_closes_the_upstream(self):
        """Cancel pending reads and close generators after streaming has begun."""
        self.mode = "after-first-segment"
        status, sent = await self.drive(disconnect=True)
        self.assertEqual(status, 200, sent)
        self.assertEqual(self.closed, 1)


class TeardownCloseTests(unittest.IsolatedAsyncioTestCase):
    """Complete isolated generator cleanup despite repeated cancellation of the calling task."""

    async def test_cleanup_await_completes_inside_a_cancelled_scope(self):
        done = []

        async def upstream():
            try:
                yield "data: x\n\n"          # Pause between segments before closure.
            finally:
                await asyncio.sleep(0.01)
                done.append("closed")

        agen = upstream()
        await agen.__anext__()

        async def worker():
            try:
                await asyncio.Event().wait()
            finally:
                await converter._close_stream(agen)
                done.append("cleanup-survived")

        async with anyio.create_task_group() as group:
            group.start_soon(worker)
            await asyncio.sleep(0)
            group.cancel_scope.cancel()
        self.assertEqual(done, ["closed", "cleanup-survived"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
