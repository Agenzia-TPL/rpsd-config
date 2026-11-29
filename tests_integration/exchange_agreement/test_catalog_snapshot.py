# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Technical catalog export contract, authorization and concurrent PostgreSQL reads."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, transaction
from django.test import TransactionTestCase, override_settings

from rpsd_config.exchange_agreement import models
from rpsd_config.exchange_agreement.services import catalog_snapshot
from rpsd_config.server.m2m_auth import M2MTokenValidationError

URL = "/exchange_agreement/api/v1/technical-catalog/snapshot"
TOKEN = "rpsd_config.exchange_agreement.api.validate_m2m_token"


@override_settings(
    CONFIG_CATALOG_INSTANCE_ID="fixture", CONFIG_CATALOG_READER_CLIENT_IDS="reader"
)
class CatalogSnapshotTests(TransactionTestCase):
    def test_empty_golden_and_local_permission(self):
        models.ValidationTypeVersion.objects.all().delete()
        actor = get_user_model().objects.create_superuser(username="owner")
        get_user_model().objects.create_user(username="ordinary")
        with TemporaryDirectory() as folder:
            path = Path(folder) / "export.json"
            call_command("export_catalog_snapshot", out=path, actor=actor.username)
            original = path.read_bytes()
            with self.assertRaises(CommandError):
                call_command("export_catalog_snapshot", out=path, actor="ordinary")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        data = json.loads(original)
        self.assertEqual(
            data["revision"],
            "f8c0fc86473f0215a50ab3d73e5dfcfb5d051afc9890ebf1ac8c41e306fd931c",
        )
        with patch(TOKEN, return_value={"azp": "reader"}):
            response = self.client.get(URL, HTTP_AUTHORIZATION="Bearer signed")
        self.assertEqual(response.status_code, 200)
        remote = response.json()
        for obj in (remote, data):
            obj.pop("exported_at")
        self.assertEqual(remote, data)

    def test_legacy_conformance_fixture_shared_with_tools(self):
        models.ValidationTypeVersion.objects.all().delete()
        dataset = models.Dataset.objects.create(code="netex", name="Mobilità")
        models.DatasetSpecification.objects.create(
            dataset=dataset,
            code="NeTEx-Legacy",
            version="pilot",
            format="xml",
            metadata={"legacy": True},
        )
        flow = models.OrchestrationFlowVersion.objects.create(
            code="legacy-flow",
            version="alpha",
            name="Flusso",
            description="Condiviso",
            deployment_name="flow/alpha",
        )
        for code in ("one", "two"):
            models.ProcessingProfileVersion.objects.create(
                code=code,
                version="1",
                name=code,
                description="Profilo",
                orchestration_flow_version=flow,
            )
        self.assertEqual(
            catalog_snapshot.export_snapshot()["revision"],
            "f8a070509fd2f85305992bfca4a90fc327e07539642a1e5b9c7e789747c19ea6",
        )

    def test_dangling_xsd_reference_preserves_previous_export(self):
        actor = get_user_model().objects.create_superuser(username="owner")
        pair, _ = models.ValidationTypeVersion.objects.get_or_create(
            validation_type="xsd_bundle",
            language_version="1.0",
        )
        rule = models.ValidationRule.objects.create(code="XSD", name="Schema")
        descriptor = {
            "asset_code": "missing",
            "asset_version": "1",
            "entrypoint": "missing.xsd",
            "bundle_sha256": "1" * 64,
        }
        models.ValidationRuleVersion.objects.create(
            rule=rule,
            version="1",
            name="Schema",
            validation_type_version=pair,
            result_contract="structured_report",
            definition=json.dumps(descriptor),
        )
        with TemporaryDirectory() as folder:
            path = Path(folder) / "catalog.json"
            path.write_bytes(b"previous")
            with self.assertRaisesRegex(CommandError, "XSD"):
                call_command("export_catalog_snapshot", out=path, actor=actor.username)
            self.assertEqual(path.read_bytes(), b"previous")
        with patch(TOKEN, return_value={"azp": "reader"}):
            self.assertEqual(
                self.client.get(URL, HTTP_AUTHORIZATION="Bearer signed").status_code,
                409,
            )

    def test_denied_readers(self):
        self.assertEqual(self.client.get(URL).status_code, 401)
        with patch(TOKEN, side_effect=M2MTokenValidationError("token-invalid")):
            self.assertEqual(
                self.client.get(URL, HTTP_AUTHORIZATION="Bearer expired").status_code,
                401,
            )
        with patch(TOKEN, return_value={"azp": "upload-only"}):
            self.assertEqual(
                self.client.get(URL, HTTP_AUTHORIZATION="Bearer signed").status_code,
                403,
            )

    def test_both_channels_see_only_whole_revisions(self):
        models.Dataset.objects.create(code="base", name="Già presente")
        for channel in ("file", "rest"):
            before = catalog_snapshot.export_snapshot()
            source_projection = catalog_snapshot.catalog_projection
            finished = False

            def writer():
                try:
                    with transaction.atomic():
                        dataset = models.Dataset.objects.create(
                            code=channel, name=channel
                        )
                        models.DatasetSpecification.objects.create(
                            code=channel + "-v1",
                            dataset=dataset,
                            version="1",
                            format="csv",
                        )
                finally:
                    connections.close_all()

            def project(section, actual, fields):
                nonlocal finished
                if section == "datasets" and not finished:
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        executor.submit(writer).result(timeout=20)
                    finished = True
                return source_projection(section, actual, fields)

            with patch.object(
                catalog_snapshot, "catalog_projection", side_effect=project
            ):
                if channel == "file":
                    data = json.loads(catalog_snapshot.snapshot_bytes())
                else:
                    with patch(TOKEN, return_value={"azp": "reader"}):
                        data = self.client.get(
                            URL, HTTP_AUTHORIZATION="Bearer signed"
                        ).json()
            self.assertTrue(finished)
            self.assertEqual(data["revision"], before["revision"])
            self.assertEqual(data["sections"], before["sections"])
            after = catalog_snapshot.export_snapshot()
            self.assertNotEqual(after["revision"], before["revision"])
            spec = next(
                row
                for row in after["sections"]["dataset_specifications"]
                if row["record"]["dataset"] == channel
            )
            self.assertEqual(spec["status"], "draft")
