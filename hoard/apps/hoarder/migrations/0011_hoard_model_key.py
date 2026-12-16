from django.contrib.postgres.operations import (
    AddIndexConcurrently,
    RemoveIndexConcurrently,
)
from django.db import migrations, models


def backfill_model_key(apps, schema_editor):
    table = schema_editor.quote_name("hoarder_hoard")
    schema_editor.execute(
        f"""
        UPDATE {table}
        SET model_key = data ->> 'gen_ai.request.model'
        WHERE jsonb_typeof(data) = 'object'
          AND COALESCE(data ->> 'gen_ai.request.model', '') <> ''
          AND length(data ->> 'gen_ai.request.model') <= 255
        """
    )


class Migration(migrations.Migration):
    # Concurrent index operations cannot run inside a transaction.
    atomic = False

    dependencies = [
        ("hoarder", "0010_hoard_model_idx"),
    ]

    operations = [
        RemoveIndexConcurrently(
            model_name="hoard",
            name="hoard_model_idx",
        ),
        migrations.AddField(
            model_name="hoard",
            name="model_key",
            field=models.CharField(
                blank=True,
                help_text="Model from the payload's gen_ai.request.model.",
                max_length=255,
                null=True,
            ),
        ),
        migrations.RunPython(backfill_model_key, migrations.RunPython.noop),
        AddIndexConcurrently(
            model_name="hoard",
            index=models.Index(
                fields=["model_key"],
                name="hoard_model_key_idx",
            ),
        ),
    ]
