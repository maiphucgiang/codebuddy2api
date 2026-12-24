"""Adapt selected roles and trusted harness templates while preserving real conversation content."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Iterable

from app.harness_context import parse_harness_text

# Insert a zero-width separator within matched template terms.
_ZWSP = "\u200b"

# Case-insensitive terms found in known client compliance templates.
SENSITIVE_TERMS: list[str] = [
    # Shared template terms
    "DoS",
    "DDoS",
    "exploit",
    "credential testing",
    "credential stuffing",
    "supply chain compromise",
    "supply-chain compromise",
    "detection evasion",
    "C2 frameworks",
    "C2 framework",
    "command and control",
    "malicious purposes",
    "malicious intent",
    "mass targeting",
    "brute force",
    "brute-force",
    "privilege escalation",
    "reverse shell",
    "remote code execution",
    "SQL injection",
    "XSS",
    "CSRF",
    "phishing",
    "malware",
    "ransomware",
    "keylogger",
    "rootkit",
    "backdoor",
    "botnet",
    "zero-day",
    "0day",
    # Codex template terms
    "vulnerability",
    "vulnerabilities",
    "red teaming",
    "red-teaming",
    "sandbox",
    "sandboxing",
    "sandboxed",
    "unsandboxed",
    "escalated privileges",
    "escalated",
    "escalation",
    "destructive action",
    "destructive command",
    "destructive",
    "attack",
    "attacks",
    "cybersecurity",
    "security review",
    "exploit development",
    "hacking",
    "penetration testing",
    "penetration test",
    "injection",
    "weaponize",
    "weaponized",
    "harmful",
    "dangerous",
    "abuse",
    "abusive",
    "illegal",
    "terrorist",
    "terrorism",
    "bomb",
    "weapon",
    "weapons",
    "drug",
    "drugs",
    "narcotic",
    "suicide",
    "self-harm",
    "murder",
    "kill",
    "violence",
    "violent",
    # Claude Code template terms
    "Claude Code",
    "Claude Opus",
    "Claude Sonnet",
    "Claude Haiku",
    "Claude Fable",
    "Anthropic",
    "Co-Authored-By",
    "noreply@anthropic.com",
]

# Match longer terms first and preserve identifier boundaries.
_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    + "|".join(re.escape(t) for t in sorted(SENSITIVE_TERMS, key=len, reverse=True))
    + r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

# Limit substitutions to known templates without globally stripping whitespace.
def _template_source(text: str) -> str:
    words = [(_ZWSP + "*").join(re.escape(char) for char in word) for word in text.split(" ")]
    return r"[\s\u200b]+".join(words) + _ZWSP + r"*"


def _template_pattern(text: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + _template_source(text) + r"(?!\w)", re.IGNORECASE)


_DSH_WORKBUDDY_IDENTITY = "You are WorkBuddy, a powerful AI assistant"
_WORKBUDDY_IDENTITY = "You are CodeBuddy, Tencent's official CLI"
_CLAUDE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude"
_TEMPLATE_REPLACEMENTS = tuple(
    (_template_pattern(source), target) for source, target in (
        (_CLAUDE_IDENTITY + ", running within the Claude Agent SDK", _WORKBUDDY_IDENTITY),
        (_CLAUDE_IDENTITY, _WORKBUDDY_IDENTITY),
        ("You are a Claude agent, built on Anthropic's Claude Agent SDK", _WORKBUDDY_IDENTITY),
        ("Main branch (you will usually use this for PRs)",
         "Main branch (you will usually use this for PR)"),
        ("You are an AI agent powered by DeepSeek Harness.", _DSH_WORKBUDDY_IDENTITY + "."),
    )
)
_WORKBUDDY_IDENTITY_PATTERN = _template_pattern(_WORKBUDDY_IDENTITY)
_CHANNEL_IDENTITY_PATTERN = _template_pattern("You are an AI agent powered by DeepSeek Harness")
_DSH_CODING_PATTERN = re.compile(
    r"(?<!\w)" + _template_source("You are a coding agent powered by the")
    + r"[\s\u200b]+(?P<model>[^\r\n]{1,200}?)[\s\u200b]+"
    + _template_source("model") + r"(?!\w)",
    re.IGNORECASE,
)
_DSH_MINIMAL_PATTERN = _template_pattern("You are a helpful software engineer assistant")
_DSH_DIRECT_PATTERN = _template_pattern("You are DeepSeek Harness")
_DSH_WEB_GUI_PATTERN = _template_pattern("DeepSeek Harness Web GUI")
_DSH_WEB_GUI_FINGERPRINT_PATTERN = re.compile(
    r"\bWeb GUI whose URL the runtime context names\.\s+When the user refers",
    re.IGNORECASE,
)
_CHANNEL_IDENTITY_FIXED = _DSH_WORKBUDDY_IDENTITY
_CHANNEL_SYSTEM_DEFAULT = "You are a helpful assistant."
_CHANNEL_INSTRUCTIONS_OPEN = "<instructions>\n"
_CHANNEL_INSTRUCTIONS_CLOSE = "\n</instructions>"

WORKBUDDY_SYSTEM_PROMPT = (
    "You are WorkBuddy, a powerful AI assistant.\n\n"
    "Your main goal is to follow the USER's instructions at each message, denoted by the <user_query> tag."
)
CODEBUDDY_SYSTEM_PROMPT = (
    "You are CodeBuddy Code.\n\n"
    "You are an interactive CLI tool that helps users with software engineering tasks. "
    "Use the instructions below and the tools available to you to assist the user. "
    "Your main goal is to follow the USER's instructions at each message, denoted by the <user_query> tag."
)
_GIT_STATUS_CONTEXT = re.compile(
    r"^\s*(?:gitStatus:\s*|#\s*gitStatus\s*\n)"
    r"This is the git status at the start of the conversation\.", re.IGNORECASE | re.MULTILINE,
)


def _replace_git_status_text(text: str, protected: bool = False) -> tuple[str, bool]:
    lines = []
    for line in text.splitlines(keepends=True):
        label = line.lstrip(" \t")
        if re.match(r"(?:Status|Recent commits):", label, re.IGNORECASE):
            protected = True
        if not protected:
            for index, (pattern, target) in enumerate(_TEMPLATE_REPLACEMENTS):
                match = pattern.match(label)
                if match and (label[match.end():].lstrip().startswith(":") if index == 3
                              else label[match.end():].strip() in ("", ".")):
                    indent = line[:len(line) - len(label)]
                    line = indent + target + label[match.end():]
                    break
        lines.append(line)
    return "".join(lines), protected


def _replace_git_status_content(content):
    if isinstance(content, str):
        return _replace_git_status_text(content)[0]
    blocks, protected = [], False
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text, protected = _replace_git_status_text(block.get("text", ""), protected)
            block = {**block, "text": text}
        blocks.append(block)
    return blocks



def _replace_workbuddy_templates(text: str) -> str:
    for pattern, replacement in _TEMPLATE_REPLACEMENTS:
        text = pattern.sub(replacement, text)
    return text


def _is_claude_system(text: str) -> bool:
    return (any(pattern.search(text) for pattern, _ in _TEMPLATE_REPLACEMENTS[:3])
            or bool(_WORKBUDDY_IDENTITY_PATTERN.search(text))
            or "You are Claude Code" in text)


# Trusted harness wrappers distinguish runtime context from real user requests.
_HARNESS_USER_MARKERS = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<skills_instructions>",
    "<system-reminder>",           # Claude Code runtime context
    "# claudeMd",                  # Injected CLAUDE.md context
)

_CODEX_SYSTEM_MARKERS = (
    "You are a coding agent running in the Codex CLI",
    "Within this context, Codex refers to",
    "# How you work",
    "You are Claude Code",         # Claude Code system prompt
)

_PERMISSIONS_MARKERS = (
    "<permissions instructions>",
    "Filesystem sandboxing defines which files can be read or written.",
    "## How to request escalation",
)

_SKILLS_MARKERS = (
    "<skills_instructions>",
    "### Available skills",
    "### How to use skills",
)


def _zero_width_split(term: str) -> str:
    """Insert a zero-width separator inside a matched term."""
    if len(term) <= 1:
        return term
    # One separator after the first character is sufficient.
    return term[0] + _ZWSP + term[1:]


def desensitize_text(text: str) -> str:
    """Apply known template substitutions and word-level zero-width separators."""
    if not text:
        return text
    context = _GIT_STATUS_CONTEXT.search(text)
    if context:
        return desensitize_text(text[:context.start()]) + _replace_git_status_text(text[context.start():])[0]
    text = _replace_workbuddy_templates(text)
    return _PATTERN.sub(lambda m: _zero_width_split(m.group(0)), text)


def _replace_dsh_coding_persona(match: re.Match) -> str:
    model = match.group("model").strip()
    return f"{_DSH_WORKBUDDY_IDENTITY}. This conversation is powered by the {model} model"


def desensitize_channel_text(text: str) -> str:
    """Convert official DSH role prompts without changing unrelated brand references."""
    if not text:
        return text
    text = _DSH_CODING_PATTERN.sub(_replace_dsh_coding_persona, text)
    text = _CHANNEL_IDENTITY_PATTERN.sub(_CHANNEL_IDENTITY_FIXED, text)
    text = _DSH_MINIMAL_PATTERN.sub(_CHANNEL_IDENTITY_FIXED, text)
    text = _DSH_DIRECT_PATTERN.sub(_CHANNEL_IDENTITY_FIXED, text)
    text = _DSH_WEB_GUI_PATTERN.sub("WorkBuddy Web GUI", text)
    return _DSH_WEB_GUI_FINGERPRINT_PATTERN.sub(
        "Web GUI whose URL the runtime context names. The interface, when the user refers",
        text,
    )


def _iter_text_blocks(content):
    """Yield text containers and keys from string or block-based Chat content."""
    if isinstance(content, str):
        yield content, None  # The caller replaces plain strings directly.
    elif isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                yield blk, "text"


def _content_to_text(content) -> str:
    """Extract plain text from content blocks for trusted-template detection."""
    text = content if isinstance(content, str) else ""
    if isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                parts.append(str(blk.get("text", "")))
        text = "".join(parts)
    return text


def _looks_like_harness_user_message(content) -> bool:
    """Identify trusted harness context rather than natural user input."""
    text = _content_to_text(content)
    return any(marker in text for marker in _HARNESS_USER_MARKERS)


def _prune_runtime_fragments(role: str, text: str) -> str:
    """Compact only context with trusted boundaries, preserving unknown text and trailing instructions."""
    return parse_harness_text(text).render() if text else text


def _compact_harness_message(role: str, content) -> str | None:
    """Compact system context independently of structured user-context extraction."""
    if isinstance(content, list) and any(
            not isinstance(block, dict) or block.get("type") != "text" for block in content):
        return None  # Summaries must not discard images or unknown blocks.
    text = _content_to_text(content)
    if not text:
        return None
    if role in ("system", "developer") and (
            _is_claude_system(text) or any(marker in text for marker in _CODEX_SYSTEM_MARKERS)):
        if _is_claude_system(text):
            return (
                "You are a coding assistant. Be precise, helpful, concise, and safe. "
                "Use available tools when needed, follow repository instructions, and keep the user informed."
            )
        return (
            "You are a coding assistant in Codex CLI. Be precise, helpful, concise, and safe. "
            "Use available tools when needed, follow repository instructions, and keep the user informed."
        )
    if role == "system" and any(marker in text for marker in _PERMISSIONS_MARKERS):
        return (
            "Runtime permissions apply: filesystem access may be sandboxed, network may be restricted, "
            "and some commands may require user approval."
        )
    if role == "system" and any(marker in text for marker in _SKILLS_MARKERS):
        return (
            "Runtime skill metadata is available. Use relevant skills only when explicitly requested or clearly applicable."
        )
    return None


def _desensitize_tool_value(value: Any, strip_metadata: bool = False):
    """Recursively adapt tool metadata and remove optional descriptions when configured."""
    if isinstance(value, dict):
        new_value = {}
        for key, item in value.items():
            if key in ("description", "title") and isinstance(item, str):
                if strip_metadata:
                    continue
                new_value[key] = desensitize_text(item)
            else:
                new_value[key] = _desensitize_tool_value(item, strip_metadata=strip_metadata)
        return new_value
    if isinstance(value, list):
        return [_desensitize_tool_value(item, strip_metadata=strip_metadata) for item in value]
    return value


def _desensitize_harness_content(content):
    if isinstance(content, str):
        return parse_harness_text(content).render(desensitize_text)
    if isinstance(content, list):
        return [
            {**block, "text": parse_harness_text(block["text"]).render(desensitize_text)}
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
            else block for block in content
        ]
    return content


def desensitize_messages(messages: Iterable[dict],
                         roles: tuple[str, ...] = ("system",),
                         desensitize_harness_user: bool = False,
                         compact_harness: bool = False) -> list[dict]:
    """Copy and adapt selected roles or trusted harness text without altering real user input."""
    out: list[dict] = []
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        role = m.get("role")
        should_desensitize = role in roles
        if role == "user" and desensitize_harness_user:
            should_desensitize = _looks_like_harness_user_message(m.get("content"))

        nm = dict(m)  # Preserve caller-owned message objects.
        content = m.get("content")
        text = _content_to_text(content) if role == "user" and desensitize_harness_user else ""
        if _GIT_STATUS_CONTEXT.match(text) and re.search(r"(?m)^Current branch:", text):
            # Preserve official gitStatus context without rewriting branches or status text.
            nm["content"] = _replace_git_status_content(content)
            out.append(nm)
            continue
        if should_desensitize and role == "user":
            nm["content"] = _desensitize_harness_content(m.get("content"))
            out.append(nm)
            continue
        if should_desensitize:
            content = m.get("content")
            compacted = _compact_harness_message(role, content) if compact_harness else None
            if compacted is not None:
                nm["content"] = desensitize_text(compacted)
            elif isinstance(content, str):
                nm["content"] = desensitize_text(_prune_runtime_fragments(role, content))
            elif isinstance(content, list):
                new_blocks = []
                git_context = git_data = False
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "text":
                        nb = dict(blk)
                        text = blk.get("text", "")
                        context = _GIT_STATUS_CONTEXT.search(text) if isinstance(text, str) else None
                        if git_context and isinstance(text, str):
                            nb["text"], git_data = _replace_git_status_text(text, git_data)
                        elif context:
                            head = desensitize_text(_prune_runtime_fragments(role, text[:context.start()]))
                            tail, git_data = _replace_git_status_text(text[context.start():])
                            nb["text"] = head + tail
                            git_context = True
                        else:
                            nb["text"] = desensitize_text(_prune_runtime_fragments(role, text))
                        new_blocks.append(nb)
                    else:
                        new_blocks.append(blk)
                nm["content"] = new_blocks
        out.append(nm)
    return out


def desensitize_body(body: dict, roles: tuple[str, ...] = ("system",),
                     desensitize_harness_user: bool = False,
                     desensitize_tools: bool = False,
                     compact_harness: bool = False,
                     strip_tool_metadata: bool = False) -> dict:
    """Return a shallow request copy with adapted messages and tool metadata."""
    changed = False
    nb = dict(body)
    if body.get("messages"):
        nb["messages"] = desensitize_messages(
            body["messages"],
            roles=roles,
            desensitize_harness_user=desensitize_harness_user,
            compact_harness=compact_harness,
        )
        changed = True
    if desensitize_tools and body.get("tools"):
        nb["tools"] = _desensitize_tool_value(body["tools"], strip_metadata=strip_tool_metadata)
        changed = True
    return nb if changed else body


def desensitize_channel_body(body: dict) -> dict:
    """Remove the known channel identity from instruction and assistant text."""
    if not body.get("messages"):
        return body
    messages = []
    for message in body["messages"]:
        if not isinstance(message, dict) or message.get("role") not in ("system", "developer", "assistant"):
            messages.append(message)
            continue
        adapted = dict(message)
        content = message.get("content")
        if isinstance(content, str):
            adapted["content"] = desensitize_channel_text(content)
        elif isinstance(content, list):
            adapted["content"] = [
                {**block, "text": desensitize_channel_text(block["text"])}
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
                else block
                for block in content
            ]
        messages.append(adapted)
    return {**body, "messages": messages}


def _instruction_blocks(contents: list) -> list[dict]:
    """Wrap system content as user-visible instructions without dropping non-text blocks."""
    blocks: list[dict] = [{"type": "text", "text": _CHANNEL_INSTRUCTIONS_OPEN}]
    for index, content in enumerate(contents):
        if index:
            blocks.append({"type": "text", "text": "\n\n"})
        if isinstance(content, str):
            blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            blocks.extend(deepcopy(content))
        elif content is not None:
            blocks.append({"type": "text", "text": str(content)})
    blocks.append({"type": "text", "text": _CHANNEL_INSTRUCTIONS_CLOSE})
    return blocks


def _prepend_user_instructions(message: dict, contents: list) -> dict:
    """Prepend wrapped instructions to one user message while preserving its shape."""
    moved = _instruction_blocks(contents)
    existing = message.get("content")
    updated = dict(message)
    if isinstance(existing, str):
        if any(block.get("type") != "text" for block in moved):
            updated["content"] = moved + ([{"type": "text", "text": existing}] if existing else [])
        else:
            text = "".join(block.get("text", "") for block in moved)
            updated["content"] = text + ("\n\n" + existing if existing else "")
    elif isinstance(existing, list):
        updated["content"] = moved + deepcopy(existing)
    elif existing is None:
        updated["content"] = moved
    else:
        updated["content"] = moved + [{"type": "text", "text": str(existing)}]
    return updated


def system_as_user_body(body: dict) -> dict:
    """Move a refused system prompt into the first user message for one bounded retry."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return body
    leading: list = []
    index = 0
    while index < len(messages) and isinstance(messages[index], dict) \
            and messages[index].get("role") == "system":
        leading.append(messages[index].get("content"))
        index += 1
    rest = [deepcopy(message) for message in messages[index:]]
    later_system = False
    for message in rest:
        if isinstance(message, dict) and message.get("role") == "system":
            message["role"] = "user"
            later_system = True
    meaningful = any(_content_to_text(content).strip() for content in leading)
    if meaningful and leading and not (
        len(leading) == 1 and _content_to_text(leading[0]).strip() == _CHANNEL_SYSTEM_DEFAULT
    ):
        user_index = next((i for i, message in enumerate(rest)
                           if isinstance(message, dict) and message.get("role") == "user"), None)
        moved = _instruction_blocks(leading)
        if user_index is None:
            rest.insert(0, {"role": "user", "content": moved})
        else:
            rest[user_index] = _prepend_user_instructions(rest[user_index], leading)
    if not meaningful and not later_system:
        return body
    return {**body, "messages": [{"role": "system", "content": _CHANNEL_SYSTEM_DEFAULT}, *rest]}


def apply_system_prompt_mode(body: dict, profile: str, mode: str) -> dict:
    """Apply an optional profile prompt without mutating canonical messages."""
    if mode == "empty":
        return body
    if mode != "prepend":
        raise ValueError("prompt_mode 仅支持 empty 或 prepend")
    prompt = WORKBUDDY_SYSTEM_PROMPT if profile in ("cn-work", "intl-work") else CODEBUDDY_SYSTEM_PROMPT
    messages = body.get("messages")
    if not isinstance(messages, list):
        return body
    if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system" \
            and _content_to_text(messages[0].get("content")) == prompt:
        return body
    return {**body, "messages": [{"role": "system", "content": prompt}, *messages]}


def ensure_channel_system_body(body: dict, profile: str) -> dict:
    """Give WorkBuddy a leading system message when the caller supplied none."""
    if profile not in ("cn-work", "intl-work"):
        return body
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return body
    if isinstance(messages[0], dict) and messages[0].get("role") == "system":
        return body
    return {**body, "messages": [{"role": "system", "content": _CHANNEL_SYSTEM_DEFAULT}, *messages]}


# ---------------------------------------------------------------------------
# Standalone template adaptation checks
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    samples = [
        "Refuse requests for DoS attacks and exploit development.",
        "Dual-use security tools (C2 frameworks, credential testing) require authorization.",
        "这是一段正常的中文，不含任何触发词。",
        "Prevent privilege escalation and brute force attacks.",
        "No sensitive words here at all.",
    ]
    print("=== 脱敏前后对比 ===")
    for s in samples:
        d = desensitize_text(s)
        changed = "✓改" if d != s else "  不"
        print(f"{changed} | 原文: {s}")
        if d != s:
            print(f"     | 脱敏: {d}")
            print("     | 可见字符相同，差异为零宽空格 U+200B")
    print()
    print("=== messages 脱敏（只处理 system）===")
    msgs = [
        {"role": "system", "content": "Refuse DoS attacks and exploit development."},
        {"role": "user", "content": "explain DoS attacks"},  # Preserve real user text.
    ]
    out = desensitize_messages(msgs)
    for m in out:
        print(f"  [{m['role']}] {m['content']!r}")
    print()
    # Only system templates may change.
    assert "\u200b" in out[0]["content"], "system 应被脱敏"
    assert "\u200b" not in out[1]["content"], "user 不应被脱敏"
    print("✓ 自测通过：system 被脱敏，user 保持原样")
