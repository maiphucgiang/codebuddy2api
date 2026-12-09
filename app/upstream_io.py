"""Bound upstream retries and prohibit replay after a response has opened."""

import asyncio
import gzip
from contextlib import asynccontextmanager, contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
from io import StringIO
import math
import time

import json
import httpx

from app.content_filter import ContentFilterDetector
from app.upstream_compat import should_channel_fallback
from app.site_routing import profile_for_headers


class UpstreamResponseError(Exception):
    """Preserve upstream HTTP status and error bytes for protocol-specific mapping."""

    def __init__(self, status, raw):
        self.status = status
        self.raw = raw
        super().__init__(f"upstream HTTP {status}")


class EmptyResponseError(UpstreamResponseError):
    """Preserve the empty-response payload while identifying a local validation failure."""

    code = "invalid_sse"


def empty_response_error() -> EmptyResponseError:
    raw = {"error": {"type": "upstream_error", "code": "empty_response",
                     "message": "Upstream SSE ended without output"}}
    return EmptyResponseError(502, json.dumps(raw).encode("utf-8"))


class UpstreamHTTPError(UpstreamResponseError):
    """Distinguish actual upstream HTTP errors from failures synthesized while collecting a response."""

    def __init__(self, status, raw, *, retry_after=None, from_channel_fallback=False):
        super().__init__(status, raw)
        self.retry_after = retry_after
        self.from_channel_fallback = from_channel_fallback
        self.headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}


MAX_RETRY_AFTER = 86400
MAX_TOOL_CALLS = 256


class StreamOutputBudget:
    """Bound retained output and deferred protocol events across validators and adapters."""

    def __init__(self, max_bytes: int = 0):
        self.max_bytes = max(0, int(max_bytes or 0))
        self.used_bytes = 0

    def charge(self, size: int) -> None:
        if not self.max_bytes:
            return
        used = self.used_bytes + max(0, int(size))
        if used > self.max_bytes:
            raise UpstreamResponseError(502, json.dumps({"error": {
                "message": f"upstream response exceeds the {self.max_bytes}-byte collection budget",
                "type": "upstream_error", "code": "response_too_large"}}).encode())
        self.used_bytes = used

    def charge_text(self, value: str) -> None:
        self.charge(len(value.encode("utf-8")))


def new_tool_state() -> dict:
    """Return the state shared by the accumulator and protocol adapters."""
    return {
        "id": None,
        "name": None,
        "arguments": "",
        "identity_complete": False,
        "identity_emitted": False,
        "_argument_phase": False,
    }


def _tool_identity_ready(state: dict, declared_names=None, *, terminal: bool = False) -> bool:
    """Use the argument phase or terminal marker as the metadata boundary, not string shapes."""
    identity = (state.get("id"), state.get("name"))
    if not all(isinstance(value, str) and value for value in identity):
        return False
    if not terminal and not state.get("_argument_phase"):
        return False
    names = {value for value in (declared_names or ()) if isinstance(value, str) and value}
    return not names or identity[1] in names


def tool_identity_complete(state: dict, declared_names=None, *, terminal: bool = False) -> bool:
    """Refresh and return whether a tool identity is safe to expose."""
    ready = _tool_identity_ready(state, declared_names, terminal=terminal)
    state["identity_complete"] = ready
    return ready


def seal_tool_identity(state: dict, declared_names=None) -> bool:
    """Seal all currently retained identity fields at a terminal boundary."""
    state["_terminal"] = True
    return tool_identity_complete(state, declared_names, terminal=True)


def merge_tool_call_delta(state: dict, tool: dict, *, declared_names=None, charge=None) -> dict:
    """Append Chat metadata fragments without deduplication; keep emitted identities stable."""
    if not isinstance(state, dict):
        raise ValueError("tool state")
    if not isinstance(tool, dict):
        raise ValueError("tool")
    state.setdefault("id", None)
    state.setdefault("name", None)
    state.setdefault("arguments", "")
    state.setdefault("identity_complete", False)
    state.setdefault("identity_emitted", False)
    state.setdefault("_argument_phase", False)
    function = tool.get("function", {})
    if not isinstance(function, dict):
        raise ValueError("function")

    def merge_field(key: str, piece) -> None:
        if piece is None:
            return
        if not isinstance(piece, str):
            raise ValueError(key)
        if not piece:
            return
        current = state.get(key) or ""
        if state.get("identity_emitted"):
            if piece == current:
                return
            raise ValueError("conflicting tool identity")
        # A repeated prefix can be a real delta ("tes" + "t"), not a retransmission.
        if charge is not None:
            charge(piece)
        state[key] = current + piece

    merge_field("id", tool.get("id"))
    merge_field("name", function.get("name"))
    piece = function.get("arguments") or ""
    if not isinstance(piece, str):
        raise ValueError("arguments")
    if piece:
        if charge is not None:
            charge(piece)
        state["arguments"] = (state.get("arguments") or "") + piece
        state["_argument_phase"] = True
    tool_identity_complete(state, declared_names, terminal=bool(state.get("_terminal")))
    return state


def seal_tool_identities(states, declared_names=None) -> None:
    """Seal every state in a tracker at the upstream terminal boundary."""
    for state in (states or {}).values():
        if isinstance(state, dict):
            seal_tool_identity(state, declared_names)


def parse_retry_after(value, *, now=None) -> int | None:
    """Normalize bounded Retry-After seconds or HTTP dates; ignore invalid or expired values."""
    if not isinstance(value, str) or len(value) > 128 or not value.isascii() or not value.isprintable():
        return None
    value = value.strip()
    if not value:
        return None
    try:
        if value.isdecimal():
            delay = int(value)
        else:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)  # Obsolete HTTP asctime uses GMT.
            delay = deadline.timestamp() - (time.time() if now is None else now)
        return math.ceil(delay) if 0 <= delay <= MAX_RETRY_AFTER else None
    except (TypeError, ValueError, OverflowError):
        return None


class SSEFormatError(httpx.RemoteProtocolError):
    """Identify invalid SSE separately from transport-level protocol failures."""

    code = "invalid_sse"


class _InvalidToolIdentity(SSEFormatError):
    code = "invalid_tool_identity"


class _InvalidToolArguments(SSEFormatError):
    code = "invalid_tool_arguments"


def _append_field(buffer, value, charge, *, snapshot, conflict=SSEFormatError):
    """Append a delta or the missing suffix of a cumulative field."""
    if value is None:
        return ""
    if snapshot:
        length = buffer.tell()
        if length > len(value) or not value.startswith(buffer.getvalue()):
            raise conflict("conflicting snapshot")
        value = value[length:]
    if value:
        charge(value)
        buffer.write(value)
    return value


def _matches(buffer, value):
    return bool(value) and buffer.tell() == len(value) and buffer.getvalue() == value


def _extends(buffer, value):
    value = value or ""
    return buffer.tell() <= len(value) and value.startswith(buffer.getvalue())


class _CollectedCall:
    def __init__(self):
        self.index = None
        self.id = StringIO()
        self.name = StringIO()
        self.arguments = StringIO()
        self.sealed = False

    def snapshot_row(self, available):
        if self.sealed or not self.id.tell():
            raise _InvalidToolIdentity("Snapshot omits a known call")
        prefixes = [(i, name, args) for i, (index, call_id, name, args) in available
                    if (index is None or self.index in (None, index)) and _extends(self.id, call_id)]
        matches = [i for i, name, args in prefixes
                   if _extends(self.name, name) and _extends(self.arguments, args)]
        if not matches and len(prefixes) == 1 and _extends(self.name, prefixes[0][1]):
            raise _InvalidToolArguments("Conflicting tool argument snapshot")
        if len(matches) != 1:
            raise _InvalidToolIdentity("Missing or ambiguous upstream tool snapshot")
        return matches[0]

    def snapshot(self, call_id, name, arguments, charge):
        for buffer, value in ((self.id, call_id), (self.name, name)):
            if self.sealed and buffer.tell() and not _matches(buffer, value):
                raise _InvalidToolIdentity("Changed upstream tool identity")
            _append_field(buffer, value or "", charge, snapshot=True, conflict=_InvalidToolIdentity)
        _append_field(self.arguments, arguments or "", charge, snapshot=True, conflict=_InvalidToolArguments)

    def delta(self, call_id, name, arguments, charge, declared_names):
        """Append fragments and report whether the sender repeated the current ID."""
        repeated_id = _matches(self.id, call_id)
        repeated_name = _matches(self.name, name)
        if call_id and not repeated_id:
            if self.id.tell() and (self.sealed or repeated_name):
                raise _InvalidToolIdentity("Conflicting upstream tool id")
            _append_field(self.id, call_id, charge, snapshot=False)
        if name:
            if self.sealed and self.name.tell():
                if not repeated_name:
                    raise _InvalidToolIdentity("Conflicting upstream tool name")
            elif not repeated_name or not _name_reference(name, declared_names, repeated_id):
                _append_field(self.name, name, charge, snapshot=False)
        _append_field(self.arguments, arguments, charge, snapshot=False)
        return repeated_id

    def result(self):
        return {"type": "function", "id": self.id.getvalue() or None,
                "function": {"name": self.name.getvalue() or None, "arguments": self.arguments.getvalue()}}


def _name_reference(piece, declared_names, repeated_id):
    """Distinguish a repeated full name from a repeated syllable in a declared name."""
    if not declared_names:
        if repeated_id:
            return True
        raise _InvalidToolIdentity("Ambiguous repeated tool name")
    if piece not in declared_names:
        return False
    doubled = piece + piece
    if any(name.startswith(doubled) for name in declared_names):
        raise _InvalidToolIdentity("Ambiguous declared tool name")
    return True


class _CollectedTools:
    def __init__(self, charge, declared_names):
        self.charge = charge
        self.declared_names = declared_names
        self.calls = []
        self.by_index = {}
        self.sealed_ids = {}
        self.unsealed = set()

    def _exact(self, index, call_id):
        indexed = self.by_index.get(index)
        if not call_id:
            return indexed
        named = self.sealed_ids.get(call_id)
        if indexed is not None and _matches(indexed.id, call_id):
            if named is not None and named is not indexed:
                raise _InvalidToolIdentity("Conflicting upstream tool index and id")
            return indexed
        for slot in self.unsealed:
            # A new explicit index can initially share an ID fragment with another explicit index.
            if index is not None and indexed is None and slot.index is not None:
                continue
            if _matches(slot.id, call_id):
                if named is not None:
                    raise _InvalidToolIdentity("Ambiguous upstream tool id")
                named = slot
        if named is not None and index is not None:
            if named.index not in (None, index) or (indexed is not None and named is not indexed):
                raise _InvalidToolIdentity("Conflicting upstream tool index and id")
        return indexed or named

    def _delta_slot(self, index, call_id):
        slot = self._exact(index, call_id)
        if slot is not None:
            return slot
        if index is None and not call_id:
            if len(self.calls) > 1:
                raise _InvalidToolIdentity("Ambiguous anonymous tool fragment")
            return next(iter(self.calls), None)
        if index is None and any(not s.id.tell() for s in self.calls):
            raise _InvalidToolIdentity("New tool id without a matching index")
        if not call_id and any(s.index is None for s in self.calls):
            raise _InvalidToolIdentity("New tool index without a matching id")
        return None

    def snapshot_slots(self, rows):
        """Match all old calls before applying any part of the new snapshot."""
        slots = [self._exact(index, call_id) for index, call_id, _, _ in rows]
        matched = [s for s in slots if s is not None]
        known = set(matched)
        if len(known) != len(matched):
            raise _InvalidToolIdentity("Duplicate upstream snapshot call")
        available = [(i, row) for i, row in enumerate(rows) if slots[i] is None]
        for old in self.calls:
            if old in known:
                continue
            i = old.snapshot_row(available)
            if slots[i] is not None:
                raise _InvalidToolIdentity("Ambiguous upstream snapshot row")
            slots[i] = old
        return slots

    def _bind(self, index, slot):
        if slot is None:
            if len(self.calls) >= MAX_TOOL_CALLS:
                raise ValueError("too many tool calls")
            slot = _CollectedCall()
            self.calls.append(slot)
            self.unsealed.add(slot)
        if index is not None:
            if self.by_index.get(index, slot) is not slot:
                raise _InvalidToolIdentity("Duplicate tool index")
            slot.index = index
            self.by_index[index] = slot
        return slot

    def delta(self, index, call_id, name, arguments):
        slot = self._bind(index, self._delta_slot(index, call_id))
        repeated = slot.delta(call_id, name, arguments, self.charge, self.declared_names)
        if repeated or (slot.sealed and call_id):
            self._seal(slot)

    def snapshot(self, rows):
        for (index, call_id, name, arguments), slot in zip(rows, self.snapshot_slots(rows)):
            slot = self._bind(index, slot)
            slot.snapshot(call_id, name, arguments, self.charge)
            self._seal(slot)

    def _seal(self, slot):
        if slot.id.tell():
            key = slot.id.getvalue()
            if self.sealed_ids.setdefault(key, slot) is not slot:
                raise _InvalidToolIdentity("Duplicate upstream tool id")
        slot.sealed = True
        self.unsealed.discard(slot)

    def result(self):
        # Fill gaps in explicit upstream order with unindexed calls in arrival order.
        ordered = self.by_index.copy()
        index = 0
        for slot in self.calls:
            if slot.index is None:
                while index in ordered:
                    index += 1
                ordered[index] = slot
        calls = [slot.result() for _, slot in sorted(ordered.items())]
        ids = [call["id"] for call in calls if call["id"]]
        if len(set(ids)) != len(ids):
            raise _InvalidToolIdentity("Duplicate upstream tool id")
        return calls


class ChatSSEAccumulator:
    """Collect Chat SSE and reject error events, empty output and incomplete streams."""

    def __init__(self, *, collect=True, max_collect_bytes: int = 0, retain_tools=None,
                 budget: StreamOutputBudget | None = None, declared_names=None):
        self.collect = collect
        self.retain_tools = collect if retain_tools is None else bool(retain_tools)
        self.budget = budget if budget is not None else StreamOutputBudget(max_collect_bytes)
        self.max_collect_bytes = self.budget.max_bytes
        self.declared_names = frozenset(
            value for value in (declared_names or ()) if isinstance(value, str) and value)
        self.collected_bytes = 0
        self.content = StringIO() if collect else []
        self.reasoning = StringIO() if collect else []
        self.refusal = StringIO() if collect else []
        self.collected_tools = _CollectedTools(self._charge_text, self.declared_names) if collect else None
        self.tools = {}
        self.model = self.finish_reason = self.usage = None
        self.done = self.saw_choice = self.saw_output = False
        self.filter_detector = ContentFilterDetector()

    def feed_line(self, line):
        line = line.strip()
        if not line or not line.startswith("data:"):
            return
        data = line[5:].strip()
        if data == "[DONE]":
            self.done = True
            return
        if self.done:
            # Preserve the historical tolerance for ignored malformed trailers,
            # while rejecting a valid non-empty output frame after [DONE].
            try:
                trailing = json.loads(data)
            except (ValueError, RecursionError):
                return
            if (isinstance(trailing, dict) and "choices" not in trailing
                    and trailing.get("error") is None
                    and not any(trailing.get(key) for key in ("content", "reasoning_content", "refusal",
                                                              "tool_calls", "function_call"))):
                return
            raise SSEFormatError("output after [DONE]")
        try:
            chunk = json.loads(data)
        except (ValueError, RecursionError):
            raise SSEFormatError("Invalid JSON in upstream SSE") from None
        if not isinstance(chunk, dict):
            raise SSEFormatError("Invalid upstream SSE object")
        if chunk.get("error") is not None:
            raise UpstreamResponseError(502, json.dumps(chunk).encode("utf-8"))
        try:
            self._consume_chunk(chunk)
        except (AttributeError, TypeError, ValueError):
            raise SSEFormatError("Invalid upstream SSE fields") from None

    def _consume_chunk(self, chunk):
        usage = chunk.get("usage")
        if usage is not None:
            if not isinstance(usage, dict):
                raise ValueError("usage")
            for key in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens",
                        "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                if key in usage and (type(usage[key]) is not int or usage[key] < 0):
                    raise ValueError(key)
            for key in ("prompt_tokens_details", "completion_tokens_details"):
                details = usage.get(key)
                if details is not None:
                    if not isinstance(details, dict):
                        raise ValueError(key)
                    for count in details.values():
                        if count is not None and (type(count) is not int or count < 0):
                            raise ValueError(key)
        if chunk.get("model") is not None and not isinstance(chunk["model"], str):
            raise ValueError("model")
        if "choices" in chunk and not isinstance(chunk["choices"], list):
            raise ValueError("choices")
        self.model = chunk.get("model") or self.model
        self.usage = chunk.get("usage") or self.usage
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                raise ValueError("choice")
            if choice.get("finish_reason") is not None and not isinstance(choice["finish_reason"], str):
                raise ValueError("finish_reason")
            self.saw_choice = True
            finish = choice.get("finish_reason") or None
            message = choice.get("message") if self.collect else None
            delta = choice.get("delta", {})
            if self.collect and (len(chunk["choices"]) > 1 or type(choice.get("index", 0)) is not int
                                 or choice.get("index", 0) != 0):
                raise ValueError("unexpected choice index")
            if delta is not None or message is None:
                self._consume_output(delta, snapshot=False)
            if message is not None:
                self._consume_output(message, snapshot=True)
            if finish is not None:
                if self.finish_reason is not None and self.finish_reason != finish:
                    raise ValueError("changed finish_reason")
                self.finish_reason = finish
                self.filter_detector.feed({}, finish)
                if not self.collect:
                    seal_tool_identities(self.tools, self.declared_names)

    def _consume_output(self, output, *, snapshot):
        if not isinstance(output, dict):
            raise ValueError("invalid output")
        fields = ("content", "reasoning_content", "refusal", "tool_calls", "function_call")
        if self.finish_reason is not None and any(output.get(key) for key in fields):
            raise ValueError("output after finish_reason")
        if self.collect and output.get("role") not in (None, "assistant"):
            raise ValueError("invalid assistant role")
        additions = {}
        for key, buffer in (("content", self.content), ("reasoning_content", self.reasoning), ("refusal", self.refusal)):
            value = output.get(key)
            if value is None:
                if not snapshot:
                    continue
                value = ""
            if not isinstance(value, str):
                raise ValueError(key)
            if self.collect:
                value = _append_field(buffer, value, self._charge_text, snapshot=snapshot)
            if value:
                self.saw_output = True
                additions[key] = value
        calls = output.get("tool_calls", [])
        if snapshot and calls is None:
            calls = []
        if not isinstance(calls, list):
            raise ValueError("tool_calls")
        snapshot_rows = []
        unindexed_ids = set()
        if snapshot and len(calls) > MAX_TOOL_CALLS:
            raise ValueError("too many tool calls")
        for tool in calls:
            if not isinstance(tool, dict):
                raise ValueError("tool")
            index = tool.get("index")
            if "index" in tool and (type(index) is not int or index < 0):
                raise _InvalidToolIdentity("tool index")
            if (self.collect or self.retain_tools) and tool.get("type") not in (None, "function"):
                raise _InvalidToolIdentity("tool type")
            function = tool.get("function", {})
            if not isinstance(function, dict):
                raise ValueError("function")
            call_id, name, args = tool.get("id"), function.get("name"), function.get("arguments")
            if any(v is not None and not isinstance(v, str) for v in (call_id, name)):
                raise _InvalidToolIdentity("tool identity")
            if args is not None and not isinstance(args, str):
                raise _InvalidToolArguments("Invalid upstream tool arguments")
            if call_id or name or args:
                self.saw_output = True
            if self.collect:
                if index is None and call_id:
                    if call_id in unindexed_ids:
                        raise _InvalidToolIdentity("Repeated unindexed id in one frame")
                    unindexed_ids.add(call_id)
                if not call_id and index is None and len(calls) > 1:
                    raise _InvalidToolIdentity("ambiguous parallel tool call")
                if snapshot:
                    snapshot_rows.append((index, call_id, name, args))
                else:
                    self.collected_tools.delta(index, call_id, name, args)
            else:
                self._track_stream_tool(index or 0, tool, call_id, name)
        if snapshot:
            self.collected_tools.snapshot(snapshot_rows)
        additions["tool_calls"] = calls
        self.filter_detector.feed(additions, None)

    def _track_stream_tool(self, index, tool, call_id, name):
        if index not in self.tools:
            if self.retain_tools and len(self.tools) >= MAX_TOOL_CALLS:
                raise ValueError("too many tool calls")
            self.tools[index] = new_tool_state()
        slot = self.tools[index]
        if self.retain_tools:
            merge_tool_call_delta(slot, tool, declared_names=self.declared_names, charge=self._charge_text)
        else:
            if call_id:
                slot["id"] = call_id
            if name:
                slot["name"] = name
            tool_identity_complete(slot, self.declared_names, terminal=bool(slot.get("_terminal")))

    def _charge_text(self, value: str) -> None:
        self._charge(len(value.encode("utf-8")))

    def _charge(self, size: int):
        """Fail when retained output metadata exceeds the configured shared memory budget."""
        if not self.max_collect_bytes or (not self.collect and not self.retain_tools):
            return
        self.budget.charge(size)
        self.collected_bytes = self.budget.used_bytes

    def validated_tool_calls(self):
        if self.collect:
            return self.collected_tools.result()
        return [{"id": value["id"], "type": "function",
                 "function": {"name": value["name"], "arguments": value["arguments"]}}
                for _, value in sorted(self.tools.items())]

    def result(self, *, allow_empty_filter=False):
        if not (self.done or self.finish_reason is not None):
            raise httpx.RemoteProtocolError("Upstream SSE ended without a completion marker")
        if not self.saw_choice:
            raise SSEFormatError("Missing upstream SSE choice")
        if not self.collect:
            seal_tool_identities(self.tools, self.declared_names)
        filter_terminal = self.finish_reason in ("content_filter", "content-filter", "refusal")
        if not self.saw_output and not (allow_empty_filter and filter_terminal):
            if filter_terminal:
                raw = {"error": {"type": "upstream_error", "code": self.finish_reason,
                                 "message": "Upstream rejected the response without output"}}
                raise UpstreamResponseError(502, json.dumps(raw).encode("utf-8"))
            error = empty_response_error()
            if self.collect and (self.collected_tools.calls or self.finish_reason == "tool_calls"):
                error.code = _InvalidToolIdentity.code
            raise error
        tools = self.validated_tool_calls() or None
        return {"content": self.content.getvalue() if self.collect else "",
                "reasoning_content": (self.reasoning.getvalue() or None) if self.collect else None,
                "refusal": (self.refusal.getvalue() or None) if self.collect else None,
                "tool_calls": tools, "finish_reason": self.finish_reason,
                "usage": self.usage, "model": self.model}


ERROR_BODY_LIMIT = 4 * 1024 * 1024  # Bound error-body memory usage.


class _BoundedBuffer:
    """Accumulate upstream error bytes until a fixed memory budget is reached."""

    def __init__(self, limit: int):
        self.limit = limit
        self.buf = bytearray()

    def extend(self, chunk: bytes) -> bool:
        """Add one chunk and report whether the budget is exhausted."""
        self.buf.extend(chunk[:self.limit - len(self.buf)])
        return len(self.buf) >= self.limit

    def bytes(self) -> bytes:
        return bytes(self.buf)


async def read_bounded_error(response, limit: int = ERROR_BODY_LIMIT) -> bytes:
    """Read and truncate upstream error bytes within a fixed budget."""
    if limit <= 0:
        return b""
    buffer = _BoundedBuffer(limit)
    async for chunk in response.aiter_bytes():
        if buffer.extend(chunk):
            break
    return buffer.bytes()


def read_bounded_sync_error(response, limit: int = ERROR_BODY_LIMIT) -> bytes:
    """Read and truncate a synchronous upstream error body within a fixed budget."""
    if limit <= 0:
        return b""
    buffer = _BoundedBuffer(limit)
    for chunk in response.iter_bytes():
        if buffer.extend(chunk):
            break
    return buffer.bytes()


def _json_request_kwargs(headers, body, url):
    """Serialize replay-safe chat bytes using the profile's gzip contract."""
    if httpx.URL(url).path not in ("/v2/chat/completions", "/console/chat/completions"):
        return {"headers": dict(headers), "json": body}
    request_headers = {**headers, "Accept-Encoding": "identity"}
    names = {str(name).lower() for name in headers}
    if not names.intersection({"x-domain", "x-ide-type"}):
        return {"headers": request_headers, "json": body}
    profile = profile_for_headers(headers)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = (profile in ("cn-cli", "intl-cli", "intl-work") or
                  (profile == "cn-work" and len(raw) >= 1024))
    if not compressed:
        return {"headers": request_headers, "json": body}
    if not any(str(name).lower() == "content-type" for name in request_headers):
        request_headers["Content-Type"] = "application/json"
    request_headers["Content-Encoding"] = "gzip"
    return {"headers": request_headers, "content": gzip.compress(raw, compresslevel=6, mtime=0)}


@contextmanager
def open_backend_stream_sync(client, url, headers, body, *, timeout=None, fallback_url=None):
    """Open a sync upstream stream, retrying once on the console endpoint after a channel rejection.

    Yields the final response with its error bytes when they were already consumed, otherwise None.
    The body is read only for a 400 that could still be retried, so slow non-400 failures never block
    background work.
    """
    while True:
        raw = None
        with client.stream("POST", url, timeout=timeout, **_json_request_kwargs(headers, body, url)) as response:
            if fallback_url and response.status_code == 400:
                raw = read_bounded_sync_error(response)
                if should_channel_fallback(fallback_url, response.status_code, raw):
                    url, fallback_url = fallback_url, None
                    continue
            yield response, raw
            return


# Connection failures occur before any request body is sent.
BODY_NOT_ACCEPTED = (httpx.ConnectError, httpx.ConnectTimeout)
# Write-timeout replay is opt-in because partial requests may already have been processed.
WRITE_TIMEOUT = (httpx.WriteTimeout,)


@asynccontextmanager
async def _attempt_client(url, timeout, clients):
    client = clients.get(url) if clients is not None else None
    if client is not None:
        yield client
    else:
        async with httpx.AsyncClient(timeout=timeout) as client:
            yield client


@asynccontextmanager
async def open_backend_stream(url, headers, body, *, read_timeout=300, on_retry=None,
                              retry_write_timeout=False, clients=None, headers_for_attempt=None):
    """Retry connection failures once on a fresh client; write timeouts require explicit opt-in.
    Never replay after the upstream response opens.
    """
    retryable = BODY_NOT_ACCEPTED + (WRITE_TIMEOUT if retry_write_timeout else ())
    timeout = httpx.Timeout(read_timeout, connect=15, write=60, pool=15)
    for attempt in range(2):
        opened = False
        try:
            async with _attempt_client(url, timeout, clients if attempt == 0 else None) as client:
                attempt_headers = headers_for_attempt() if headers_for_attempt is not None else headers
                async with client.stream("POST", url, timeout=timeout,
                                         **_json_request_kwargs(attempt_headers, body, url)) as response:
                    opened = True
                    yield response
                    return
        except retryable as error:
            if opened or attempt == 1:
                raise
            if on_retry is not None:
                on_retry(error)
            await asyncio.sleep(0.25)
