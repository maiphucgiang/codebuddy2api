"""Chat message normalization for image runs, empty turns and upstream reasoning ingestion."""
from copy import deepcopy

from fastapi import HTTPException


def _has_image(message):
    content = message.get("content")
    return isinstance(content, list) and any(isinstance(part, dict) and part.get("type") == "image_url" for part in content)


def _invalid():
    return HTTPException(status_code=400, detail={"error": {
        "type": "invalid_request_error", "code": "image_user_run_not_mergeable", "param": "messages",
        "message": "国际后端无法无损归并含图的连续用户消息；请保持消息级属性一致，并使用字符串或内容块数组",
    }})


def merge_intl_user_images(body, profile):
    """Copy only merged runs; never cross a system, assistant or tool boundary."""
    messages = body.get("messages")
    if profile not in ("intl-cli", "intl-work") or not isinstance(messages, list):
        return body, 0, 0
    result, runs, merged_messages = [], 0, 0
    index = 0
    while index < len(messages):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "user":
            result.append(message)
            index += 1
            continue
        end = index + 1
        while end < len(messages) and isinstance(messages[end], dict) and messages[end].get("role") == "user":
            end += 1
        run = messages[index:end]
        if len(run) < 2 or not any(_has_image(item) for item in run):
            result.extend(run)
        else:
            attributes = {key: value for key, value in run[0].items() if key not in ("role", "content")}
            parts = []
            text_parts = []
            for item in run:
                if {key: value for key, value in item.items() if key not in ("role", "content")} != attributes:
                    raise _invalid()
                content = item.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}] if content else []
                if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
                    raise _invalid()
                for part in content:
                    if (part.get("type") == "text" and set(part.keys()) == {"type", "text"}
                            and isinstance(part.get("text"), str)):
                        if part["text"].strip():
                            text_parts.append(part["text"])
                        continue
                    if text_parts:
                        parts.append({"type": "text", "text": "\n\n".join(text_parts)})
                        text_parts = []
                    parts.append(deepcopy(part))
            if text_parts:
                parts.append({"type": "text", "text": "\n\n".join(text_parts)})
            result.append({**deepcopy(attributes), "role": "user", "content": parts})
            runs += 1
            merged_messages += len(run) - 1
        index = end
    return ({**body, "messages": result} if runs else body), runs, merged_messages


def _is_empty_text_part(part):
    return isinstance(part, dict) and part.get("type") == "text" and part.get("text") == ""


def _has_reasoning(message):
    return any(isinstance(message.get(key), str) and bool(message.get(key))
               for key in ("reasoning", "reasoning_content"))


def backfill_reasoning(messages):
    """Move non-empty reasoning_content into missing or empty ("" or None) assistant reasoning on wire bodies."""
    if not isinstance(messages, list):
        return messages
    result = []
    changed = False
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "assistant":
            rc = message.get("reasoning_content")
            existing = message.get("reasoning")
            if isinstance(rc, str) and rc and (existing is None or existing == ""):
                converted = {key: value for key, value in message.items() if key != "reasoning_content"}
                converted["reasoning"] = rc
                result.append(converted)
                changed = True
                continue
        result.append(message)
    return result if changed else messages


def clean_empty_content(messages):
    """Strip zero-length text blocks and empty system/assistant turns without non-empty string reasoning.

    Assistants with tool_calls, function_call or non-empty string reasoning/reasoning_content are preserved;
    malformed non-string reasoning alone never protects an otherwise empty assistant turn from cleanup.
    """
    result = []
    changed = False
    for message in messages:
        if not isinstance(message, dict):
            result.append(message)
            continue
        role = message.get("role")
        content = message.get("content")
        next_message = message
        if isinstance(content, list):
            parts = [part for part in content if not _is_empty_text_part(part)]
            if len(parts) != len(content):
                changed = True
                if parts:
                    next_message = {**message, "content": parts}
                elif role == "assistant" and (message.get("tool_calls") or message.get("function_call")):
                    next_message = {**message, "content": None}
                elif role == "assistant" and _has_reasoning(message):
                    next_message = {**message, "content": None}
                elif role in ("assistant", "system"):
                    continue
                else:
                    next_message = {**message, "content": ""}
        next_role = next_message.get("role")
        next_content = next_message.get("content")
        next_empty = next_content is None or next_content == "" or next_content == []
        has_calls = bool(next_message.get("tool_calls") or next_message.get("function_call"))
        if next_role == "assistant" and not has_calls and next_empty and not _has_reasoning(next_message):
            changed = True
            continue
        if next_role == "system" and next_empty:
            changed = True
            continue
        result.append(next_message)
    return result if changed else messages
