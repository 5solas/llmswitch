"""Show a Claude Code request to the translation functions in the OpenAI shape they know (pure functions).

Relay order: ``to_view`` -> ``strip_opt_out``, ``plan_segments``, ``apply_translations`` on the view -> ``apply_view``
-> ``inject_system``. A view is only an aid for choosing and rewriting text; it is never sent.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from llmswitch.translate.common import OPT_OUT_MARKER
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from llmswitch.translate.messages import inject_instruction, plan_segments, strip_opt_out

_MIN_SHARE: float = DEFAULT_TRANSLATION["input"]["min_hangul_share"]
_REMINDER_OPEN = "<system-reminder>"
_REMINDER_CLOSE = "</system-reminder>"
_REMINDER_TAG_RE = re.compile("%s|%s" % (_REMINDER_OPEN, _REMINDER_CLOSE))
_INTERRUPT_NOTES = ("[Request interrupted by user]", "[Request interrupted by user for tool use]")
_COMMAND_ARGS = "command-args"
# What Claude Code writes into the user's message for a slash command or a "!" shell command.
_COMMAND_OPEN_RE = re.compile(
    r"\s*<(local-command-(?:caveat|stdout|stderr)|command-(?:name|message|args)|bash-(?:input|stdout|stderr))>"
)
# Stands in for a block Claude Code wrote, so that it is neither translated nor taken for the first words of the user.
_CLIENT_PART = {"type": "client_text"}
_THINKING_TYPES = ("thinking", "redacted_thinking")
# The API rejects an empty message, and dropping it would put two user messages in a row.
_NO_CONTENT = {"type": "text", "text": "(no content)"}


def _is_reminder(text: Any) -> bool:
    """Whether ``text`` holds reminders only. A reminder may quote its own tags, so nesting is followed."""
    if not isinstance(text, str):
        return False
    text = text.strip()
    if not (text.startswith(_REMINDER_OPEN) and text.endswith(_REMINDER_CLOSE)):
        return False
    depth = 0
    outside_from = 0
    for tag in _REMINDER_TAG_RE.finditer(text):
        if depth == 0 and text[outside_from : tag.start()].strip():
            return False
        depth = depth + 1 if tag.group() == _REMINDER_OPEN else max(depth - 1, 0)
        outside_from = tag.end()
    return True


def _has_korean(message: dict[str, Any]) -> bool:
    """Whether anything in a user message of a view would be translated."""
    return plan_segments({"messages": [message]}, _MIN_SHARE).korean_turn


def _is_command_record(text: str, keep_korean_args: bool) -> bool:
    """Whether ``text`` holds command tags only. Korean command arguments can be the question itself: see the flag."""
    text = text.strip()
    pos = 0
    while pos < len(text):
        opened = _COMMAND_OPEN_RE.match(text, pos)
        if opened is None:
            return False
        closer = "</%s>" % opened.group(1)
        close_at = text.find(closer, opened.end())
        if close_at < 0:
            return False
        if keep_korean_args and opened.group(1) == _COMMAND_ARGS:
            if _has_korean({"role": "user", "content": text[opened.end() : close_at]}):
                return False
        pos = close_at + len(closer)
    return pos > 0


def _is_client_text(text: Any, keep_korean_args: bool = True) -> bool:
    """Whether Claude Code, not the user, wrote all of ``text``."""
    if not isinstance(text, str):
        return False
    return _is_reminder(text) or text.strip() in _INTERRUPT_NOTES or _is_command_record(text, keep_korean_args)


def _is_block(block: Any, *types: str) -> bool:
    return isinstance(block, Mapping) and block.get("type") in types


def _starts_with_opt_out(block: Any) -> bool:
    text = block.get("text") if _is_block(block, "text") else None
    return isinstance(text, str) and text.startswith(OPT_OUT_MARKER)


def _written_by_user(message: dict[str, Any]) -> bool:
    """Whether a view message holds Korean text or an opt-out marker of its own."""
    return strip_opt_out({"messages": [message]})[1] or _has_korean(message)


def _view_message(message: Any) -> Any:
    if not (isinstance(message, Mapping) and message.get("role") == "user"):
        return message
    content = message.get("content")
    if not isinstance(content, list):
        return {**message, "role": "system"} if _is_client_text(content) else message

    # A block with the opt-out marker is the question, so a command before it is only a record, whatever its arguments.
    keep_korean_args = not any(_starts_with_opt_out(block) for block in content)
    parts = [
        _CLIENT_PART if _is_block(b, "text") and _is_client_text(b.get("text"), keep_korean_args) else b
        for b in content
    ]
    view = {**message, "content": parts}
    if any(_is_block(part, "tool_result") for part in parts):
        if not _written_by_user(view):
            view["role"] = "tool"
    elif parts and all(part is _CLIENT_PART for part in parts):
        view["role"] = "system"
    return view


def to_view(body: dict[str, Any]) -> dict[str, Any]:
    """Return ``{"messages": [...]}`` in OpenAI shape; message and block indexes equal those of ``body``.

    - A user message that only carries tool results becomes ``tool``, so a tool loop stays in the user's turn.
    - Blocks written by Claude Code (``<system-reminder>``, interrupt notes, command records) become parts of an
      unknown type; a message of nothing else becomes ``system``.
    - ``system`` messages at the end are left out, so the question before them is the last message.
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return {"messages": messages}
    view = [_view_message(message) for message in messages]
    while view and isinstance(view[-1], Mapping) and view[-1].get("role") == "system":
        view.pop()
    return {"messages": view}


def _apply_content(content: Any, translated: Any) -> Any:
    """Return ``content`` itself when no text changed."""
    if isinstance(content, str):
        return translated
    if not isinstance(content, list):
        return content
    blocks = [
        {**block, "text": part["text"]}
        if _is_block(block, "text") and _is_block(part, "text") and part.get("text") != block.get("text")
        else block
        for block, part in zip(content, translated, strict=True)
    ]
    return blocks if blocks != content else content


def apply_view(body: dict[str, Any], translated_view: dict[str, Any]) -> dict[str, Any]:
    """Return ``body`` with the user texts of ``translated_view``; everything else is taken from ``body``."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return dict(body)
    new_messages = list(messages)
    # The view may be shorter: system messages at the end are not in it.
    for index, (message, seen) in enumerate(zip(messages, translated_view["messages"], strict=False)):
        if not (isinstance(message, Mapping) and message.get("role") == "user"):
            continue
        content = _apply_content(message.get("content"), seen.get("content"))
        if content is not message.get("content"):
            new_messages[index] = {**message, "content": content}
    return {**body, "messages": new_messages}


def inject_system(body: dict[str, Any], text: str) -> dict[str, Any]:
    """Append ``text`` once to the top-level ``system`` field, whether it is a string, a block list or absent."""
    if not text:
        return dict(body)
    wrapped = inject_instruction({"messages": [{"role": "system", "content": body.get("system")}]}, text)
    return {**body, "system": wrapped["messages"][0]["content"]}


def strip_thinking(body: dict[str, Any]) -> dict[str, Any]:
    """Return ``body`` without thinking blocks in its assistant messages, for the one retry after a 400.

    The tool loop in progress is included: after a model switch its signatures are the ones the new model rejects.
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return dict(body)
    new_messages: list[Any] = []
    for message in messages:
        if isinstance(message, Mapping) and message.get("role") == "assistant":
            content = message.get("content")
            if isinstance(content, list) and any(_is_block(block, *_THINKING_TYPES) for block in content):
                kept = [block for block in content if not _is_block(block, *_THINKING_TYPES)]
                message = {**message, "content": kept or [dict(_NO_CONTENT)]}
        new_messages.append(message)
    return {**body, "messages": new_messages}
