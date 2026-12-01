# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError

from rpsd_config.exchange_agreement.bundle_models import BundleImport
from rpsd_config.exchange_agreement.services.bundle_cleanup import cleanup_bundle
from rpsd_config.exchange_agreement.services.bundle_import import (
    apply_bundle,
    register_bundle,
)
from rpsd_config.exchange_agreement.services.configuration_handoff import json_text


class Command(BaseCommand):
    help = (
        "Registra un bundle e prepara l’anteprima. L’applicazione usa l’ID dell’import."
    )

    def add_arguments(self, parser):
        actions = parser.add_mutually_exclusive_group(required=True)
        actions.add_argument("--bundle", type=Path)
        actions.add_argument("--apply", type=int, metavar="IMPORT_ID")
        actions.add_argument("--cleanup-preview", type=int, metavar="IMPORT_ID")
        actions.add_argument("--cleanup-apply", type=int, metavar="IMPORT_ID")
        parser.add_argument("--plan-digest", help="Impronta dell’anteprima di pulizia.")
        parser.add_argument("--mode", choices=BundleImport.Mode.values)
        parser.add_argument("--actor", required=True)

    def handle(self, *args, **options):
        source = options["bundle"]
        if options["plan_digest"] is not None and options["cleanup_apply"] is None:
            raise CommandError("--plan-digest richiede --cleanup-apply.")
        if source is None and options["mode"] is not None:
            raise CommandError("Scegliere la modalità quando si registra il bundle.")
        users = get_user_model()
        try:
            actor = users.objects.get(**{users.USERNAME_FIELD: options["actor"]})
            if source:
                with source.open("rb") as upload:
                    _, report = register_bundle(
                        upload,
                        actor=actor,
                        mode=options["mode"] or BundleImport.Mode.NORMAL,
                        filename=source.name,
                    )
            elif options["apply"] is not None:
                report = apply_bundle(options["apply"], actor=actor)
            else:
                cleanup_apply = options["cleanup_apply"] is not None
                report = cleanup_bundle(
                    options["cleanup_apply"]
                    if cleanup_apply
                    else options["cleanup_preview"],
                    actor=actor,
                    apply=cleanup_apply,
                    plan_digest=options["plan_digest"],
                )
        except (ObjectDoesNotExist, OSError, PermissionDenied, ValidationError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json_text(report))
        if report.get("outcome") == "rejected":
            raise CommandError("Import rifiutato. Consultare il report.")
