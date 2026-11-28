import copy
import uuid

import sentry_sdk
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.fields.json import KeyTextTransform
from django.utils.module_loading import import_string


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


class Hoard(models.Model):
    id = models.UUIDField(
        default=uuid.uuid4, editable=False, primary_key=True, db_index=True
    )
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, related_name="hoards"
    )
    recorded = models.DateTimeField(auto_now_add=True)
    data = models.JSONField(default=dict, editable=False)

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
            models.Index(
                KeyTextTransform("session.id", "data"),
                models.F("recorded").desc(),
                name="hoard_session_recorded_idx",
            ),
        ]
