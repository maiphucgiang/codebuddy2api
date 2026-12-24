"""Translate requests and SSE responses between Anthropic Messages and OpenAI Chat."""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any

from app import server_tools
from app.cache_usage import cache_details
from app.reasoning import extract_reasoning_text, map_reasoning_controls
from app.upstream_io import (StreamOutputBudget, merge_tool_call_delta, new_tool_state,
                             seal_tool_identities, tool_identity_complete)

# ---------------------------------------------------------------------------
# ID generation
# ---------------------------------------------------------------------------

def _rand_id(prefix: str = "") -> str:
    return prefix + os.urandom(12).hex()


def map_usage_to_anthropic(u: dict) -> dict:
    """Split inclusive Chat input into ordinary input, cache reads and cache writes."""
    details = cache_details(u)
    read = details.get("cached_tokens")
    write = details.get("cache_write_tokens")
    return {
        "input_tokens": max(u.get("prompt_tokens", u.get("input_tokens", 0)) - (read or 0) - (write or 0), 0),
        "cache_creation_input_tokens": write,
        "cache_read_input_tokens": read,
        "output_tokens": u.get("completion_tokens", u.get("output_tokens", 0)),
    }


# Gateway-owned marker for a search result snippet carried in encrypted_content, so a
# client echoing the block back gives the next turn the snippet. Real Anthropic blobs
# never carry it and are ignored.
_SNIPPET_PREFIX = "cb2api:"


def _encode_snippet(snippet) -> str:
    if not isinstance(snippet, str) or not snippet.strip():
        return ""
    raw = json.dumps({"snippet": snippet}, ensure_ascii=False).encode("utf-8")
    return _SNIPPET_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_snippet(value) -> str:
    if not isinstance(value, str) or not value.startswith(_SNIPPET_PREFIX):
        return ""
    try:
        data = json.loads(base64.urlsafe_b64decode(value[len(_SNIPPET_PREFIX):]))
    except ValueError:
        return ""
    snippet = data.get("snippet") if isinstance(data, dict) else None
    return snippet if isinstance(snippet, str) else ""


# ---------------------------------------------------------------------------
# Anthropic to Chat requests
# ---------------------------------------------------------------------------

def anthropic_request_to_chat(body: dict) -> dict:
    """Convert Anthropic instructions, message blocks and tools to a Chat request."""
    messages: list[dict] = []

    # Place system instructions first.
    system = body.get("system")
    if system:
        sys_content = _extract_system_text(system)
        if sys_content:
            messages.append({"role": "system", "content": sys_content})

    # Convert message content.
    for m in body.get("messages", []):
        if not isinstance(m, dict):
            continue
        messages.extend(_convert_anthropic_message(m))

    chat: dict[str, Any] = {"messages": messages, "stream": True}

    # Preserve the requested model.
    if "model" in body:
        chat["model"] = body["model"]

    # max_tokens
    if "max_tokens" in body:
        chat["max_tokens"] = body["max_tokens"]

    # tools; Anthropic server-side web tools are executed by the gateway itself.
    server_spec: dict = {}
    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        plain, spec = server_tools.split_server_tools(tools)
        converted = _convert_anthropic_tools(plain)
        merged, active = server_tools.merge_injected(converted, spec)
        if active:
            server_spec = active
            chat["_server_tools"] = active
        if merged:
            chat["tools"] = merged

    if "tool_choice" in body:
        tc = body["tool_choice"]
        if isinstance(tc, dict):
            kind = tc.get("type")
            if kind == "tool":
                # Anthropic names the hosted tools web_search / web_fetch; map
                # declared server-tool names onto the injected gateway names.
                name = tc.get("name", "")
                if name == "web_search" and server_spec and server_tools.TOOL_SEARCH in server_spec:
                    name = server_tools.TOOL_SEARCH
                elif name == "web_fetch" and server_spec and server_tools.TOOL_FETCH in server_spec:
                    name = server_tools.TOOL_FETCH
                chat["tool_choice"] = {"type": "function", "function": {"name": name}}
            elif kind in ("auto", "none", "any"):
                chat["tool_choice"] = "required" if kind == "any" else kind
            else:
                raise ValueError("unsupported tool_choice type")
            # Preserve the caller's restriction on parallel tool calls.
            if isinstance(tc.get("disable_parallel_tool_use"), bool):
                chat["parallel_tool_calls"] = not tc["disable_parallel_tool_use"]
        elif isinstance(tc, str):
            chat["tool_choice"] = tc if tc in ("none", "auto", "required") else {"type": "function", "function": {"name": tc}}
    # Forward supported parameters.
    for key in ("temperature", "top_p", "stop", "top_k"):
        if key in body:
            chat[key] = body[key]
    # Explicit stop takes precedence over Anthropic stop_sequences.
    stop_sequences = body.get("stop_sequences")
    if stop_sequences is not None and "stop" not in chat:
        if not isinstance(stop_sequences, list) or not all(isinstance(s, str) for s in stop_sequences):
            raise ValueError("stop_sequences must be an array of strings")
        chat["stop"] = stop_sequences

    map_reasoning_controls(body, chat, protocol="messages")
    return chat


def _extract_system_text(system) -> str:
    """Extract plain system text from a string or text-block array."""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = []
        for block in system:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "\n".join(parts)
    return ""


def _convert_anthropic_message(msg: dict) -> list[dict]:
    """Convert one Anthropic message into one or more Chat messages."""
    role = msg.get("role", "")
    content = msg.get("content")

    # Plain text content
    if isinstance(content, str):
        return [{"role": role, "content": content}]

    # Empty content
    if not isinstance(content, list) or not content:
        return []

    # Structured content blocks
    blocks = content
    if role != "assistant" and any(isinstance(block, dict) and block.get("type") in
                                  ("thinking", "redacted_thinking") for block in blocks):
        raise ValueError("thinking requires an assistant message")

    # User messages may contain tool results.
    if role == "user":
        result: list[dict] = []
        user_blocks: list[dict] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            bt = block.get("type", "")
            if bt in ("text", "image"):
                user_blocks.append(block)
            elif bt == "tool_result":
                # Emit each tool result as a separate tool message.
                tc_id = block.get("tool_use_id", "")
                output = block.get("content", "")
                if isinstance(output, list):
                    output = _convert_content_blocks(output)
                if block.get("is_error") is True:
                    # Encode tool failure as text while preserving image blocks.
                    if isinstance(output, list):
                        output = [{"type": "text", "text": "[tool execution failed]"}] + output
                    else:
                        output = "[tool execution failed]\n" + (output or "")
                result.append({"role": "tool", "tool_call_id": tc_id, "content": output})
        if user_blocks:
            # Tool results must immediately follow their assistant tool calls.
            result.append({"role": "user", "content": _convert_content_blocks(user_blocks)})
        return result

    # Assistant content
    if role == "assistant":
        blocks = _server_tool_blocks_to_text(blocks)
        content_out = _convert_content_blocks(blocks)
        tool_calls: list[dict] = []
        thoughts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            thought = extract_reasoning_text(block)
            if thought is not None:
                thoughts.append(thought)
            elif block.get("type") == "tool_use":
                tc = {
                    "id": block.get("id", _rand_id("call_")),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                    },
                }
                tool_calls.append(tc)
        msg_out: dict[str, Any] = {"role": "assistant"}
        has_text = any(isinstance(block, dict) and block.get("type") == "text" for block in blocks)
        msg_out["content"] = content_out if content_out or has_text else None
        if tool_calls:
            msg_out["tool_calls"] = tool_calls
        if thoughts:
            msg_out["reasoning_content"] = "".join(thoughts)
        return [msg_out]

    content_out = _convert_content_blocks(blocks)
    return [{"role": role, "content": content_out}] if content_out else []


def _server_tool_blocks_to_text(blocks: list) -> list:
    """Replace echoed gateway server-tool blocks with text context, keeping block order.

    Text rather than synthetic tool calls: upstream providers may reject historical
    tool calls for tools the request does not declare.
    """
    queries = {block.get("id"): block["input"].get("query") or ""
               for block in blocks
               if isinstance(block, dict) and block.get("type") == "server_tool_use"
               and isinstance(block.get("input"), dict)}
    result: list = []
    for block in blocks:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "server_tool_use":
            continue
        if kind == "web_search_tool_result":
            text = _search_result_text(block, queries.get(block.get("tool_use_id"), ""))
        elif kind == "web_fetch_tool_result":
            text = _fetch_result_text(block)
        else:
            result.append(block)
            continue
        # Adjacent text blocks are concatenated, so keep the rendering on its own lines.
        result.append({"type": "text", "text": ("\n" if result else "") + text + "\n"})
    return result


def _search_result_text(block: dict, query: str) -> str:
    content = block.get("content")
    if isinstance(content, dict):
        return server_tools.search_context_text(
            query, [], error=content.get("error_code") or "unavailable")
    results = [{"url": item["url"], "title": item.get("title"),
                "snippet": _decode_snippet(item.get("encrypted_content"))}
               for item in content or []
               if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]]
    return server_tools.search_context_text(query, results)


def _fetch_result_text(block: dict) -> str:
    content = block.get("content")
    if not isinstance(content, dict):
        return server_tools.fetch_context_text({}, error="unavailable")
    if content.get("type") == "web_fetch_tool_result_error":
        return server_tools.fetch_context_text(
            {}, error=content.get("error_code") or "unavailable")
    document = content.get("content") if isinstance(content.get("content"), dict) else {}
    source = document.get("source") if isinstance(document.get("source"), dict) else {}
    text = source.get("data") if source.get("type") == "text" else ""
    return server_tools.fetch_context_text({"url": content.get("url"),
                                            "title": document.get("title"), "content": text})


def _convert_content_blocks(blocks: list) -> str | list[dict]:
    """Preserve image/text order and use strings for text-only content."""
    parts = []
    has_image = False
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = block.get("text", "")
            if isinstance(text, str) and text:
                parts.append({"type": "text", "text": text})
        elif block.get("type") == "image":
            source = block.get("source")
            if not isinstance(source, dict):
                raise ValueError("Anthropic image requires a URL or base64 source")
            if source.get("type") == "url":
                url = source.get("url")
                if not isinstance(url, str) or not url:
                    raise ValueError("Anthropic image URL source requires a non-empty url")
            elif source.get("type") == "base64":
                media_type = source.get("media_type")
                data = source.get("data")
                if (not isinstance(media_type, str) or not media_type.startswith("image/")
                        or not isinstance(data, str) or not data):
                    raise ValueError("Anthropic base64 image requires image media_type and data")
                url = f"data:{media_type};base64,{data}"
            else:
                raise ValueError("Unsupported Anthropic image source; only URL and base64 are supported")
            parts.append({"type": "image_url", "image_url": {"url": url}})
            has_image = True
    return parts if has_image else "".join(part["text"] for part in parts)


def _convert_anthropic_tools(tools: list) -> list:
    """Convert Anthropic tool definitions to Chat function objects."""
    result = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        # Already in Chat format.
        if "function" in t:
            result.append(t)
            continue
        fn: dict[str, Any] = {"name": t.get("name", "")}
        if "description" in t:
            fn["description"] = t["description"]
        if "input_schema" in t:
            fn["parameters"] = t["input_schema"]
        result.append({"type": "function", "function": fn})
    return result


# ---------------------------------------------------------------------------
# Chat SSE to Anthropic Messages events
# ---------------------------------------------------------------------------

class AnthropicStreamConverter:
    """Convert Chat SSE increments to Anthropic Messages events."""

    def __init__(self, model: str = "unknown", *, realtime: bool = False,
                 budget: StreamOutputBudget | None = None, tool_states: dict | None = None,
                 declared_names=None):
        self.msg_id = _rand_id("msg_")
        self.model = model
        self._realtime = bool(realtime)
        self._budget = budget if budget is not None else StreamOutputBudget(0)
        self._tool_states = tool_states
        self._local_tool_states: dict[int, dict] = {}
        self._declared_names = frozenset(
            value for value in (declared_names or ()) if isinstance(value, str) and value)
        self.created_at = int(time.time())

        # Stream state
        self._emitted_start = False
        # Executed gateway web tools to prepend as protocol-native blocks.
        self._server_tool_seeds: list[dict] = []
        self._seed_blocks: list[dict] = []
        # Text block state
        self._text_content = ""
        self._text_block_open = False
        self._text_block_idx = 0

        # Map reasoning_content to thinking blocks.
        self._thinking_content = ""
        self._thinking_block_open = False
        self._thinking_block_idx = 0

        # Tool blocks indexed by upstream call position.
        self._tool_uses: dict[int, dict] = {}
        self._next_block_idx = 0
        self._active_wire_block: int | None = None
        self._deferred_blocks: dict[int, dict] = {}

        # Completion metadata
        self._finish_reason: str | None = None
        self._usage: dict | None = None
        self._content_filter: bool = False

    # Public methods

    def feed_line(self, line: str) -> str:
        """Convert one SSE line into Anthropic event text."""
        line = line.strip()
        if not line or not line.startswith("data:"):
            return ""
        data = line[5:].strip()
        if data == "[DONE]":
            return ""
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            return ""
        return self._process_chunk(chunk)

    def finish(self) -> str:
        """Emit final events and close the message."""
        events: list[str] = []
        if self._realtime:
            if (self._tool_uses and self._finish_reason not in
                    ("tool_calls", "length", "content_filter", "content-filter", "refusal")
                    and not self._content_filter):
                raise ValueError("tool calls require a tool_calls finish reason")
            seal_tool_identities(self._tool_states if self._tool_states is not None
                                 else self._local_tool_states, self._declared_names)
            self._flush_ready_tools(events)

        # Close thinking blocks.
        if self._thinking_block_open:
            events.append(self._evt(
                "content_block_stop", {"index": self._thinking_block_idx}
            ))
            self._thinking_block_open = False

        # Close text blocks.
        if self._text_block_open:
            events.append(self._evt(
                "content_block_stop", {"index": self._text_block_idx}
            ))
            self._text_block_open = False

        # Close tool blocks.
        for tc in self._tool_uses.values():
            if tc.get("open"):
                events.append(self._evt(
                    "content_block_stop", {"index": tc["block_idx"]}
                ))
                tc["open"] = False
                tc["terminal_closed"] = True

        # Map the finish reason.
        sr = self._finish_reason or "stop"
        stop_map = {
            "stop": "end_turn",
            "tool_calls": "tool_use",
            "length": "max_tokens",
        }
        stop_reason = stop_map.get(sr, "end_turn")

        # message_delta
        delta: dict[str, str | None] = {"stop_reason": stop_reason, "stop_sequence": None}
        usage = None
        if self._usage:
            usage = map_usage_to_anthropic(self._usage)
        events.append(self._evt("message_delta", {"delta": delta, "usage": usage}))

        # message_stop
        events.append(self._evt("message_stop", {}))

        return "".join(events)

    def mark_content_filter(self) -> None:
        """Keep a detector-confirmed refusal from becoming a tool-choice error."""
        self._content_filter = True

    def set_validated_tools(self, tool_calls) -> None:
        """Accept terminal metadata already validated by the shared Chat accumulator."""
        if not self._realtime:
            return
        expected = [self._tool_uses[index] for index in sorted(self._tool_uses)]
        if len(expected) != len(tool_calls or []):
            raise ValueError("validated tool calls do not match stream items")
        for slot, call in zip(expected, tool_calls or []):
            function = call.get("function") or {}
            state = slot.get("state")
            values = ((slot.get("id"), call.get("id")),
                      (slot.get("name"), function.get("name")))
            if state is not None:
                values += ((state.get("id"), call.get("id")),
                           (state.get("name"), function.get("name")),
                           (state.get("arguments"), function.get("arguments")))
            if any(left != right for left, right in values):
                raise ValueError("validated tool metadata does not match stream items")
            slot["validated"] = True

    def seed_server_tools(self, records) -> None:
        """Queue executed gateway web-tool records; emitted as leading blocks."""
        self._server_tool_seeds = list(records or [])

    def _seed_events(self) -> list[str]:
        """Emit server_tool_use plus web tool result blocks for executed calls."""
        events: list[str] = []
        blocks: list[dict] = []
        for record in self._server_tool_seeds:
            use_idx = self._next_block_idx
            self._next_block_idx += 1
            res_idx = self._next_block_idx
            self._next_block_idx += 1
            use_id = record.get("public_id") or _rand_id("srvtoolu_")
            use_block = {"type": "server_tool_use",
                         "id": use_id,
                         "name": record.get("name") or "web_search",
                         "input": record.get("input") or {}}
            events.append(self._evt("content_block_start",
                                    {"index": use_idx, "content_block": use_block}))
            events.append(self._evt("content_block_stop", {"index": use_idx}))
            result_block = self._tool_result_block(record, use_id)
            events.append(self._evt("content_block_start",
                                    {"index": res_idx, "content_block": result_block}))
            events.append(self._evt("content_block_stop", {"index": res_idx}))
            blocks.append(use_block)
            blocks.append(result_block)
        self._server_tool_seeds = []
        self._seed_blocks = blocks
        return events

    def _tool_result_block(self, record: dict, use_id: str) -> dict:
        """Render one executed call as the protocol-native result block."""
        if record.get("error"):
            error_code = record.get("error_code") or "unavailable"
            return {"type": f"{record.get('name')}_tool_result", "tool_use_id": use_id,
                    "content": {"type": f"{record.get('name')}_tool_result_error",
                                "error_code": error_code}}
        if record.get("kind") == "search":
            results = []
            for item in record.get("results") or []:
                entry = {"type": "web_search_result", "url": item.get("url"),
                         "title": item.get("title"),
                         "encrypted_content": _encode_snippet(item.get("snippet"))}
                if item.get("page_age"):
                    entry["page_age"] = item["page_age"]
                results.append(entry)
            return {"type": "web_search_tool_result", "tool_use_id": use_id,
                    "content": results}
        fetched = record.get("content") or {}
        page = {"type": "web_fetch_result",
                "url": fetched.get("url") or (record.get("input") or {}).get("url"),
                "retrieved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "content": {"type": "document",
                            "title": fetched.get("title"),
                            "source": {"type": "text", "media_type": "text/plain",
                                       "data": fetched.get("content") or ""}}}
        return {"type": "web_fetch_tool_result", "tool_use_id": use_id, "content": page}

    def get_nonstream_response(self) -> dict:
        """Return the complete non-streaming Message response."""
        content = self._build_content_blocks()
        sr = self._finish_reason or "stop"
        stop_map = {
            "stop": "end_turn",
            "tool_calls": "tool_use",
            "length": "max_tokens",
        }
        stop_reason = stop_map.get(sr, "end_turn")

        resp: dict[str, Any] = {
            "id": self.msg_id,
            "type": "message",
            "role": "assistant",
            "content": content,
            "model": self.model,
            "stop_reason": stop_reason,
            "stop_sequence": None,
        }
        if self._usage:
            resp["usage"] = map_usage_to_anthropic(self._usage)
        return resp

    # Internal helpers

    def _process_chunk(self, chunk: dict) -> str:
        events: list[str] = []

        if chunk.get("model"):
            self.model = chunk["model"]

        # Emit message_start once.
        if not self._emitted_start:
            events.append(self._evt("message_start", {
                "message": {
                    "id": self.msg_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": self.model,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                }
            }))
            self._emitted_start = True
            events.extend(self._seed_events())

        if chunk.get("usage"):
            self._usage = chunk["usage"]

        for choice in chunk.get("choices", []):
            delta = choice.get("delta", {})
            finish = choice.get("finish_reason") or None
            if self._finish_reason is not None:
                if (any(delta.get(key) for key in ("content", "reasoning_content", "refusal"))
                        or bool(delta.get("tool_calls")) or bool(delta.get("function_call"))):
                    raise ValueError("output after finish_reason")
                if finish is not None and finish != self._finish_reason:
                    raise ValueError("changed finish_reason")

            # Emit reasoning before text.
            thinking = delta.get("reasoning_content")
            if thinking:
                self._budget.charge_text(thinking)
                self._thinking_content += thinking
                if not self._thinking_block_open:
                    if self._text_block_open:
                        events.append(self._evt("content_block_stop", {
                            "index": self._text_block_idx}))
                        self._text_block_open = False
                    self._thinking_block_idx = self._next_block_idx
                    self._next_block_idx += 1
                    events.append(self._evt("content_block_start", {
                        "index": self._thinking_block_idx,
                        "content_block": {"type": "thinking", "thinking": ""},
                    }))
                    self._thinking_block_open = True
                events.append(self._evt("content_block_delta", {
                    "index": self._thinking_block_idx,
                    "delta": {"type": "thinking_delta", "thinking": thinking},
                }))

            # Anthropic has no refusal block; preserve refusal text as ordinary content.
            content = (delta.get("content") or "") + (delta.get("refusal") or "")
            if content:
                # Close thinking before text begins.
                if self._thinking_block_open:
                    events.append(self._evt("content_block_stop", {
                        "index": self._thinking_block_idx
                    }))
                    self._thinking_block_open = False
                self._budget.charge_text(content)
                self._text_content += content
                if not self._text_block_open:
                    self._text_block_idx = self._next_block_idx
                    self._next_block_idx += 1
                    events.append(self._evt("content_block_start", {
                        "index": self._text_block_idx,
                        "content_block": {"type": "text", "text": ""},
                    }))
                    self._text_block_open = True
                events.append(self._evt("content_block_delta", {
                    "index": self._text_block_idx,
                    "delta": {"type": "text_delta", "text": content},
                }))

            # tool_calls delta
            for tc in delta.get("tool_calls", []):
                idx = tc.get("index", 0)
                if idx not in self._tool_uses:
                    block_idx = None if self._realtime else self._next_block_idx
                    if not self._realtime:
                        self._next_block_idx += 1
                    self._tool_uses[idx] = {
                        "id": "", "name": "", "args": "", "block_idx": block_idx,
                        "open": False, "emitted_args_length": 0,
                    }
                slot = self._tool_uses[idx]
                if self._realtime:
                    state = self._sync_tool_state(idx, tc)
                    slot["state"] = state
                else:
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function", {})
                    if fn.get("name"):
                        slot["name"] = fn["name"]
                    slot["_pending_args"] = fn.get("arguments") or ""

                if self._realtime:
                    events.extend(self._flush_tool_slot(idx, slot))
                else:
                    if not slot["open"]:
                        self._close_content_blocks(events)
                        events.append(self._evt("content_block_start", {
                            "index": slot["block_idx"],
                            "content_block": {"type": "tool_use", "id": slot["id"], "name": slot["name"], "input": {}},
                        }))
                        slot["open"] = True
                    arguments = self._new_tool_arguments(slot)
                    if arguments:
                        events.append(self._evt("content_block_delta", {
                            "index": slot["block_idx"],
                            "delta": {"type": "input_json_delta", "partial_json": arguments},
                        }))

            if finish:
                self._finish_reason = finish
                if self._realtime:
                    seal_tool_identities(self._tool_states if self._tool_states is not None
                                         else self._local_tool_states, self._declared_names)
                    self._flush_ready_tools(events)

                # Close open blocks when the upstream finishes.
                if self._thinking_block_open:
                    events.append(self._evt("content_block_stop", {
                        "index": self._thinking_block_idx
                    }))
                    self._thinking_block_open = False

                if self._text_block_open:
                    events.append(self._evt("content_block_stop", {
                        "index": self._text_block_idx
                    }))
                    self._text_block_open = False

                for tc in self._tool_uses.values():
                    if tc.get("open"):
                        events.append(self._evt("content_block_stop", {
                            "index": tc["block_idx"]
                        }))
                        tc["open"] = False
                        tc["terminal_closed"] = True

        return "".join(events)

    def _close_content_blocks(self, events: list[str]) -> None:
        if self._thinking_block_open:
            events.append(self._evt("content_block_stop", {"index": self._thinking_block_idx}))
            self._thinking_block_open = False
        if self._realtime and self._text_block_open:
            events.append(self._evt("content_block_stop", {"index": self._text_block_idx}))
            self._text_block_open = False

    def _sync_tool_state(self, index: int, tool: dict) -> dict:
        state = ((self._tool_states or {}).get(index)
                 if self._tool_states is not None else self._local_tool_states.get(index))
        if state is None:
            if self._tool_states is not None:
                raise ValueError("tool state missing from realtime accumulator")
            state = new_tool_state()
            self._local_tool_states[index] = state
        if self._tool_states is None:
            merge_tool_call_delta(state, tool, declared_names=self._declared_names,
                                  charge=self._budget.charge_text)
        else:
            state["identity_complete"] = tool_identity_complete(
                state, self._declared_names, terminal=bool(state.get("_terminal")))
        slot = self._tool_uses[index]
        slot["id"] = state.get("id") or ""
        slot["name"] = state.get("name") or ""
        return state

    def _flush_tool_slot(self, index: int, slot: dict) -> list[str]:
        """Open one ready tool and flush its buffered arguments exactly once."""
        if not self._realtime or slot.get("terminal_closed"):
            return []
        state = slot.get("state")
        if state is None or not state.get("identity_complete"):
            return []
        events: list[str] = []
        if not slot.get("open"):
            if slot.get("block_idx") is None:
                slot["block_idx"] = self._next_block_idx
                self._next_block_idx += 1
            self._close_content_blocks(events)
            events.append(self._evt("content_block_start", {
                "index": slot["block_idx"],
                "content_block": {"type": "tool_use", "id": state["id"],
                                  "name": state["name"], "input": {}},
            }))
            slot["open"] = True
            state["identity_emitted"] = True
        arguments = self._new_tool_arguments(slot)
        if arguments:
            events.append(self._evt("content_block_delta", {
                "index": slot["block_idx"],
                "delta": {"type": "input_json_delta", "partial_json": arguments},
            }))
        return events

    def _flush_ready_tools(self, events: list[str]) -> None:
        for index in sorted(self._tool_uses):
            events.extend(self._flush_tool_slot(index, self._tool_uses[index]))

    def _tool_arguments(self, slot: dict) -> str:
        if self._realtime and slot.get("state") is not None:
            return slot["state"].get("arguments") or ""
        return slot["args"]

    def _new_tool_arguments(self, slot: dict) -> str:
        if not self._realtime:
            piece = slot.get("_pending_args", "")
            slot["args"] += piece
            return piece
        if not slot.get("open"):
            return ""
        arguments = self._tool_arguments(slot)
        emitted = slot.get("emitted_args_length", 0)
        if len(arguments) < emitted or not arguments.startswith(slot.get("_emitted_prefix", "")):
            raise ValueError("non-append-only tool arguments")
        piece = arguments[emitted:]
        slot["emitted_args_length"] = len(arguments)
        slot["_emitted_prefix"] = arguments
        return piece

    def _evt(self, event_type: str, data: dict) -> str:
        """Format an Anthropic SSE event with its event name."""
        payload = {"type": event_type, **data}
        wire = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        if self._realtime:
            if event_type.startswith("content_block_"):
                return self._serialize_block_event(event_type, data["index"], wire)
            if event_type in ("message_delta", "message_stop") and (
                    self._active_wire_block is not None or self._deferred_blocks):
                raise ValueError("message ended before content blocks closed")
        return wire

    def _serialize_block_event(self, kind: str, index: int, wire: str) -> str:
        """Keep one downstream block open; later blocks wait within the shared budget."""
        if kind == "content_block_start":
            if index == self._active_wire_block or index in self._deferred_blocks:
                raise ValueError("duplicate content block start")
            if self._active_wire_block is None:
                self._active_wire_block = index
                return wire
            self._budget.charge_text(wire)
            self._deferred_blocks[index] = {"events": [wire], "closed": False}
            return ""

        if index == self._active_wire_block:
            if kind != "content_block_stop":
                return wire
            self._active_wire_block = None
            ready = [wire]
            while self._deferred_blocks:
                next_index = next(iter(self._deferred_blocks))
                block = self._deferred_blocks.pop(next_index)
                ready.extend(block["events"])
                if not block["closed"]:
                    self._active_wire_block = next_index
                    break
            return "".join(ready)

        block = self._deferred_blocks.get(index)
        if block is None or block["closed"]:
            raise ValueError("content event outside its block lifecycle")
        self._budget.charge_text(wire)
        block["events"].append(wire)
        if kind == "content_block_stop":
            block["closed"] = True
        return ""

    def _build_content_blocks(self) -> list[dict]:
        """Build content blocks for a non-streaming response."""
        blocks: list[dict] = list(self._seed_blocks)
        # Thinking must precede text.
        if self._thinking_content:
            blocks.append({"type": "thinking", "thinking": self._thinking_content})

        # text block
        if self._text_content or self._text_block_open:
            blocks.append({"type": "text", "text": self._text_content})

        # tool_use blocks
        for _, tc in sorted(self._tool_uses.items()):
            block: dict[str, Any] = {
                "type": "tool_use",
                "id": tc["id"],
                "name": tc["name"],
                "input": {},
            }
            # Parse tool arguments as a JSON object.
            try:
                block["input"] = json.loads(self._tool_arguments(tc))
            except (json.JSONDecodeError, ValueError):
                block["input"] = self._tool_arguments(tc)
            blocks.append(block)

        return blocks
