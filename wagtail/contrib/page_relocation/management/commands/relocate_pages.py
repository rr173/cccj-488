"""
Local entry point for the section relocation workflow.

Examples (JSON spec file)::

    [
        {
            "page_id": 10,
            "new_parent_id": 5,
            "new_slug": "music",
            "target_site_id": 2
        }
    ]

Preview (read-only, changes nothing)::

    python manage.py relocate_pages preview --specs spec.json --user-id 1

Create a persisted preview batch and print its id + fingerprint::

    python manage.py relocate_pages preview --specs spec.json --user-id 1 --persist

Execute a persisted batch (the fingerprint is checked again)::

    python manage.py relocate_pages execute --batch-id 7 --user-id 1

Inspect the recorded outcome::

    python manage.py relocate_pages result --batch-id 7
"""

import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from wagtail.contrib.page_relocation.api import (
    RelocationValidationError,
    build_preview,
    create_preview_batch,
    execute_batch,
    get_batch_result,
)
from wagtail.contrib.page_relocation.exceptions import RelocationError


class Command(BaseCommand):
    help = "Preview, execute and inspect batch section relocations."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        p_preview = sub.add_parser("preview", help="Build a (read-only) preview.")
        p_preview.add_argument("--specs", required=True, help="JSON file with specs.")
        p_preview.add_argument(
            "--user-id", type=int, default=None, help="Operator user id."
        )
        p_preview.add_argument(
            "--persist",
            action="store_true",
            help="Persist the preview as an executable batch.",
        )

        p_exec = sub.add_parser("execute", help="Apply a persisted preview batch.")
        p_exec.add_argument("--batch-id", type=int, required=True)
        p_exec.add_argument("--user-id", type=int, default=None)

        p_result = sub.add_parser("result", help="Show a batch's recorded result.")
        p_result.add_argument("--batch-id", type=int, required=True)

    def handle(self, *args, **options):
        handler = getattr(self, f"handle_{options['action']}")
        handler(options)

    def _load_specs(self, path):
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(f"Cannot read specs file {path}: {exc}") from exc

    def _user(self, user_id):
        if user_id is None:
            return None
        user = get_user_model().objects.filter(pk=user_id).first()
        if user is None:
            raise CommandError(f"User {user_id} does not exist.")
        return user

    def handle_preview(self, options):
        specs = self._load_specs(options["specs"])
        user = self._user(options["user_id"])
        if options["persist"]:
            try:
                batch, preview = create_preview_batch(specs, user)
            except RelocationValidationError as exc:
                self._fail(exc)
            preview = dict(preview)
            preview["batch_id"] = batch.pk
        else:
            try:
                preview = build_preview(specs, user=user)
            except RelocationValidationError as exc:
                self._fail(exc)
        self.stdout.write(json.dumps(preview, indent=2, default=str))
        if not preview["valid"]:
            raise CommandError("Preview is not valid.")

    def handle_execute(self, options):
        user = self._user(options["user_id"])
        try:
            result = execute_batch(options["batch_id"], user)
        except RelocationError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, indent=2, default=str))

    def handle_result(self, options):
        try:
            result = get_batch_result(options["batch_id"])
        except Exception as exc:  # batch missing etc.
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, indent=2, default=str))

    def _fail(self, exc):
        payload = {
            "valid": False,
            "errors": [
                {"page_id": page_id, "message": message}
                for page_id, message in exc.errors
            ],
        }
        self.stdout.write(json.dumps(payload, indent=2))
        raise CommandError("Preview is not valid.")
