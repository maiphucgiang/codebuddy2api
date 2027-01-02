"""Observe inference metadata with bounded response parsing; never inspect request bodies or headers.

The only headers read are audit client metadata (user-agent and forwarded-for
chains behind a configured trusted proxy); they are never forwarded upstream.
Preserve the ASGI wire and exclude credential files or tokens from route metadata.
"""
from __future__ import annotations

import asyncio
import ipaddress
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import time

from app.audit_store import AuditStore, METRICS, number, safe_agent, safe_attempt, safe_label
from app.cache_usage import cache_details
from app.request_context import PATHS, current_context, ensure_context

_PARSE_LIMIT = 16384
_META_HEADERS = ("user-agent", "x-forwarded-for", "x-real-ip")
_proxy_networks: dict[str, tuple] = {}
_current: ContextVar[_Observation | None] = ContextVar("audit_observation", default=None)


def _trusted_networks(raw):
    """Parse a normalized trusted_proxies setting; cached per setting value."""
    if not isinstance(raw, str) or not raw.strip():
        return ()
    cached = _proxy_networks.get(raw)
    if cached is None:
        import ipaddress
        try:
            cached = tuple(ipaddress.ip_network(entry.strip(), strict=False)
                           for entry in raw.split(",") if entry.strip())
        except ValueError:
            return ()
        if len(_proxy_networks) > 8:
            _proxy_networks.clear()
        _proxy_networks[raw] = cached
    return cached


def client_meta(scope, trusted_proxies):
    """(client_ip, user_agent) for the audit record.

    Forwarded headers count only when the direct peer is a trusted proxy;
    otherwise they are ignored so clients cannot spoof their address.
    """
    headers = {}
    forwarded: list[str] = []
    for key, value in scope.get("headers") or []:
        name = key.decode("latin-1").lower() if isinstance(key, (bytes, bytearray)) else str(key).lower()
        clean = value.decode("latin-1", "replace").strip() if isinstance(value, (bytes, bytearray)) else str(value).strip()
        if name == "x-forwarded-for":
            # A trusted proxy may append its hop as a separate header field;
            # combine the fields in order before walking the chain.
            if clean:
                forwarded.append(clean)
        elif name in _META_HEADERS and name not in headers:
            headers[name] = clean
    client = scope.get("client")
    remote = client[0] if client and isinstance(client[0], str) else None

    def valid_ip(candidate: str | None) -> str | None:
        try:
            return str(ipaddress.ip_address(candidate)) if candidate else None
        except ValueError:
            return None

    remote_ip = valid_ip(remote)
    remote_obj = ipaddress.ip_address(remote_ip) if remote_ip else None
    networks = _trusted_networks(trusted_proxies)
    ip = remote
    if remote_obj is not None and any(remote_obj in network for network in networks):
        hops = [hop.strip() for hop in (",".join(forwarded)).split(",") if hop.strip()][-32:]
        chosen = None
        broken = False
        for hop in reversed(hops):
            hop_ip = valid_ip(hop)
            if hop_ip is None:
                # A malformed hop breaks the chain; never fall back to the
                # client-controlled leftmost entry in that case.
                broken = True
                break
            chosen = hop_ip
            if not any(ipaddress.ip_address(hop_ip) in network for network in networks):
                break
        if chosen is None or broken:
            chosen = valid_ip(headers.get("x-real-ip"))
        ip = chosen or remote
    return ip, safe_agent(headers.get("user-agent"))


def _mapping(value):
    return value if isinstance(value, dict) else {}


def normalize_usage(usage):
    """Preserve provider usage counters and known zeroes without inventing totals or billing credits."""
    usage = _mapping(usage)
    result = {}
    aliases = {"input_tokens": ("input_tokens", "prompt_tokens"),
               "output_tokens": ("output_tokens", "completion_tokens"),
               "total_tokens": ("total_tokens",), "credit": ("credit",)}
    for key, names in aliases.items():
        for name in names:
            value = number(usage.get(name))
            if value is not None:
                result[key] = value
                break
    details = cache_details(usage)
    if "cached_tokens" in details:
        result["cache_read_tokens"] = details["cached_tokens"]
    if "cache_write_tokens" in details:
        result["cache_creation_tokens"] = details["cache_write_tokens"]
    reasoning = [usage.get(key) for key in ("reasoning_tokens", "reasoning", "completion_thinking_tokens")]
    reasoning.extend(_mapping(usage.get(key)).get("reasoning_tokens")
                     for key in ("output_tokens_details", "completion_tokens_details"))
    known = [n for value in reasoning if (n := number(value)) is not None]
    if known:
        result["reasoning_tokens"] = max(known)
    return result


@dataclass
class _Observation:
    record: dict
    monotonic_start: float
    attempts: list = field(default_factory=list)
    failed: bool = False
    failure_seq: int = 0
    terminal: bool = False
    body_finished: bool = False
    status: int | None = None
    streaming: bool = False
    discarded: bool = False
    first_token_ms: float | None = None
    usage_priority: dict = field(default_factory=dict)
    usage_sources: dict = field(default_factory=dict)
    messages_wire_input: dict = field(default_factory=dict)
    parser_dropped: int = 0

    def fail(self, code):
        self.failed = True
        self.failure_seq += 1
        self.record["error_code"] = safe_label(code, 80) or "upstream_error"

    def usage(self, value, source, priority, *, messages_wire=False):
        fields = normalize_usage(value)
        if messages_wire:
            # Messages deltas are cumulative snapshots that can omit unchanged input parts.
            parts = self.messages_wire_input
            if (net := number(_mapping(value).get("input_tokens"))) is not None:
                parts["input_tokens"] = net
            for key in ("cache_read_tokens", "cache_creation_tokens"):
                if key in fields:
                    parts[key] = fields[key]
            if "input_tokens" in parts:
                fields["input_tokens"] = sum(parts.values())
        for key, counter in fields.items():
            if priority >= self.usage_priority.get(key, -1):
                self.record[key] = counter
                self.usage_priority[key] = priority
                self.usage_sources[key] = source
        if fields:
            sources = set(self.usage_sources.values())
            self.record["usage_source"] = next(iter(sources)) if len(sources) == 1 else "mixed"
            self.record["usage_sources"] = dict(self.usage_sources)

    def output(self):
        if self.streaming and self.first_token_ms is None:
            self.first_token_ms = (time.monotonic() - self.monotonic_start) * 1000

    def payload(self, value, source):
        value = _mapping(value)
        kind = value.get("type")
        error = value.get("error")
        if error is not None or kind in ("error", "response.failed", "response.incomplete"):
            error = _mapping(error)
            self.fail(error.get("code") or error.get("type") or kind or "upstream_error")
        response = _mapping(value.get("response"))
        if response.get("status") in ("failed", "incomplete", "cancelled"):
            self.fail("response_" + response["status"])
        if response.get("error"):
            self.fail(_mapping(response["error"]).get("code") or "upstream_error")
        for item in (value, response, _mapping(value.get("message"))):
            usage = item.get("usage")
            # The gateway starts Messages streams before it receives any measured counts.
            placeholder = kind == "message_start" and usage == {"input_tokens": 0, "output_tokens": 0}
            if usage is not None and not placeholder:
                self.usage(usage, source, 1, messages_wire=self.record.get("protocol") == "messages")
            model = safe_label(item.get("model"))
            if model and not self.record.get("public_model"):
                self.record["public_model"] = model
        if kind in ("message_stop", "response.completed"):
            self.terminal = True
        if kind in ("response.output_text.delta", "response.reasoning_text.delta", "response.reasoning_summary_text.delta", "response.function_call_arguments.delta") and value.get("delta"):
            self.output()
        if kind == "content_block_delta":
            delta = _mapping(value.get("delta"))
            if any(delta.get(key) for key in ("text", "thinking", "partial_json")):
                self.output()
        choices = value.get("choices")
        if isinstance(choices, list):
            for choice in choices[:16]:
                choice = _mapping(choice)
                if choice.get("finish_reason") is not None:
                    self.terminal = True
                delta = _mapping(choice.get("delta"))
                meaningful = any(delta.get(key) for key in ("content", "reasoning_content", "reasoning"))
                calls = delta.get("tool_calls")
                functions = [_mapping(delta.get("function_call"))]
                if isinstance(calls, list):
                    functions += [_mapping(_mapping(call).get("function")) for call in calls[:16]]
                if meaningful or any(call.get("name") or call.get("arguments") for call in functions):
                    self.output()


def observe_discard():
    """Drop the current observation at submit time; for housekeeping traffic that must not pollute stats."""
    observation = _current.get()
    if observation is not None:
        observation.discarded = True


def observe_stream_mode(mode):
    """Attach one allowlisted request marker without consuming bounded attempt diagnostics."""
    observation = _current.get()
    if observation is not None and mode in ("compatible", "realtime"):
        observation.record["stream_mode"] = mode


def observe_responses_projection(stats):
    """Record non-sensitive Responses projection counters for audit details."""
    observation = _current.get()
    if observation is None or not isinstance(stats, dict):
        return
    mode = stats.get("mode")
    if mode in ("balanced", "passthrough"):
        observation.record["responses_projection_mode"] = mode
    observation.record["responses_projection_max_bytes"] = number(stats.get("max_item_bytes"))
    observation.record["responses_truncated_items"] = number(stats.get("truncated_items"))


def observe_route(public_model, upstream_model, profile, credential):
    observation = _current.get()
    if observation is not None:
        for key, value in (("public_model", public_model), ("upstream_model", upstream_model),
                           ("profile", profile), ("credential", credential)):
            clean = safe_label(value)
            if clean is not None:
                observation.record[key] = clean


def observe_usage(usage):
    observation = _current.get()
    if observation is not None:
        observation.usage(usage, "upstream_hook", 2)


def _append_attempt(observation, entry):
    if len(observation.attempts) < 32:
        observation.attempts.append(entry)
    else:
        # Reserve the last slot for a bounded overflow marker, not an unbounded trace.
        previous = observation.attempts[-1]
        dropped = previous.get("dropped", 0) + 1 if previous.get("stage") == "attempts_truncated" else 2
        observation.attempts[-1] = safe_attempt({"stage": "attempts_truncated", "dropped": dropped})


def observe_attempt(stage, **safe_metadata):
    observation = _current.get()
    if observation is not None:
        context = current_context()
        metadata = context.attempt_metadata() if context is not None else {}
        _append_attempt(observation, safe_attempt({**metadata, **safe_metadata, "stage": stage}))


@contextmanager
def observe_nested(model):
    """Run a gateway-internal upstream call without touching the request's own fields.

    Inside, every observe_* call lands on a temporary child observation; on exit
    the enclosing request gets one ``server_tool`` attempt summarizing it. Without
    an enclosing observation this is a no-op.
    """
    parent = _current.get()
    if parent is None:
        yield
        return
    child = _Observation({}, time.monotonic())
    token = _current.set(child)
    error = None
    try:
        yield
    except BaseException as exc:
        error = exc
        raise
    finally:
        _current.reset(token)
        tries = [entry for entry in child.attempts if entry.get("stage") == "upstream_attempt"]
        failed = child.failed or error is not None
        entry = {"stage": "server_tool", "model": model,
                 "outcome": "error" if failed else "success",
                 "profile": child.record.get("profile"),
                 "credential": child.record.get("credential"),
                 "attempt": len(tries),
                 "duration_ms": (time.monotonic() - child.monotonic_start) * 1000,
                 "status_code": next((item["status_code"] for item in reversed(child.attempts)
                                      if "status_code" in item), None),
                 "upstream_request_id": tries[-1].get("upstream_request_id") if tries else None}
        if failed:
            entry["error_code"] = child.record.get("error_code") or type(error).__name__
        _append_attempt(parent, safe_attempt(entry))


def observe_failure(code):
    """Record a failure and return its sequence number for scoped recovery."""
    observation = _current.get()
    if observation is None:
        return None
    observation.fail(code)
    return observation.failure_seq


def observe_failure_seq():
    """Return the current failure sequence, or zero when no failure exists."""
    observation = _current.get()
    return observation.failure_seq if observation is not None else None


def observe_recovery(through=None):
    """Mark a matching failure recovered while retaining attempts and any newer failure."""
    observation = _current.get()
    if observation is None or not observation.failed:
        return
    if through is not None and observation.failure_seq != through:
        return
    code = observation.record.get("error_code") or "upstream_error"
    observation.failed = False
    observation.record["error_code"] = None
    observe_attempt("failover_recovered", code=code)


class _Parser:
    def __init__(self, observation):
        self.observation = observation
        self.buffer = bytearray()
        self.event_data = bytearray()
        self.discard_line = False
        self.discard_event = False
        self.json_oversized = False

    def _decode(self, raw, source):
        if raw.strip() == b"[DONE]":
            self.observation.terminal = True
            return
        try:
            self.observation.payload(json.loads(raw), source)
        except (ValueError, UnicodeError, RecursionError):
            # Malformed payload is not copied into an error record.
            self.observation.parser_dropped += 1

    def _line(self, line):
        line = line.rstrip(b"\r")
        if not line:
            if self.event_data and not self.discard_event:
                self._decode(self.event_data, "wire_sse")
            self.event_data.clear()
            self.discard_event = False
        elif line.startswith(b"event:"):
            if line[6:].strip() in (b"error", b"response.failed", b"response.incomplete"):
                self.observation.fail("sse_error")
        elif line.startswith(b"data:") and not self.discard_event:
            data = line[5:].lstrip(b" ")
            if len(self.event_data) + len(data) + 1 > _PARSE_LIMIT:
                self.event_data.clear()
                self.discard_event = True
                self.observation.parser_dropped += 1
            else:
                if self.event_data:
                    self.event_data.extend(b"\n")
                self.event_data.extend(data)

    def feed(self, body, final=False):
        if not self.observation.streaming:
            if not self.json_oversized:
                if len(self.buffer) + len(body) > _PARSE_LIMIT:
                    self.buffer.clear()
                    self.json_oversized = True
                    self.observation.parser_dropped += 1
                else:
                    self.buffer.extend(body)
            if final and self.buffer:
                self._decode(self.buffer, "wire_json")
                self.buffer.clear()
            return
        # Scan without split(): a huge incoming chunk cannot create a huge list
        # or retained copy. Only a bounded partial line/event survives a send.
        position = 0
        while position < len(body):
            end = body.find(b"\n", position)
            stop = len(body) if end == -1 else end
            if not self.discard_line:
                if len(self.buffer) + stop - position > _PARSE_LIMIT:
                    self.buffer.clear()
                    self.discard_line = self.discard_event = True
                    self.event_data.clear()
                    self.observation.parser_dropped += 1
                else:
                    self.buffer.extend(body[position:stop])
            if end == -1:
                break
            if not self.discard_line:
                self._line(self.buffer)
            self.buffer.clear()
            self.discard_line = False
            position = end + 1
        if final:
            if self.buffer and not self.discard_line:
                self._line(self.buffer)
            self._line(b"")
            self.buffer.clear()


class AuditMiddleware:
    def __init__(self, app, config):
        self.app = app
        self.config = config
        if isinstance(config, AuditStore) or callable(getattr(config, "record_request", None)):
            self.store = config
        elif isinstance(config, dict):
            self.store = config.get("audit_store", config.get("store"))
        else:
            self.store = getattr(config, "audit_store", getattr(config, "store", None))
        self.observation_failures = 0
        self._pending = set()

    def _fault(self):
        self.observation_failures += 1
        if self.store is not None:
            try:
                self.store.note_failure()
            except Exception:
                pass  # Local counter still exposes stores without health support.

    async def drain(self):
        """Await shielded submissions and the store queue before shutdown."""
        while self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)
        drain = getattr(self.store, "drain", None)
        if drain is not None:
            await asyncio.to_thread(drain)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "lifespan":
            async def lifespan_receive():
                message = await receive()
                if message.get("type") == "lifespan.shutdown":
                    await self.drain()
                return message
            await self.app(scope, lifespan_receive, send)
            return
        if (self.store is None or scope.get("type") != "http" or scope.get("method") != "POST"
                or scope.get("path") not in PATHS):
            await self.app(scope, receive, send)
            return
        started, monotonic_start = time.time(), time.monotonic()
        principal = (scope.get("state") or {}).get("api_principal")
        observation = _Observation({"id": ensure_context(scope, self.config).request_id, "epoch": -1,
                                    "detail_generation": -1, "started_at": started,
                                    "protocol": PATHS[scope["path"]],
                                    "api_key": getattr(principal, "id", None),
                                    **{key: None for key in METRICS}}, monotonic_start)
        observation.record.update(zip(("client_ip", "user_agent"),
                                      client_meta(scope, self.config.get("trusted_proxies")
                                                  if isinstance(self.config, dict) else None)))
        token = _current.set(observation)
        parser = _Parser(observation)
        cancelled = False

        async def observed_receive():
            message = await receive()
            # Ignore disconnect events synthesized after the response body is complete.
            if message.get("type") == "http.disconnect" and not observation.body_finished:
                nonlocal cancelled
                cancelled = True
            return message

        async def observed_send(message):
            # Observe only after successful delivery; never mutate the message.
            try:
                await send(message)
            except OSError:
                nonlocal cancelled
                cancelled = True
                raise
            try:
                if message.get("type") == "http.response.start":
                    observation.status = message.get("status")
                    observation.streaming = any(
                        key.lower() == b"content-type" and b"text/event-stream" in value.lower()
                        for key, value in message.get("headers", []))
                elif message.get("type") == "http.response.body":
                    final = not message.get("more_body", False)
                    parser.feed(message.get("body", b""), final)
                    if final:
                        observation.body_finished = True
            except Exception:
                self._fault()

        try:
            ticket_task = asyncio.create_task(asyncio.to_thread(self.store.ticket))
            try:
                observation.record.update(await asyncio.shield(ticket_task))
            except asyncio.CancelledError:
                # A disconnect during ticket acquisition is still one terminal
                # request, not an invisible gap before the observation context.
                try:
                    observation.record.update(await asyncio.shield(ticket_task))
                except Exception:
                    self._fault()
                raise
            except Exception:
                self._fault()
            await self.app(scope, observed_receive, observed_send)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except BaseException:
            observation.fail("application_error")
            raise
        finally:
            _current.reset(token)
            if not observation.discarded:
                await self._submit(observation, monotonic_start, cancelled)

    async def _submit(self, observation, monotonic_start, cancelled):
        if not observation.body_finished and not cancelled and not observation.failed:
            observation.fail("incomplete_response")
        if observation.streaming and not observation.terminal and not cancelled and not observation.failed:
            observation.fail("incomplete_stream")
        outcome = "cancelled" if cancelled else (
            "error" if observation.failed or not observation.status or observation.status >= 400 else "success")
        observation.record.update(status_code=observation.status, outcome=outcome,
                                  streaming=observation.streaming,
                                  duration_ms=(time.monotonic() - monotonic_start) * 1000,
                                  first_token_ms=observation.first_token_ms,
                                  attempts=observation.attempts)
        if observation.parser_dropped:
            observation.record["attempts"] = observation.attempts + [{"stage": "observer", "code": "bounded_parse_skipped"}]
        # Shield one bounded store operation from client cancellation.
        # Accepted audit jobs are drained by AuditStore during shutdown.
        task = asyncio.create_task(asyncio.to_thread(self.store.record_request, observation.record))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # The thread continues; retain the task and consume its error.
            task.add_done_callback(self._submission_done)
            raise
        except Exception:
            self._fault()

    def _submission_done(self, task):
        try:
            task.result()
        except BaseException:
            self._fault()
