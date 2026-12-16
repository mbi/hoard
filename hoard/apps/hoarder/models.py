import copy
import re
import uuid

import sentry_sdk
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchQuery, SearchVector
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import TextField
from django.db.models.functions import Cast
from django.utils.module_loading import import_string

from apps.cruncher.models import TimestampedModelMixin, UniversalModelMixin


def validate_preprocessors(value):
    if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
        raise ValidationError("Preprocessors must be a list of dotted import paths.")
    for path in value:
        try:
            fn = import_string(path)
        except ImportError as exc:
            raise ValidationError(
                f"Cannot import preprocessor {path!r}: {exc}"
            ) from exc
        if not callable(fn):
            raise ValidationError(f"Preprocessor {path!r} is not callable.")


SESSION_KEY_MAX_LENGTH = 255
SESSION_CWD_MAX_LENGTH = 255
MODEL_KEY_MAX_LENGTH = 255

_SESSION_CWD_RE = re.compile(
    r"<system-reminder>\s*Today:\s*\d{4}-\d{2}-\d{2};\s*"
    r"current working directory:\s*'([^']+)'\.",
    re.DOTALL,
)


def session_key(data):
    """Return the external session identifier carried by a payload, if any."""
    if not isinstance(data, dict):
        return None
    value = data.get("session.id")
    if isinstance(value, str):
        key = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        key = str(value)
    else:
        return None
    if not key or len(key) > SESSION_KEY_MAX_LENGTH:
        return None
    return key


def hoard_model_key(data):
    """Return the model key carried by a payload, if any."""
    if not isinstance(data, dict):
        return None
    value = data.get("gen_ai.request.model")
    if not isinstance(value, str) or not value:
        return None
    if len(value) > MODEL_KEY_MAX_LENGTH:
        return None
    return value


def _content_text(content):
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


def session_cwd(data):
    """Return the last cwd path segment from a payload's session reminder."""
    if not isinstance(data, dict):
        return None
    span_input = data.get("span.input")
    if not isinstance(span_input, dict):
        return None
    messages = span_input.get("messages")
    if not isinstance(messages, list):
        return None
    cwd = None
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = _content_text(message.get("content"))
        for match in _SESSION_CWD_RE.finditer(text):
            path = match.group(1).rstrip("/\\")
            segment = re.split(r"[\\/]", path)[-1]
            if segment and len(segment) <= SESSION_CWD_MAX_LENGTH:
                cwd = segment
    return cwd


class Category(models.Model):
    name = models.CharField(max_length=64)
    slug = models.SlugField(max_length=64, unique=True)
    active = models.BooleanField(default=True)
    preprocessors = models.JSONField(
        default=list,
        blank=True,
        validators=[validate_preprocessors],
        help_text=(
            "Dotted paths of functions applied to the payload before storage. "
            "Each function takes a dict and returns a dict."
        ),
    )

    class Meta:
        verbose_name_plural = "categories"

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs):
        validate_preprocessors(self.preprocessors)
        super().save(*args, **kwargs)

    def preprocess(self, data: dict) -> dict:
        # A failing preprocessor is skipped (logged to Sentry) and the
        # pipeline continues with the input dict unchanged.
        for path in self.preprocessors:
            try:
                result = import_string(path)(data)
                if not isinstance(result, dict):
                    raise TypeError(
                        f"{path} returned {type(result).__name__}, expected dict"
                    )
            except Exception:  # noqa: BLE001 - preprocessor failures must not break intake
                sentry_sdk.capture_exception()
                continue
            data = result
        return data


class Header(models.Model):
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, related_name="headers"
    )
    key = models.CharField(max_length=64)
    value = models.CharField(max_length=255, editable=False)

    def __str__(self) -> str:
        return f"{self.category.name}: {self.key}"


class Session(UniversalModelMixin, TimestampedModelMixin):
    key = models.CharField(
        max_length=SESSION_KEY_MAX_LENGTH,
        unique=True,
        help_text="External session identifier, from the payload's session.id.",
    )
    cwd = models.CharField(
        max_length=SESSION_CWD_MAX_LENGTH,
        blank=True,
        null=True,
        help_text="Last segment of the session's working directory.",
    )

    class Meta:
        ordering = ["-created"]

    def __str__(self) -> str:
        return self.key

    @classmethod
    def for_data(cls, data):
        """Return the session for a payload, creating it if needed."""
        key = session_key(data)
        if key is None:
            return None
        cwd = session_cwd(data)
        session, created = cls.objects.get_or_create(
            key=key, defaults={"cwd": cwd} if cwd is not None else None
        )
        if not created and cwd is not None and cwd != session.cwd:
            session.cwd = cwd
            session.save(update_fields=["cwd", "updated"])
        return session


SEARCH_CONFIG = "simple"

# Word characters minus "_", mirroring the Postgres tokenizer: SECRET_KEY
# tokenizes as "secret key", never as one word.
_SEARCH_WORD = re.compile(r"[^\W_]+")


def search_tsquery(term):
    """Turn a free-text term into a prefix-matching Postgres tsquery.

    Words are ANDed and matched from their start; punctuation only separates
    words. Word order is deliberately not enforced: GIN rechecks the whole
    payload for phrase queries, which turns common words into a full scan.
    A one-letter term (an elision, or operators like "c++") would prefix-match
    nearly everything: it is dropped unless the term holds nothing else.
    """
    words = _SEARCH_WORD.findall(term)
    if not words:
        return None
    if any(len(w) > 1 for w in words):
        words = [w for w in words if len(w) > 1]
    words = [w.lower() for w in words]
    return " & ".join(f"{w}:*" if len(w) > 1 else w for w in words) or None


def payload_search_vector():
    """Full-text vector for a payload, matching the ``Hoard`` search index."""
    return SearchVector(Cast("data", TextField()), config=SEARCH_CONFIG)


class HoardQuerySet(models.QuerySet):
    def search(self, term):
        """Restrict to payloads matching ``term`` in any stored JSON value.

        This covers prompts, completions and metadata, across languages.
        Words match from their start and all must match. Prompt messages are
        delta-encoded, so a message matches the row where it was first stored.
        """
        tsquery = search_tsquery(term)
        if tsquery is None:
            return self
        return self.alias(_search=payload_search_vector()).filter(
            _search=SearchQuery(tsquery, config=SEARCH_CONFIG, search_type="raw")
        )


class Hoard(models.Model):
    id = models.UUIDField(
        default=uuid.uuid4, editable=False, primary_key=True, db_index=True
    )
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, related_name="hoards"
    )
    session = models.ForeignKey(
        Session,
        on_delete=models.SET_NULL,
        related_name="hoards",
        null=True,
        blank=True,
    )
    recorded = models.DateTimeField(auto_now_add=True)
    data = models.JSONField(default=dict, editable=False)
    model_key = models.CharField(
        max_length=MODEL_KEY_MAX_LENGTH,
        blank=True,
        null=True,
        help_text="Model from the payload's gen_ai.request.model.",
    )

    objects = HoardQuerySet.as_manager()

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is None or "data" in update_fields:
            self.model_key = hoard_model_key(self.data)
            if update_fields is not None and "model_key" not in update_fields:
                kwargs["update_fields"] = [*update_fields, "model_key"]
        if self.session_id is None and (
            update_fields is None or "session" in update_fields
        ):
            session = Session.for_data(self.data)
            if session is not None:
                self.session = session
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.category.name}: {str(self.data)[:100]}..."

    def expanded_data(self) -> dict:
        """Data with ``span.input.messages`` restored from the prompt deltas.

        flatten_openrouter stores only the messages appended since the previous
        request of the same session, linked through ``data["prompt"]["base"]``.
        """
        data = copy.deepcopy(self.data)
        prompt = self.data.get("prompt") if isinstance(self.data, dict) else None
        if not isinstance(prompt, dict) or not prompt.get("base"):
            return data
        chain, seen, base = [self], {str(self.pk)}, prompt["base"]
        while base:
            node = Hoard.objects.filter(pk=base).only("data").first()
            if node is None or str(node.pk) in seen:
                break
            chain.append(node)
            seen.add(str(node.pk))
            parent = node.data.get("prompt")
            base = parent.get("base") if isinstance(parent, dict) else None
        messages = []
        for node in reversed(chain):
            span_input = node.data.get("span.input")
            if isinstance(span_input, dict):
                messages.extend(span_input.get("messages") or [])
        span_input = data.get("span.input")
        if isinstance(span_input, dict) and "messages" in span_input:
            data["span.input"] = {**span_input, "messages": messages}
        return data

    class Meta:
        ordering = ["-recorded"]
        indexes = [
            GinIndex(payload_search_vector(), name="hoard_data_search_idx"),
            models.Index(fields=["model_key"], name="hoard_model_key_idx"),
        ]
