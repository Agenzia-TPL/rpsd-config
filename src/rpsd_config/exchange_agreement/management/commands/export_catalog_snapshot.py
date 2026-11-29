# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Export the local technical catalog using an authorized operator identity."""

from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.management.base import BaseCommand, CommandError

from rpsd_config.exchange_agreement.services.catalog_snapshot import snapshot_bytes
from rpsd_config.exchange_agreement.services.configuration_exports import (
    ConfigurationExportError,
)
from rpsd_config.exchange_agreement.services.validation_catalog import (
    require_catalog_admin,
)


class Command(BaseCommand):
    help = "Esporta lo snapshot completo del catalogo tecnico."

    def add_arguments(self, parser):
        parser.add_argument("--out", type=Path, required=True)
        parser.add_argument("--actor", required=True)

    def handle(self, *args, **options):
        users = get_user_model()
        path = options["out"]
        try:
            actor = users.objects.get(**{users.USERNAME_FIELD: options["actor"]})
            require_catalog_admin(actor)
            content = snapshot_bytes()
            with TemporaryDirectory(dir=path.parent) as folder:
                tmp = Path(folder) / "snapshot"
                tmp.touch(mode=0o600)
                tmp.write_bytes(content)
                tmp.replace(path)
        except (
            users.DoesNotExist,
            PermissionDenied,
            OSError,
            ConfigurationExportError,
        ) as exc:
            raise CommandError(str(exc)) from exc
