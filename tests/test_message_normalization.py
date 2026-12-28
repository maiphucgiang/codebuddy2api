"""Verify international image-run normalization without changing domestic requests or replay policy."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
from fastapi import HTTPException
import converter as gateway
from app.message_normalization import backfill_reasoning, clean_empty_content, merge_intl_user_images
from app.request_context import RequestContext
import test_api_flow as fixtures
from test_model_capabilities import IMAGE, image_payload, model


def user(content, **extras):
    return {"role": "user", "content": content, **extras}


def images(body):
    return [part for message in body["messages"] if isinstance(message.get("content"), list)
            for part in message["content"] if part.get("type") == "image_url"]


class NormalizationTests(unittest.TestCase):
    def test_first_middle_last_and_multiple_images_keep_order_and_original_bytes(self):
        for position in range(3):
            messages = [user("first"), user("second"), user("third")]
            messages[position]["content"] = [{"type": "text", "text": "before"}, deepcopy(IMAGE),
                                              {"type": "text", "text": "after"}]
            body = {"messages": messages}
            original = deepcopy(body)
            for profile in ("intl-cli", "intl-work"):
                result, runs, removed = merge_intl_user_images(body, profile)
                self.assertEqual((runs, removed), (1, 2))
                self.assertEqual(images(result), images(original))
                self.assertEqual(len(result["messages"]), 1)
                self.assertEqual(body, original)
                blocks = result["messages"][0]["content"]
                texts = [part["text"] for part in blocks if part.get("type") == "text"]
                self.assertFalse(any(not text.strip() for text in texts))
                expected_texts = [part["text"] for item in original["messages"]
                                  for part in ([{"type": "text", "text": item["content"]}]
                                               if isinstance(item["content"], str) else item["content"])
                                  if part.get("type") == "text"]
                self.assertEqual("\n\n".join(texts), "\n\n".join(expected_texts))
                expected_blocks = []
                pending_text = []
                for item in original["messages"]:
                    parts_list = ([{"type": "text", "text": item["content"]}]
                                  if isinstance(item["content"], str) else item["content"])
                    for part in parts_list:
                        if part.get("type") == "text" and part.get("text", "").strip():
                            pending_text.append(part["text"])
                        elif part.get("type") == "text":
                            continue
                        else:
                            if pending_text:
                                expected_blocks.append({"type": "text", "text": "\n\n".join(pending_text)})
                                pending_text = []
                            expected_blocks.append(deepcopy(part))
                if pending_text:
                    expected_blocks.append({"type": "text", "text": "\n\n".join(pending_text)})
                self.assertEqual(blocks, expected_blocks)
                next(part for part in blocks if part["type"] == "image_url")["image_url"]["detail"] = "high"
                self.assertEqual(body, original)
        body = {"messages": [user([deepcopy(IMAGE)]), user([deepcopy(IMAGE)])]}
        self.assertEqual(len(images(merge_intl_user_images(body, "intl-work")[0])), 2)

    def test_merged_runs_omit_blank_text_and_join_adjacent_text(self):
        body = {"messages": [
            user("alpha"),
            user([{"type": "text", "text": "beta"}, deepcopy(IMAGE)]),
            user(""),
            user([{"type": "text", "text": "   "}, deepcopy(IMAGE)]),
            user([{"type": "text", "text": "omega"}]),
        ]}
        original = deepcopy(body)
        for profile in ("intl-cli", "intl-work"):
            result, runs, removed = merge_intl_user_images(body, profile)
            self.assertEqual((runs, removed), (1, 4))
            merged = result["messages"]
            self.assertEqual(len(merged), 1)
            blocks = merged[0]["content"]
            self.assertEqual(images(result), images(original))
            texts = [part["text"] for part in blocks if part.get("type") == "text"]
            self.assertTrue(all(text.strip() for text in texts))
            self.assertEqual(texts, ["alpha\n\nbeta", "omega"])
            self.assertEqual(body, original)
        self.assertEqual(blocks, [{"type": "text", "text": "alpha\n\nbeta"},
                                  deepcopy(IMAGE), deepcopy(IMAGE),
                                  {"type": "text", "text": "omega"}])
        cached = {"type": "text", "text": "cached", "cache_control": {"type": "ephemeral"}}
        with_meta = {"messages": [
            user([{"type": "text", "text": "first"}, deepcopy(cached)]),
            user([{"type": "text", "text": "last"}, deepcopy(IMAGE)]),
        ]}
        merged_meta, runs, _ = merge_intl_user_images(with_meta, "intl-work")
        self.assertEqual(runs, 1)
        self.assertEqual(merged_meta["messages"][0]["content"], [
            {"type": "text", "text": "first"}, cached,
            {"type": "text", "text": "last"}, deepcopy(IMAGE),
        ])
        self.assertIsNot(merged_meta["messages"][0]["content"][1], cached)
        only_images = {"messages": [user([deepcopy(IMAGE)]), user([deepcopy(IMAGE)])]}
        merged_only, runs, _ = merge_intl_user_images(only_images, "intl-work")
        self.assertEqual(runs, 1)
        self.assertEqual(merged_only["messages"][0]["content"], [IMAGE, IMAGE])

    def test_domestic_and_text_only_runs_are_unchanged(self):
        body = {"messages": [user([deepcopy(IMAGE)]), user("question")]}
        for profile in ("cn-cli", "cn-work", None):
            self.assertIs(merge_intl_user_images(body, profile)[0], body)
        text = {"messages": [user("a"), user("b")]}
        self.assertIs(merge_intl_user_images(text, "intl-cli")[0], text)

    def test_system_assistant_and_tool_boundaries_are_not_crossed(self):
        for role in ("system", "assistant", "tool"):
            body = {"messages": [user([deepcopy(IMAGE)]), {"role": role, "content": "boundary"}, user("question")]}
            self.assertIs(merge_intl_user_images(body, "intl-work")[0], body)

    def test_conflicting_message_attributes_and_unrepresentable_content_are_rejected(self):
        for second in (user("text", name="different"), user("text"), user(None, name="same"), user([3], name="same")):
            body = {"messages": [user([deepcopy(IMAGE)], name="same"), second]}
            with self.assertRaises(HTTPException) as error:
                merge_intl_user_images(body, "intl-work")
            self.assertEqual(error.exception.status_code, 400)
            self.assertNotIn("different", str(error.exception.detail))
        body = {"messages": [user([deepcopy(IMAGE)], name="same"), user("text", name="same")]}
        self.assertEqual(merge_intl_user_images(body, "intl-work")[0]["messages"][0]["name"], "same")

    def test_session_fingerprint_remains_bound_to_original_input(self):
        body = {"messages": [user([deepcopy(IMAGE)]), user("question")]}
        context = RequestContext("chat", "scoped")
        context.bind_session(body, body["messages"])
        key = context.session_key
        routed = merge_intl_user_images(body, "intl-work")[0]
        context.bind_session(body, routed["messages"])
        self.assertEqual(key, context.session_key)


    def test_clean_empty_content_removes_only_rejected_shapes(self):
        tool_calls = [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
        messages = [
            {"role": "system", "content": ""},
            {"role": "system", "content": "keep rules"},
            {"role": "assistant", "content": "", "reasoning_content": "thought"},
            {"role": "assistant", "content": None},
            {"role": "system", "content": []},
            {"role": "assistant", "content": [], "reasoning_content": "x"},
            {"role": "assistant", "content": "", "function_call": {"name": "legacy_f", "arguments": "{}"}},
            {"role": "function", "name": "legacy_f", "content": "ok"},
            {"role": "assistant", "content": None, "tool_calls": tool_calls},
            {"role": "tool", "tool_call_id": "c1", "content": ""},
            {"role": "user", "content": [
                {"type": "text", "text": ""},
                deepcopy(IMAGE),
                {"type": "text", "text": " "},
            ]},
            {"role": "user", "content": [{"type": "text", "text": ""}]},
            {"role": "assistant", "content": [{"type": "text", "text": ""}], "tool_calls": tool_calls},
            {"role": "user", "content": ""},
            {"role": "assistant", "content": [{"type": "text", "text": ""}]},
            {"role": "assistant", "content": "", "reasoning": ""},
        ]
        original = deepcopy(messages)
        out = clean_empty_content(messages)
        self.assertEqual(messages, original)
        expected = [
            {"role": "system", "content": "keep rules"},
            {"role": "assistant", "content": "", "reasoning_content": "thought"},
            {"role": "assistant", "content": [], "reasoning_content": "x"},
            {"role": "assistant", "content": "", "function_call": {"name": "legacy_f", "arguments": "{}"}},
            {"role": "function", "name": "legacy_f", "content": "ok"},
            {"role": "assistant", "content": None, "tool_calls": tool_calls},
            {"role": "tool", "tool_call_id": "c1", "content": ""},
            {"role": "user", "content": [deepcopy(IMAGE), {"type": "text", "text": " "}]},
            {"role": "user", "content": ""},
            {"role": "assistant", "content": None, "tool_calls": tool_calls},
            {"role": "user", "content": ""},
        ]
        self.assertEqual(out, expected)
        self.assertIs(clean_empty_content(out), out)
        degenerate = [{"role": "assistant", "content": ""}]
        self.assertEqual(clean_empty_content(degenerate), [])

    def test_clean_empty_content_keeps_reasoning_only_turns_with_cleaned_blocks(self):
        messages = [
            {"role": "assistant", "content": [{"type": "text", "text": ""}], "reasoning_content": "rc"},
            {"role": "assistant", "content": [{"type": "text", "text": ""}], "reasoning": "r"},
        ]
        out = clean_empty_content(messages)
        self.assertEqual(out, [
            {"role": "assistant", "content": None, "reasoning_content": "rc"},
            {"role": "assistant", "content": None, "reasoning": "r"},
        ])

    def test_backfill_reasoning_moves_only_missing_empty_or_null_assistant_reasoning(self):
        messages = [
            {"role": "assistant", "content": "a", "reasoning": "EXPLICIT", "reasoning_content": "RC_KEEP"},
            {"role": "assistant", "content": "b", "reasoning": "", "reasoning_content": "FILL_EMPTY"},
            {"role": "assistant", "content": "c", "reasoning": None, "reasoning_content": "FILL_NULL"},
            {"role": "assistant", "content": None, "reasoning_content": "ONLY_RC"},
            {"role": "assistant", "content": "d", "reasoning_content": ""},
            {"role": "assistant", "content": "e"},
            {"role": "user", "content": "u", "reasoning_content": "user_rc"},
            {"role": "assistant", "content": "f", "reasoning": {}, "reasoning_content": "KEEP_INVALID_DICT"},
            {"role": "assistant", "content": "g", "reasoning": False, "reasoning_content": "KEEP_FALSE"},
            {"role": "assistant", "content": "h", "reasoning": 0, "reasoning_content": "KEEP_ZERO"},
            {"role": "assistant", "content": "i", "reasoning": ["x"], "reasoning_content": "KEEP_LIST"},
        ]
        original = deepcopy(messages)
        out = backfill_reasoning(messages)
        self.assertEqual(messages, original)
        self.assertIsNot(out, messages)
        self.assertEqual(out[0], messages[0])
        for idx, expected in ((1, "FILL_EMPTY"), (2, "FILL_NULL"), (3, "ONLY_RC")):
            self.assertEqual(out[idx]["reasoning"], expected)
            self.assertNotIn("reasoning_content", out[idx])
        self.assertEqual(out[4:7], messages[4:7])
        self.assertEqual(out[7:], messages[7:])
        self.assertIs(backfill_reasoning(out), out)
        passthrough = [{"role": "user", "content": "only user"}]
        self.assertIs(backfill_reasoning(passthrough), passthrough)

    def test_upstream_chat_body_backfills_wire_only_and_strips_private_keys(self):
        body: dict = {
            "model": "kimi-k3.2-flash",
            "_private": {"keep": False},
            "_request_policy_test": {"budget": 1},
            "messages": [
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "", "reasoning_content": "thought"},
                {"role": "user", "content": "q2"},
            ],
        }
        body[gateway._REQUEST_POLICY_KEY] = object()
        original = deepcopy(body["messages"])
        wire = gateway._upstream_chat_body(body)
        self.assertEqual(body["messages"], original)
        self.assertFalse(any(isinstance(k, str) and k.startswith("_") for k in wire))
        wire_assistant = next(m for m in wire["messages"] if m["role"] == "assistant")
        self.assertEqual(wire_assistant["reasoning"], "thought")
        self.assertNotIn("reasoning_content", wire_assistant)
        self.assertEqual(wire_assistant["content"], "")
        self.assertNotIn("reasoning", wire["messages"][0])

    def test_backfilled_reasoning_counts_toward_request_size_budget(self):
        stripped = {
            "model": "kimi-k3.2-flash",
            "messages": [
                {"role": "user", "content": "q"},
                {"role": "assistant", "content": "thinking text"},
                {"role": "user", "content": "next"},
            ],
        }
        body = deepcopy(stripped)
        body["messages"][1]["reasoning_content"] = "长思考内容" * 500
        stripped_size = gateway._guard_request_size(stripped)
        wire_size = gateway._guard_request_size(body)
        self.assertGreater(wire_size, stripped_size + 1000)
        encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        expected_wire = gateway._upstream_chat_body(body)
        expected_assistant = expected_wire["messages"][1]
        self.assertEqual(expected_assistant["reasoning"], "长思考内容" * 500)
        self.assertNotIn("reasoning_content", expected_assistant)
        self.assertEqual(wire_size, len(encoder.encode(expected_wire).encode("utf-8")))
        double_body = deepcopy(body)
        double_body["messages"][1]["reasoning"] = double_body["messages"][1]["reasoning_content"]
        double_size = len(encoder.encode(double_body).encode("utf-8"))
        self.assertGreater(double_size, wire_size)
        limit = (wire_size + double_size) // 2
        with patch.dict(gateway.CONFIG, {"max_request_bytes": limit}):
            self.assertEqual(gateway._guard_request_size(body), wire_size)
            with self.assertRaises(HTTPException) as ctx:
                gateway._guard_request_size(double_body)
            self.assertEqual(ctx.exception.status_code, 413)
            detail = getattr(ctx.exception, "detail")
            self.assertIsInstance(detail, dict)
            self.assertEqual(detail["error"]["code"], "request_too_large")

class EndpointTests(fixtures.GatewayFixture, unittest.TestCase):
    def test_three_protocols_both_modes_only_international_bodies_are_merged(self):
        for profile in fixtures.fixtures.PROFILES:
            self.fx.configure(profiles=(profile,))
            self.fx.account_catalogs({profile: [model()]})
            for protocol in fixtures.fixtures.GENERATIONS:
                for stream in (False, True):
                    with self.subTest(profile=profile, protocol=protocol, stream=stream):
                        body = image_payload(self.fx, protocol, stream=stream)
                        key = "input" if protocol == "responses" else "messages"
                        body[key].append(user("question"))
                        original = deepcopy(body)
                        self.fx.post_ok(protocol, body, {profile})
                        sent = fixtures.request_json(self.fx.requests[-1])
                        self.assertEqual(sum(m["role"] == "user" for m in sent["messages"]), 1 if profile.startswith("intl") else 2)
                        self.assertEqual(len(images(sent)), 1)
                        self.assertEqual(body, original)
                        self.assertEqual(self.fx.pool._capacity._counts, {})

    def test_guard_off_does_not_disable_image_normalization(self):
        self.fx.configure(profiles=("intl-work",))
        body = image_payload(self.fx, "chat/completions")
        body["messages"].append(user("question"))
        with patch.dict(gateway.CONFIG, model_capability_guard=False):
            self.fx.post_ok("chat/completions", body, {"intl-work"})
        self.assertEqual(sum(m["role"] == "user" for m in fixtures.request_json(self.fx.requests[-1])["messages"]), 1)

    def test_workbuddy_existing_or_prepend_system_is_not_duplicated(self):
        for mode in ("empty", "prepend"):
            for caller_system in (None, "client rules"):
                with self.subTest(mode=mode, caller_system=caller_system):
                    self.fx.configure(profiles=("intl-work",))
                    self.fx.account_catalogs({"intl-work": [model()]})
                    self.fx.requests.clear()
                    with patch.dict(gateway.CONFIG, prompt_mode=mode):
                        body = image_payload(self.fx, "chat/completions")
                        if caller_system is not None:
                            body["messages"].insert(0, {"role": "system", "content": caller_system})
                        self.fx.post_ok("chat/completions", body, {"intl-work"})
                    sent = fixtures.request_json(self.fx.requests[-1])
                    systems = [m for m in sent["messages"] if m["role"] == "system"]
                    self.assertEqual(sent["messages"][0]["role"], "system")
                    if mode == "empty":
                        expected = "You are a helpful assistant." if caller_system is None else "client rules"
                        self.assertEqual(systems, [{"role": "system", "content": expected}])
                    else:
                        self.assertNotIn("You are a helpful assistant.",
                                         [m.get("content") for m in systems])
                        self.assertIn("You are WorkBuddy", systems[0]["content"])
                        self.assertEqual(len(systems), 2 if caller_system is not None else 1)
                        if caller_system is not None:
                            self.assertEqual(systems[-1]["content"], "client rules")


    def test_workbuddy_missing_system_adds_minimal_system_across_protocols(self):
        for profile in ("cn-work", "intl-work"):
            self.fx.configure(profiles=(profile,))
            self.fx.account_catalogs({profile: [model()]})
            for protocol in fixtures.fixtures.GENERATIONS:
                for stream in (False, True):
                    with self.subTest(profile=profile, protocol=protocol, stream=stream):
                        self.fx.requests.clear()
                        with patch.dict(gateway.CONFIG, prompt_mode="empty"):
                            self.fx.post_ok(protocol, image_payload(self.fx, protocol, stream=stream), {profile})
                        sent = fixtures.request_json(self.fx.requests[-1])
                        self.assertEqual(sent["messages"][0],
                                         {"role": "system", "content": "You are a helpful assistant."})
                        systems = [m for m in sent["messages"] if m["role"] == "system"]
                        self.assertEqual(len(systems), 1)


    def test_workbuddy_minimal_system_rechecks_size_budget_and_releases_lease(self):
        for profile in ("cn-work", "intl-work"):
            self.fx.configure(profiles=(profile,))
            self.fx.account_catalogs({profile: [model()]})
            with self.subTest(profile=profile):
                self.fx.requests.clear()
                body = {"model": "shared-model", "messages": [{"role": "user", "content": "hi"}]}
                prepared = gateway._prepare_chat_body(deepcopy(body))
                limit = gateway._guard_request_size(prepared) + 4
                self.assertLess(gateway._guard_request_size(prepared), limit)
                routed = gateway.ensure_channel_system_body(prepared, profile)
                self.assertGreater(gateway._guard_request_size(routed), limit)
                with patch.dict(gateway.CONFIG, {"max_request_bytes": limit, "prompt_mode": "empty"}):
                    response = self.fx.client.post("/v1/chat/completions", json=body)
                self.assertEqual(response.status_code, 413, response.text)
                self.assertEqual(self.fx.requests, [])
                self.assertEqual(self.fx.pool._capacity._counts, {})

    def test_all_empty_history_returns_local_400_and_releases_lease(self):
        self.fx.configure(profiles=("intl-work",))
        self.fx.account_catalogs({"intl-work": [model(id="kimi-k3.2-flash")]})
        self.fx.requests.clear()
        body = {"model": "kimi-k3.2-flash",
                "messages": [{"role": "system", "content": ""}, {"role": "assistant", "content": []}]}
        with patch.dict(gateway.CONFIG, prompt_mode="empty"):
            response = self.fx.client.post("/v1/chat/completions", json=body)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["error"]["code"], "empty_messages_after_cleanup")
        self.assertEqual(self.fx.requests, [])
        self.assertEqual(self.fx.pool._capacity._counts, {})

    def test_three_protocols_keep_reasoning_turns_and_backfill_wire_reasoning(self):
        for profile in ("cn-cli", "intl-work"):
            catalog = [model(id="kimi-k3.2-flash"), model()]
            self.fx.configure(profiles=(profile,), tables={profile: catalog})
            self.fx.account_catalogs({profile: catalog})
            for model_id in ("kimi-k3.2-flash", "shared-model"):
                for protocol in fixtures.fixtures.GENERATIONS:
                    for stream in (False, True):
                        with self.subTest(profile=profile, model=model_id, protocol=protocol, stream=stream):
                            self.fx.requests.clear()
                            body = image_payload(self.fx, protocol, stream=stream)
                            body["model"] = model_id
                            key = "input" if protocol == "responses" else "messages"
                            if protocol == "chat/completions":
                                ghost = {"role": "assistant", "content": "", "reasoning_content": "thought"}
                            elif protocol == "messages":
                                ghost = {"role": "assistant", "content": [{"type": "thinking", "thinking": "thought"}]}
                            else:
                                ghost = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thought"}]}
                            image_item = body[key][0]
                            if model_id == "kimi-k3.2-flash":
                                empty_text = {"type": "input_text", "text": ""} if protocol == "responses" else {"type": "text", "text": ""}
                                tail_text = {"type": "input_text", "text": "after"} if protocol == "responses" else {"type": "text", "text": "after"}
                                user_tail = {"role": "user", "content": [empty_text, tail_text]}
                            else:
                                user_tail = {"role": "user", "content": "after"}
                            body[key] = [ghost, image_item, user_tail]
                            original = deepcopy(body)
                            self.fx.post_ok(protocol, body, {profile})
                            self.assertEqual(body, original)
                            sent = fixtures.request_json(self.fx.requests[-1])
                            sent_messages = sent["messages"]
                            assistants = [m for m in sent_messages if m["role"] == "assistant"]
                            thought_turns = [m for m in assistants if m.get("reasoning") == "thought"]
                            self.assertEqual(len(thought_turns), 1, sent_messages)
                            self.assertNotIn("reasoning_content", thought_turns[0])
                            if model_id == "kimi-k3.2-flash":
                                for message in assistants:
                                    if not message.get("tool_calls") and message.get("content") in (None, "", []):
                                        self.assertTrue(message.get("reasoning"), sent_messages)
                                for message in sent_messages:
                                    if isinstance(message.get("content"), list):
                                        for part in message["content"]:
                                            self.assertFalse(part.get("type") == "text" and part.get("text") == "", part)
                            self.assertGreaterEqual(len(images(sent)), 1)

    def test_kimi_cleans_only_reasoningless_empty_assistant_turns(self):
        self.fx.configure(profiles=("cn-cli",), tables={"cn-cli": [model(id="kimi-k3.2-flash"), model()]})
        catalog = [model(id="kimi-k3.2-flash"), model()]
        self.fx.account_catalogs({"cn-cli": catalog})
        self.fx.requests.clear()
        body = {"model": "kimi-k3.2-flash", "stream": False, "messages": [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "", "reasoning_content": "thought"},
            {"role": "user", "content": "q2"},
            {"role": "assistant", "content": "已有正文", "reasoning_content": ""},
            {"role": "user", "content": "q3"},
            {"role": "assistant", "content": "", "reasoning": "explicit-r"},
            {"role": "user", "content": "q4"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "q5"},
        ]}
        self.fx.post_ok("chat/completions", body, {"cn-cli"})
        sent = fixtures.request_json(self.fx.requests[-1])
        assistants = [m for m in sent["messages"] if m["role"] == "assistant"]
        self.assertEqual([m.get("reasoning") for m in assistants], ["thought", None, "explicit-r"])
        self.assertEqual(assistants[1]["content"], "已有正文")

    def test_non_string_reasoning_passes_to_wire_for_upstream_validation(self):
        self.fx.configure(profiles=("cn-cli",))
        self.fx.account_catalogs({"cn-cli": [model(id="kimi-k3.2-flash"), model()]})
        self.fx.requests.clear()
        body = {"model": "kimi-k3.2-flash", "stream": False, "messages": [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "ok", "reasoning": {}, "reasoning_content": "rc"},
            {"role": "user", "content": "q2"},
        ]}
        self.fx.post_ok("chat/completions", body, {"cn-cli"})
        sent = fixtures.request_json(self.fx.requests[-1])
        assistants = [m for m in sent["messages"] if m["role"] == "assistant"]
        self.assertEqual(len(assistants), 1)
        self.assertEqual(assistants[0]["reasoning"], {})

    def test_unmergeable_runs_release_capacity_without_calling_upstream(self):
        self.fx.configure(profiles=("intl-work",))
        body = image_payload(self.fx, "chat/completions")
        body["messages"][0]["name"] = "one"
        body["messages"].append(user("question", name="two"))
        with patch.dict(gateway.CONFIG, max_inflight_per_account=1):
            response = self.fx.client.post("/v1/chat/completions", json=body)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.fx.requests, [])
        self.assertEqual(self.fx.pool._capacity._counts, {})

    def test_size_is_rechecked_after_merge_and_failed_lease_is_released(self):
        self.fx.configure(profiles=("intl-work",))
        body = image_payload(self.fx, "chat/completions")
        body["messages"].append(user("question"))
        prepared = gateway._prepare_chat_body(deepcopy(body))
        limit = gateway._guard_request_size(prepared)
        merged = merge_intl_user_images(prepared, "intl-work")[0]
        self.assertLess(gateway._guard_request_size(merged), limit)
        with patch.dict(gateway.CONFIG, max_request_bytes=limit - 1):
            response = self.fx.client.post("/v1/chat/completions", json=body)
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(self.fx.requests, [])
        self.assertEqual(self.fx.pool._capacity._counts, {})

        self.fx.requests.clear()
        with patch.object(gateway, "_guard_request_size", wraps=gateway._guard_request_size) as guard:
            self.fx.post_ok("chat/completions", body, {"intl-work"})
        self.assertEqual(guard.call_count, 2)
        self.assertEqual(guard.call_args_list[-1].args[0]["messages"],
                         fixtures.request_json(self.fx.requests[-1])["messages"])
        self.assertEqual(self.fx.pool._capacity._counts, {})

    def test_international_to_domestic_failover_uses_the_unmerged_canonical_body(self):
        for protocol in fixtures.fixtures.GENERATIONS:
            for stream in (False, True):
                self.fx.configure(profiles=("intl-work", "cn-cli"))
                self.fx.account_catalogs({"intl-work": [model()], "cn-cli": [model()]})
                seen = []
                def reply(request):
                    seen.append((request.headers["x-domain"], fixtures.request_json(request)))
                    if len(seen) == 1:
                        return httpx.Response(429, json={"error": {"message": "synthetic quota", "code": "quota"}})
                    return httpx.Response(200, content=fixtures.fixtures.success_sse())
                body = image_payload(self.fx, protocol, stream=stream)
                body["input" if protocol == "responses" else "messages"].append(user("question"))
                with patch.dict(gateway.CONFIG, failover_max=1), self.responder(reply):
                    response = self.fx.client.post("/v1/" + protocol, json=body)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([item[0] for item in seen], ["www.workbuddy.ai", "www.codebuddy.cn"])
                self.assertEqual([sum(m["role"] == "user" for m in item[1]["messages"]) for item in seen], [1, 2])
                self.assertEqual(self.fx.pool._capacity._counts, {})


if __name__ == "__main__":
    unittest.main()
