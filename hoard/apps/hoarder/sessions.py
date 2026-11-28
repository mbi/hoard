"""Rebuild an OpenRouter session as a chat transcript for the admin viewer.

A session is every Hoard sharing ``data["session.id"]``, in ``recorded``
order. Prompts are stored as deltas against the previous row of the session
(see flatten_openrouter), so the transcript walks the stored message lists
once and appends them in order.
"""

import hashlib
import json

from django.db.models.fields.json import KeyTextTransform

from .models import Hoard

PROMPT_PREVIEW = 3000
TOOL_PREVIEW = 1500
REASONING_PREVIEW = 2500
CALL_PREVIEW = 1200
MAX_CONTEXT = 60
LABEL_LENGTH = 72


def _text(content):
    """Flatten a message content (str or content-part list) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return "" if content is None else str(content)


def _snippet(value, limit):
    text = _text(value)
    return {"text": text[:limit], "truncated": len(text) > limit, "size": len(text)}


def _tool_calls(message):
    calls = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.dumps(json.loads(arguments), indent=2)
            except json.JSONDecodeError:
                pass
        elif not isinstance(arguments, str):
            arguments = json.dumps(arguments, indent=2)
        calls.append(
            {
                "id": call.get("id"),
                "name": function.get("name"),
                "arguments": _snippet(arguments, CALL_PREVIEW),
            }
        )
    return calls


def _message_item(message, limit):
    if not isinstance(message, dict):
        return None
    reasoning = message.get("reasoning_content")
    return {
        "role": message.get("role") or "unknown",
        "id": message.get("tool_call_id"),
        "name": message.get("name"),
        "call_name": None,
        "text": _snippet(message.get("content"), limit),
        "reasoning": _snippet(reasoning, REASONING_PREVIEW) if reasoning else None,
        "tool_calls": _tool_calls(message),
    }


def _completion(data):
    output = data.get("span.output")
    if isinstance(output, dict):
        return _text(output.get("completion"))
    return _text(output)


def _messages(data):
    span_input = data.get("span.input")
    if not isinstance(span_input, dict):
        return None
    messages = span_input.get("messages")
    return messages if isinstance(messages, list) else None


def _thread(prompt):
    """Identify the conversation a prompt belongs to by its system prompt.

    A session id can carry several interleaved conversations: the agent chat
    plus auxiliary generations (memory extraction, compaction, ...) that use
    their own system prompt.
    """
    for message in prompt or []:
        if isinstance(message, dict) and message.get("role") == "system":
            text = _text(message.get("content"))
            label = text.strip().splitlines()[0] if text.strip() else "system prompt"
            if len(label) > LABEL_LENGTH:
                label = label[: LABEL_LENGTH - 1] + "…"
            key = hashlib.sha256(text.encode()).hexdigest()[:16]
            return key, label
    return "none", "no system prompt"


def _provider(data):
    responses = data.get("span.metadata.provider_responses")
    if isinstance(responses, list) and responses and isinstance(responses[0], dict):
        return responses[0]
    return {}


def _tail_after_prefix(previous, current):
    """Return (messages after the shared prefix, shared prefix length)."""
    limit = min(len(previous), len(current))
    common = 0
    while common < limit and previous[common] == current[common]:
        common += 1
    return current[common:], common


def _turn_meta(data, row):
    provider = _provider(data)
    return {
        "id": str(row["id"]),
        "recorded": row["recorded"],
        "model": data.get("gen_ai.request.model"),
        "response_id": data.get("gen_ai.response.id"),
        "cost": data.get("trace.metadata.openrouter_generation.usage"),
        "cost_cache": data.get("trace.metadata.openrouter_generation.usage_cache"),
        "tokens_prompt": data.get(
            "span.metadata.openrouter_generation.tokens_prompt"
        ),
        "tokens_completion": data.get(
            "span.metadata.openrouter_generation.tokens_completion"
        ),
        "tokens_cached": data.get("gen_ai.usage.input_tokens.cached"),
        "provider": provider.get("provider_name"),
        "latency": provider.get("latency"),
        "reply": {"text": _completion(data), "reasoning": None, "tool_calls": []},
        "source": None,
    }


def _attach(reply, message, row_id):
    text = _text(message.get("content"))
    if not reply["text"] and text:
        reply["text"] = text
    reasoning = message.get("reasoning_content")
    if reasoning:
        reply["reasoning"] = _snippet(reasoning, REASONING_PREVIEW)
    reply["tool_calls"] = _tool_calls(message)
    reply["source"] = str(row_id)


def session_hoards(session):
    return (
        Hoard.objects.annotate(prompt_session=KeyTextTransform("session.id", "data"))
        .filter(prompt_session=session)
        .order_by("recorded", "id")
        .values("id", "recorded", "data")
    )


def build_session(session):
    """Return the chat transcript of a session, or None if it has no rows."""
    rows = list(session_hoards(session))
    if not rows:
        return None

    full, threads, last_prompt, last_turn = {}, {}, {}, {}
    for row in rows:
        data = row["data"] if isinstance(row["data"], dict) else {}
        messages = _messages(data)
        prompt_meta = data.get("prompt")
        base = (
            str(prompt_meta.get("base"))
            if isinstance(prompt_meta, dict) and prompt_meta.get("base")
            else None
        )
        prefix = full.get(base) if base else None
        if messages is None:
            prompt = None
        elif prefix is not None:
            prompt = prefix + messages
        else:
            prompt = list(messages)
        full[str(row["id"])] = prompt

        key, label = _thread(prompt)
        thread = threads.setdefault(
            key,
            {
                "key": key,
                "label": label,
                "turns": [],
                "models": set(),
                "costs": [],
                "prompt_tokens": [],
                "completion_tokens": [],
            },
        )
        previous_prompt = last_prompt.get(key)
        rewrite = False
        thread_start = previous_prompt is None
        if prompt is None:
            context = []
        elif previous_prompt is None:
            context = list(prompt)
        else:
            context, common = _tail_after_prefix(previous_prompt, prompt)
            rewrite = common < len(previous_prompt)
            # The first message of an appended delta is this thread's previous
            # generation: its reasoning and tool calls belong to that turn.
            if (
                not rewrite
                and context
                and isinstance(context[0], dict)
                and context[0].get("role") == "assistant"
                and key in last_turn
            ):
                _attach(last_turn[key]["reply"], context.pop(0), row["id"])

        overflow = 0
        if len(context) > MAX_CONTEXT:
            overflow = len(context) - MAX_CONTEXT
            context = context[-MAX_CONTEXT:]

        turn = _turn_meta(data, row)
        turn["thread"] = key
        turn["thread_start"] = thread_start
        turn["rewrite"] = rewrite
        turn["overflow"] = overflow
        turn["context_total"] = len(context) + overflow
        turn["raw_prompt"] = None
        if messages is None:
            span_input = data.get("span.input")
            raw = span_input.get("prompt") if isinstance(span_input, dict) else None
            if raw is not None:
                turn["raw_prompt"] = _snippet(raw, PROMPT_PREVIEW * 2)
        turn["context"] = []
        for message in context:
            is_tool = isinstance(message, dict) and message.get("role") == "tool"
            item = _message_item(message, TOOL_PREVIEW if is_tool else PROMPT_PREVIEW)
            if item is not None:
                turn["context"].append(item)
        if key in last_turn:
            calls = {c["id"]: c["name"] for c in last_turn[key]["reply"]["tool_calls"]}
            for item in turn["context"]:
                if item["role"] == "tool":
                    item["call_name"] = calls.get(item["id"])

        thread["turns"].append(turn)
        if turn["model"]:
            thread["models"].add(turn["model"])
        if isinstance(turn["cost"], (int, float)):
            thread["costs"].append(turn["cost"])
        if isinstance(turn["tokens_prompt"], int):
            thread["prompt_tokens"].append(turn["tokens_prompt"])
        if isinstance(turn["tokens_completion"], int):
            thread["completion_tokens"].append(turn["tokens_completion"])

        last_prompt[key] = prompt
        last_turn[key] = turn

    thread_list = []
    for thread in threads.values():
        turns = thread["turns"]
        thread["requests"] = len(turns)
        thread["models"] = sorted(thread.pop("models"))
        costs = thread.pop("costs")
        prompt_tokens = thread.pop("prompt_tokens")
        completion_tokens = thread.pop("completion_tokens")
        thread["cost"] = sum(costs) if costs else None
        thread["tokens_prompt"] = sum(prompt_tokens) if prompt_tokens else None
        thread["tokens_completion"] = (
            sum(completion_tokens) if completion_tokens else None
        )
        thread["started"] = turns[0]["recorded"]
        thread["ended"] = turns[-1]["recorded"]
        thread_list.append(thread)
    thread_list.sort(key=lambda thread: thread["started"])

    turns = [turn for thread in thread_list for turn in thread["turns"]]
    costs = [t["cost"] for t in turns if isinstance(t["cost"], (int, float))]
    prompt_tokens = [
        t["tokens_prompt"] for t in turns if isinstance(t["tokens_prompt"], int)
    ]
    completion_tokens = [
        t["tokens_completion"] for t in turns if isinstance(t["tokens_completion"], int)
    ]
    return {
        "session": session,
        "threads": thread_list,
        "turns": turns,
        "requests": len(turns),
        "rewrites": sum(1 for turn in turns if turn["rewrite"]),
        "cost": sum(costs) if costs else None,
        "tokens_prompt": sum(prompt_tokens) if prompt_tokens else None,
        "tokens_completion": sum(completion_tokens) if completion_tokens else None,
        "models": sorted({t["model"] for t in turns if t["model"]}),
        "started": min(t["recorded"] for t in turns),
        "ended": max(t["recorded"] for t in turns),
    }
