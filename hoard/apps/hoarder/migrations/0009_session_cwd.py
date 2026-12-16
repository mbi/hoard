import re

from django.db import migrations, models

_CWD_RE = re.compile(
    r"<system-reminder>\s*Today:\s*\d{4}-\d{2}-\d{2};\s*"
    r"current working directory:\s*'([^']+)'\.",
    re.DOTALL,
)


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


def _session_cwd(data):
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
        for match in _CWD_RE.finditer(_content_text(message.get("content"))):
            path = match.group(1).rstrip("/\\")
            segment = re.split(r"[\\/]", path)[-1]
            if segment and len(segment) <= 255:
                cwd = segment
    return cwd


def backfill_cwd(apps, schema_editor):
    Hoard = apps.get_model("hoarder", "Hoard")
    Session = apps.get_model("hoarder", "Session")
    latest = {}
    rows = (
        Hoard.objects.filter(session__isnull=False)
        .order_by("recorded", "id")
        .values_list("session_id", "data")
        .iterator(chunk_size=500)
    )
    for session_id, data in rows:
        cwd = _session_cwd(data)
        if cwd is not None:
            latest[session_id] = cwd
    batch = []
    for session_id, cwd in latest.items():
        batch.append(Session(pk=session_id, cwd=cwd))
        if len(batch) >= 500:
            Session.objects.bulk_update(batch, ["cwd"])
            batch.clear()
    if batch:
        Session.objects.bulk_update(batch, ["cwd"])


class Migration(migrations.Migration):

    dependencies = [
        ("hoarder", "0008_hoard_data_search_idx"),
    ]

    operations = [
        migrations.AddField(
            model_name="session",
            name="cwd",
            field=models.CharField(
                blank=True,
                help_text="Last segment of the session's working directory.",
                max_length=255,
                null=True,
            ),
        ),
        migrations.RunPython(backfill_cwd, migrations.RunPython.noop),
    ]
