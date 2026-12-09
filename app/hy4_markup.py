"""Recover detached Hy4 markup from an aggregated Chat message."""
import json
import re
import secrets

from app.upstream_io import MAX_TOOL_CALLS, empty_response_error


_SUFFIX = r"[A-Za-z0-9_-]{1,32}"
_TOOL_TAIL_LIMIT = 256 * 1024
_TOOL_CLOSER = r"</(?:parameter|invoke|function_results)>"
# A blank separator before indented text belongs to the answer.
_LEADING_CLOSERS = re.compile(rf"(?:\r?\n)*(?:{_TOOL_CLOSER}[ \t]*(?:\r?\n|\Z))++(?!{_TOOL_CLOSER})"
                              r"(?:\r?\n(?![ \t]))?")
_SENTENCE_END = ".!?。！？…"
_THINK_TAG = re.compile(rf"<(/?)(mm:think|think(?::{_SUFFIX})?)>")
_ORPHAN_THINK = re.compile(rf"(?:\A|\r?\n|(?<=[\w{_SENTENCE_END}]))(</(?:mm:)?think>)[ \t\r\n]*\Z")
_LINE_END = re.compile(r"[ \t]*(?:\r?\n|\Z)")
_EDGE_NEWLINE = re.compile(r"\A\r?\n|\r?\n\Z")
_TOOL_OPEN = re.compile(rf"<tool_calls:({_SUFFIX})>[ \t\r\n]*")
_INLINE_EXAMPLE = re.compile(r"""[:："“‘「『<{\[]|(?<!\w)'""")
_LITERAL = re.compile(
    r"(?m)^ {0,3}(`{3,}|~{3,})([^\n]*)|(`+)|(</?(?:tool_calls?|arg_key|arg_value):)|"
    r'''^ {0,3}(?:>|["'{\[“‘]|<)|</?(?:mm:think|think)\b''')
_JSON_TYPES = {"object": (dict,), "array": (list,), "integer": (int,), "number": (int, float),
               "boolean": (bool,), "null": (type(None),)}


def _literal_context(text: str, start: int, end: int, *, marker: str) -> bool:
    """Reject a marker inside code or preceded by an ambiguous literal example."""
    line_start = max(start, text.rfind("\n", start, end) + 1)
    if text.startswith(("    ", "\t"), line_start, end):
        return True
    if marker != "think":
        if text[start:end].rstrip().endswith((":", "：")):
            return True
        if end > line_start and (_INLINE_EXAMPLE.search(text, line_start, end)
                                 or text[start:line_start].rstrip().endswith((":", "："))):
            return True
        line_start = start
    fence = ""
    ticks = 0
    for token in _LITERAL.finditer(text, start, end):
        delimiter, rest, inline, tool_tag = token.groups()
        if fence:
            if delimiter and delimiter[0] == fence[0] and len(delimiter) >= len(fence) and not rest.strip():
                fence = ""
        elif delimiter:
            fence = delimiter
        elif inline:
            if not ticks or ticks == len(inline):
                ticks = 0 if ticks else len(inline)
        elif not ticks and token.start() >= line_start and not (tool_tag and marker == "orphan"):
            return True
    return bool(fence or ticks)


def _split_think(text: str) -> tuple[str, str]:
    start = len(text) - len(text.lstrip("\r\n"))
    opening = _THINK_TAG.match(text, start)
    if not opening or opening[1]:
        return "", text
    closing = _THINK_TAG.search(text, opening.end())
    if not closing or closing[1] != "/" or closing[2] != opening[2]:
        return "", text
    if _literal_context(text, opening.end(), closing.start(), marker="think"):
        return "", text
    reasoning = _EDGE_NEWLINE.sub("", text[opening.end():closing.start()])
    boundary = _LINE_END.match(text, closing.end())
    answer_start = boundary.end() if boundary else closing.end()
    return reasoning, text[answer_start:]


def _schemas(body: dict) -> dict:
    schemas = {}
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        fn = tool.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            name = fn["name"]
            schemas[name] = None if name in schemas else fn.get("parameters", {"type": "object"})
    return schemas


def _unique_object(pairs: list) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("工具参数包含重复的 JSON 键")
    return value


def _reject_constant(_value: str):
    raise ValueError("工具参数包含非标准 JSON 常量")


def _encoded_argument(raw: str, schema: dict) -> str:
    kind = schema.get("type") if isinstance(schema, dict) else None
    if kind == "string":
        return json.dumps(raw, ensure_ascii=False)
    if not isinstance(kind, str) or kind not in _JSON_TYPES:
        raise ValueError("参数类型不明确")
    value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if type(value) not in _JSON_TYPES[kind]:
        raise ValueError("参数与声明的类型不符")
    # Keep the validated JSON literal so decimals and Unicode escapes survive unchanged.
    return raw


def _tool_tail(text: str, body: dict) -> tuple[int, list] | None:
    """Consume one terminal block from left to right, or leave the entire text alone."""
    if not body.get("tools") or body.get("tool_choice", "auto") not in ("auto", "required"):
        return None
    start = text.find("<tool_calls:")
    if start < 0 or len(text) - start > _TOOL_TAIL_LIMIT:
        return None
    if start and text[start - 1] not in "\n" + _SENTENCE_END:
        return None
    opening = _TOOL_OPEN.match(text, start)
    if not opening or _literal_context(text, 0, start, marker="tool"):
        return None

    suffix = re.escape(opening[1])
    call_open = re.compile(rf"<tool_call:{suffix}>\s*([A-Za-z0-9_][A-Za-z0-9_.:-]{{0,63}})\s*")
    field = re.compile(rf"<arg_key:{suffix}>([^<]+)</arg_key:{suffix}>\s*"
                       rf"<arg_value:{suffix}>([^<]*)</arg_value:{suffix}>\s*")
    call_close = re.compile(rf"</tool_call:{suffix}>\s*")
    block_close = re.compile(rf"</tool_calls:{suffix}>\s*\Z")
    schemas = _schemas(body)
    functions = []
    pos = opening.end()
    while header := call_open.match(text, pos):
        schema = schemas.get(header[1])
        if not isinstance(schema, dict) or schema.get("type") != "object" or len(functions) >= MAX_TOOL_CALLS:
            return None
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            return None
        args = {}
        pos = header.end()
        try:
            while param := field.match(text, pos):
                key = param[1]
                if key in args or key not in properties:
                    return None
                args[key] = _encoded_argument(param[2], properties[key])
                pos = param.end()
            if not all(isinstance(key, str) and key in args for key in required):
                return None
            encoded = "{" + ",".join(f"{json.dumps(key)}:{value}" for key, value in args.items()) + "}"
        except (ValueError, RecursionError):
            return None
        close = call_close.match(text, pos)
        if not close:
            return None
        functions.append({"name": header[1], "arguments": encoded})
        pos = close.end()
    if not functions or not block_close.match(text, pos):
        return None
    if len(functions) > 1 and body.get("parallel_tool_calls") is False:
        return None
    calls = [{"id": "call_" + secrets.token_hex(12), "type": "function", "function": fn} for fn in functions]
    return start, calls


def repair_choice(choice: dict, body: dict, *, finish: str | None, filtered: bool) -> None:
    """Repair confirmed artifacts without treating a synthesized stop as an upstream tool decision."""
    message = choice["message"]
    original = message.get("content")
    if not original or "<" not in original:
        return
    leading = _LEADING_CLOSERS.match(original)
    text = original[leading.end():] if leading else original
    reasoning, text = _split_think(text)
    if reasoning and not reasoning.isspace():
        message.setdefault("reasoning_content", reasoning)

    orphan = _ORPHAN_THINK.search(text)
    if orphan and not _literal_context(text, 0, orphan.start(1), marker="orphan"):
        text = text[:orphan.start()]
    if finish == "stop" and not filtered and not message.get("refusal") and not message.get("tool_calls"):
        recovered = _tool_tail(text, body)
        if recovered:
            start, message["tool_calls"] = recovered
            text = text[:start]
            choice["finish_reason"] = "tool_calls"
    if text == original:
        return
    message["content"] = None if not text or text.isspace() else text
    if message["content"] or message.get("tool_calls") or filtered or finish in ("refusal", "length"):
        return
    if not any(message.get(key) and not message[key].isspace() for key in ("reasoning_content", "refusal")):
        raise empty_response_error()
