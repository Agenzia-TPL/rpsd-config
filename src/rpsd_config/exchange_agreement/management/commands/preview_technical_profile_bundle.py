# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Preview a Tools profile bundle against the current Config database."""

from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.management.base import BaseCommand, CommandError

from rpsd_config.exchange_agreement.services.bundle_preview import preview_bundle
from rpsd_config.exchange_agreement.services.configuration_handoff import json_text


class Command(BaseCommand):
    help = "Verifica ZIP config-bundle-v1 e anteprima del catalogo, in modalità test."

    def add_arguments(self, parser):
        parser.add_argument("--bundle", type=Path, required=True)
        parser.add_argument("--actor", required=True)
        parser.add_argument("--report", type=Path)

    def handle(self, *args, **options):
        path = options["bundle"]
        report_path = options["report"]
        if report_path and report_path.resolve() == path.resolve():
            raise CommandError("Il report deve avere un percorso diverso dal bundle.")
        users = get_user_model()
        try:
            actor = users.objects.get(**{users.USERNAME_FIELD: options["actor"]})
            with path.open("rb") as upload:
                report = preview_bundle(upload, actor=actor)
            rendered = json_text(report)
            if report_path:
                report_path.write_text(rendered, encoding="utf-8")
            self.stdout.write(rendered)
        except (users.DoesNotExist, PermissionDenied, OSError) as exc:
            raise CommandError(str(exc)) from exc
        if report["outcome"] == "rejected":
            raise CommandError("Bundle rifiutato. Consultare i dettagli del report.")
