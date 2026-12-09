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
_ORPHAN_THINK = re.compile(r"(?:\r?\n)?(</(?:mm:)?think>)[ \t\r\n]*\Z")
_LINE_END = re.compile(r"[ \t]*(?:\r?\n|\Z)")
_EDGE_NEWLINE = re.compile(r"\A\r?\n|\r?\n\Z")
_TOOL_OPEN = re.compile(rf"<tool_calls:({_SUFFIX})>[ \t\r\n]*")
_INLINE_LITERAL = re.compile(r"""["“‘「『<{\[]|(?<!\w)'""")
_ORPHAN_EXAMPLE = re.compile(
    r"(?im)^ {0,3}(?:examples?|samples?|closing tag|示例|样例|例如|结束标签|闭合标签)[ \t]*[:：]"
    r"[ \t\r\n]*+[^\r\n]*+[ \t\r\n]*\Z"
    r"|^ {0,3}(?:[-+*]|\d+[.)]|#{1,6}|\|)[ \t]+\Z|\\\Z")
_LITERAL = re.compile(
    r"(?m)^ {0,3}(`{3,}|~{3,})([^\n]*)|(`+)|(</?(?:tool_calls?|arg_key|arg_value):)|"
    r'''^ {0,3}(?:>|["'{\[“‘]|<)|</?(?:mm:think|think)\b''')
_JSON_TYPES = {"object": (dict,), "array": (list,), "integer": (int,), "number": (int, float),
               "string": (str,), "boolean": (bool,), "null": (type(None),)}


def _literal_context(text: str, start: int, end: int, *, marker: str) -> bool:
    """Reject a marker inside code or preceded by an ambiguous literal example."""
    line_start = max(start, text.rfind("\n", start, end) + 1)
    if text.startswith(("    ", "\t"), line_start, end):
        return True
    if marker != "think":
        if _INLINE_LITERAL.search(text, line_start, end):
            return True
        if marker == "tool":
            prefix = text[line_start:end]
            if ":" in prefix or "：" in prefix or text[start:line_start].rstrip().endswith((":", "：")):
                return True
        elif _ORPHAN_EXAMPLE.search(text, start, end):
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


def _matches_schema(value, schema) -> bool:
    """Accept only the type and container constraints understood by markup recovery."""
    if isinstance(schema, bool):
        return schema
    kind = schema.get("type") if isinstance(schema, dict) else None
    if not isinstance(kind, str) or type(value) not in _JSON_TYPES.get(kind, ()):
        return False
    constraints = schema.keys() - {"type", "title", "description", "default", "examples"}
    if kind == "object":
        if constraints - {"properties", "required", "additionalProperties"}:
            return False
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        extra = schema.get("additionalProperties", True)
        if not isinstance(properties, dict) or not isinstance(extra, (dict, bool)):
            return False
        if not isinstance(required, list) or not all(isinstance(k, str) and k in value for k in required):
            return False
        return all(_matches_schema(v, properties.get(k, extra)) for k, v in value.items())
    if kind == "array":
        items = schema.get("items", True)
        if constraints - {"items"} or not isinstance(items, (dict, bool)):
            return False
        return all(_matches_schema(item, items) for item in value)
    return not constraints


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
        if not isinstance(properties, dict):
            return None
        args = {}
        encoded = []
        pos = header.end()
        try:
            while param := field.match(text, pos):
                key = param[1]
                declaration = properties.get(key, schema.get("additionalProperties"))
                if key in args or not isinstance(declaration, dict):
                    return None
                literal = param[2]
                if declaration.get("type") == "string":
                    args[key] = literal
                    literal = json.dumps(literal, ensure_ascii=False)
                else:
                    args[key] = json.loads(literal, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
                # Keep each original JSON literal so decimals and Unicode escapes survive unchanged.
                encoded.append(f"{json.dumps(key)}:{literal}")
                pos = param.end()
            if not _matches_schema(args, schema):
                return None
        except (ValueError, RecursionError):
            return None
        close = call_close.match(text, pos)
        if not close:
            return None
        functions.append({"name": header[1], "arguments": "{" + ",".join(encoded) + "}"})
        pos = close.end()
    if not functions or not block_close.match(text, pos):
        return None
    if len(functions) > 1 and body.get("parallel_tool_calls") is False:
        return None
    calls = [{"id": "call_" + secrets.token_hex(12), "type": "function", "function": fn} for fn in functions]
    return start, calls


def repair_choice(choice: dict, body: dict, *, finish: str | None, filtered: bool) -> bool:
    """Repair confirmed artifacts and report whether this round's tool calls came from Hy4 text."""
    message = choice["message"]
    original = message.get("content")
    if not original or "<" not in original:
        return False
    leading = _LEADING_CLOSERS.match(original)
    text = original[leading.end():] if leading else original
    reasoning, text = _split_think(text)
    if reasoning and not reasoning.isspace():
        message.setdefault("reasoning_content", reasoning)

    orphan = _ORPHAN_THINK.search(text)
    if orphan and not _literal_context(text, 0, orphan.start(1), marker="orphan"):
        text = text[:orphan.start()]
    recovered = None
    if finish == "stop" and not filtered and not message.get("refusal") and not message.get("tool_calls"):
        recovered = _tool_tail(text, body)
        if recovered:
            start, message["tool_calls"] = recovered
            text = text[:start]
            choice["finish_reason"] = "tool_calls"
    if text == original:
        return False
    message["content"] = None if not text or text.isspace() else text
    if message["content"] or message.get("tool_calls") or filtered or finish in ("refusal", "length"):
        return recovered is not None
    if not any(message.get(key) and not message[key].isspace() for key in ("reasoning_content", "refusal")):
        raise empty_response_error()
    return False
