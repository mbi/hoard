"""Rewrite OpenRouter rows to the compact payload format."""

from django.core.management.base import BaseCommand
from django.db.models.fields.json import KeyTextTransform

from apps.hoarder.models import Category, Hoard
from apps.hoarder.preprocessing import (
    dedupe_openrouter_prompt,
    flatten_openrouter,
    slim_openrouter,
)

FLATTEN_PATH = f"{flatten_openrouter.__module__}.{flatten_openrouter.__name__}"


class Command(BaseCommand):
    help = (
        "Slim OpenRouter Hoards to the retained fields and delta-encode prompts "
        "against the previous row of the same session. Idempotent; run "
        "VACUUM FULL hoarder_hoard afterwards to reclaim disk space."
    )

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=200)
        parser.add_argument(
            "--limit", type=int, default=0, help="Only process the first N sessions."
        )
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        batch_size = options["batch_size"]
        categories = [
            category.pk
            for category in Category.objects.all()
            if FLATTEN_PATH in category.preprocessors
        ]
        rows = Hoard.objects.filter(category_id__in=categories)
        sessions = (
            rows.annotate(prompt_session=KeyTextTransform("session.id", "data"))
            .values_list("prompt_session", flat=True)
            .order_by()
            .distinct()
        )
        if options["limit"]:
            sessions = sessions[: options["limit"]]

        processed = skipped = 0
        for session in sessions:
            chain = (
                rows.annotate(prompt_session=KeyTextTransform("session.id", "data"))
                .filter(prompt_session=session)
                .order_by("recorded", "id")
                .only("id", "data", "recorded")
            )
            batch, previous = [], None
            for row in chain.iterator(chunk_size=batch_size):
                if not isinstance(row.data, dict):
                    skipped += 1
                    continue
                meta = row.data.get("prompt")
                if isinstance(meta, dict) and "sha" in meta:
                    previous = {"id": row.id, "sha": meta["sha"], "len": meta.get("len")}
                    skipped += 1
                    continue
                data = dedupe_openrouter_prompt(slim_openrouter(row.data), previous)
                meta = data.get("prompt")
                if isinstance(meta, dict):
                    previous = {"id": row.id, "sha": meta["sha"], "len": meta["len"]}
                if data == row.data:
                    skipped += 1
                    continue
                processed += 1
                if dry_run:
                    continue
                row.data = data
                batch.append(row)
                if len(batch) >= batch_size:
                    Hoard.objects.bulk_update(batch, ["data"])
                    batch.clear()

            if batch:
                Hoard.objects.bulk_update(batch, ["data"])

        orphans = (
            rows.annotate(prompt_session=KeyTextTransform("session.id", "data"))
            .filter(prompt_session__isnull=True)
            .only("id", "data")
        )
        for row in orphans.iterator(chunk_size=batch_size):
            data = slim_openrouter(row.data)
            if data == row.data:
                skipped += 1
                continue
            processed += 1
            if dry_run:
                continue
            row.data = data
            row.save(update_fields=["data"])

        verb = "would update" if dry_run else "updated"
        self.stdout.write(
            f"{verb} {processed} rows, skipped {skipped} already compacted"
        )
