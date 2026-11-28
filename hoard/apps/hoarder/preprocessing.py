"""Preprocessors selectable via Category.preprocessors (dotted import paths)."""

import hashlib
import json

import sentry_sdk
from django.db.models.fields.json import KeyTextTransform

# OpenRouter OTLP attributes kept by flatten_openrouter, flattened to dotted
# keys. Everything else is dropped: span.output keeps only the completion and
# the prompt is stored as a delta against the previous request of the session.
OPENROUTER_KEYS = [
    "session.id",
    "span.type",
    "span.input",
    "span.output",
    "gen_ai.request.model",
    "gen_ai.response.id",
    "gen_ai.usage.input_tokens.cached",
    "span.metadata.provider_responses",
    "trace.metadata.openrouter_generation.usage",
    "trace.metadata.openrouter_generation.usage_upstream",
    "trace.metadata.openrouter_generation.usage_cache",
    "span.metadata.openrouter_generation.upstream_raw_response_usage",
    "span.metadata.openrouter_generation.tokens_prompt",
    "span.metadata.openrouter_generation.tokens_completion",
]


def _unwrap(value):
    """Strip the OTel value wrapper and parse JSON-encoded strings."""
    if isinstance(value, dict):
        wrapped = [v for k, v in value.items() if k.endswith("Value")]
        if len(wrapped) == 1:
            value = wrapped[0]
    if isinstance(value, str) and value[:1] in ("{", "["):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def messages_sha(messages):
    """Hash a message list canonically, to detect shared prompt prefixes."""
    raw = json.dumps(
        messages, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def slim_openrouter(data):
    """Project a flattened payload onto OPENROUTER_KEYS and trim the output.

    Also applies to rows flattened before this projection existed (see the
    compact_hoards command).
    """
    if not isinstance(data, dict):
        return data
    slim = {key: data.get(key) for key in OPENROUTER_KEYS}
    output = slim["span.output"]
    if isinstance(output, dict):
        slim["span.output"] = {"completion": output.get("completion")}
    return slim


def _prompt_delta(messages, previous):
    """Split messages into the part missing from previous, plus a prompt ref.

    ``previous`` is ``{"id", "sha", "len"}`` of the latest stored row of the
    same session. The full list is kept when it does not extend that prompt.
    """
    length = len(messages)
    digest = messages_sha(messages)
    meta = {"sha": digest, "len": length}
    base_len = (previous or {}).get("len")
    if not isinstance(base_len, int) or base_len <= 0 or base_len > length:
        return messages, meta
    prefix_sha = digest if base_len == length else messages_sha(messages[:base_len])
    if prefix_sha != previous.get("sha"):
        return messages, meta
    meta["base"] = str(previous["id"])
    return messages[base_len:], meta


def dedupe_openrouter_prompt(data, previous=None):
    """Delta-encode ``span.input.messages`` against the previous session row."""
    if not isinstance(data, dict):
        return data
    span_input = data.get("span.input")
    if not isinstance(span_input, dict):
        return data
    messages = span_input.get("messages")
    if not isinstance(messages, list):
        return data
    stored, meta = _prompt_delta(messages, previous)
    return {**data, "span.input": {**span_input, "messages": stored}, "prompt": meta}


def _previous_prompt(session):
    """Return ``{"id", "sha", "len"}`` of the latest Hoard row of a session."""
    if not session:
        return None
    from .models import Hoard

    try:
        row = (
            Hoard.objects.annotate(
                prompt_session=KeyTextTransform("session.id", "data")
            )
            .filter(prompt_session=session)
            .order_by("-recorded")
            .values("id", "data")
            .first()
        )
    except Exception:  # noqa: BLE001 - intake must survive a failed lookup
        sentry_sdk.capture_exception()
        return None
    if row is None or not isinstance(row["data"], dict):
        return None
    meta = row["data"].get("prompt")
    if not isinstance(meta, dict) or "sha" not in meta:
        return None
    return {"id": row["id"], "sha": meta["sha"], "len": meta.get("len")}


def flatten_openrouter(payload):
    """Flatten OTLP resourceSpans attributes to one dict of OPENROUTER_KEYS.

    Attributes repeated across spans keep their first occurrence (the
    "LLM Generation" span comes first); absent attributes stay None.
    Non-OTLP payloads pass through unchanged.

    Prompts are append-only within an OpenRouter session, so the messages
    already stored on the previous row are replaced by a ``prompt.base``
    pointer (see Hoard.expanded_data).
    """
    if not isinstance(payload, dict) or "resourceSpans" not in payload:
        return payload
    result = dict.fromkeys(OPENROUTER_KEYS)
    seen = set()
    for rs in payload.get("resourceSpans") or []:
        for ss in rs.get("scopeSpans") or []:
            for span in ss.get("spans") or []:
                for attr in span.get("attributes") or []:
                    key = attr.get("key")
                    if key in result and key not in seen:
                        seen.add(key)
                        result[key] = _unwrap(attr.get("value"))
    result = slim_openrouter(result)
    return dedupe_openrouter_prompt(result, _previous_prompt(result["session.id"]))
