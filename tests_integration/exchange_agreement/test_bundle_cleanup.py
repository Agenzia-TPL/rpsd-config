# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Confirm the displayed cleanup plan against a real, concurrently edited catalog."""

import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from rpsd_config.exchange_agreement import models
from rpsd_config.exchange_agreement.services import bundle_cleanup
from rpsd_config.exchange_agreement.services.bundle_import import (
    apply_bundle,
    register_bundle,
)
from rpsd_config.exchange_agreement.services.bundle_materialization import _remember
from rpsd_config.exchange_agreement.services.draft_cleanup import MODELS
from rpsd_config.exchange_agreement.services.formal_definitions import (
    LANGUAGE_VERSION,
    verify_definition,
)
from rpsd_config.exchange_agreement.services.indicator_catalog import (
    publish_indicator_version,
)
from tests_integration.exchange_agreement.test_contract_configuration_revisions import (
    _ContractRevisionFixtureMixin,
)

pytestmark = pytest.mark.integration
BUNDLES = Path(__file__).parent / "fixtures" / "bundles"


def applied_import(actor):
    return models.BundleImport.objects.create(
        actor=actor, mode="test", state="applied", original_filename="test.zip"
    )


def track_creation(attempt, obj, section):
    item = _remember(
        attempt,
        section,
        obj.code,
        obj,
        {"code": obj.code},
        created=True,
        actor=attempt.actor,
    )
    item.save()
    return item


def run_contending_transactions(first, second, *, before_delete=False):
    """Wait for a real lock conflict before deletion or before the writer commits."""

    def competitor():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '10s'")
            return second()
        finally:
            connections.close_all()

    primary = connections["default"]
    commit = primary.commit
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = None

        def wait_for_competitor():
            nonlocal future
            future = pool.submit(competitor)
            deadline = time.monotonic() + 5
            with primary.cursor() as cursor:
                while True:
                    cursor.execute("SELECT pg_stat_clear_snapshot()")
                    cursor.execute(
                        "SELECT EXISTS (SELECT FROM pg_stat_activity "
                        "WHERE datname = current_database() AND "
                        "pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                    )
                    if cursor.fetchone()[0]:
                        break
                    if future.done():
                        future.result()
                        raise AssertionError(
                            "The competing write completed before commit"
                        )
                    if time.monotonic() >= deadline:
                        raise AssertionError(
                            "PostgreSQL did not observe a lock conflict"
                        )
                    time.sleep(0.01)

        def commit_after_contention():
            try:
                wait_for_competitor()
            except BaseException:
                primary.rollback()
                raise
            commit()

        if before_delete:
            order = bundle_cleanup._delete_order

            def order_after_contention(candidates):
                wait_for_competitor()
                return order(candidates)

            boundary = patch.object(
                bundle_cleanup, "_delete_order", order_after_contention
            )
        else:
            boundary = patch.object(primary, "commit", commit_after_contention)
        with boundary:
            first_result = first()
        assert future is not None
        return first_result, future.result(timeout=15)


class BundleCleanupTests(TransactionTestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser(username="owner")
        self.attempt = applied_import(self.actor)

    def dataset(self, code):
        dataset = models.Dataset.objects.create(code=code, name=code)
        track_creation(self.attempt, dataset, "datasets")
        return dataset

    def preview(self):
        return bundle_cleanup.cleanup_bundle(self.attempt.pk, actor=self.actor)

    def confirm(self, plan_digest):
        return bundle_cleanup.cleanup_bundle(
            self.attempt.pk, actor=self.actor, apply=True, plan_digest=plan_digest
        )

    def test_two_fid_deliveries_preserve_the_edited_draft_and_shared_catalog(self):
        with (
            TemporaryDirectory() as folder,
            override_settings(
                CONFIG_ASSETS_STORAGE_PROVIDER="fs",
                CONFIG_ASSETS_STORAGE_FS_BASE_PATH=folder,
                CONFIG_ASSETS_RABBITMQ_ENABLED=False,
            ),
        ):
            imports = []
            for name in ("fid-0.7.0.zip", "fid-0.8.0.zip"):
                with (BUNDLES / name).open("rb") as upload:
                    attempt, report = register_bundle(
                        upload, actor=self.actor, mode="test", filename=name
                    )
                self.assertEqual(attempt.state, "preview", report["issues"])
                report = apply_bundle(attempt.pk, actor=self.actor)
                self.assertTrue(report["applied"], report["issues"])
                imports.append(attempt)
            self.attempt, other = imports
            second = models.ProcessingProfileVersion.objects.get(code="fid-v2")
            link = second.indicator_version_links.order_by("pk").first()
            link.delete()
            models.Dataset.objects.create(code="independent", name="Altro dataset")
            preview = self.preview()
            first = models.ProcessingProfileVersion.objects.get(code="fid-v1")
            expected = {("processingprofileversion", first.pk)}
            for links in (first.indicator_version_links, first.input_flow_links):
                expected.update(
                    (links.model._meta.model_name, pk)
                    for pk in links.values_list("pk", flat=True)
                )
            items = self.attempt.items.filter(
                pk__in=[entry["item_id"] for entry in preview["candidates"]]
            )
            self.assertEqual(
                set(items.values_list("content_type__model", "object_id")), expected
            )

            def catalog():
                rows = {}
                for name in MODELS | {"configurationasset"}:
                    model = apps.get_model("exchange_agreement", name)
                    for row in model.objects.values():
                        rows[name, row[model._meta.pk.attname]] = row
                return rows

            before = catalog()
            files = {p: p.read_bytes() for p in Path(folder).rglob("*") if p.is_file()}
            other.refresh_from_db()
            history = other.reports
            self.confirm(preview["plan_digest"])
            self.assertEqual(
                catalog(), {k: v for k, v in before.items() if k not in expected}
            )
            self.assertEqual(
                files,
                {p: p.read_bytes() for p in Path(folder).rglob("*") if p.is_file()},
            )
            other.refresh_from_db()
            self.assertEqual(other.reports, history)
            self.assertEqual(other.state, "applied")

    def test_admin_forms_bind_visible_candidates_even_when_counts_match(self):
        x, y, z = (
            self.dataset(code) for code in ("candidate-x", "candidate-y", "candidate-z")
        )
        dependency = models.DatasetSpecification.objects.create(
            code="outside", version="1", dataset=z, format="csv"
        )
        self.client.force_login(self.actor)
        second_client = Client()
        second_client.force_login(
            get_user_model().objects.create_superuser(username="other")
        )
        operation = "admin:exchange_agreement_bundleimport_operation"
        preview_url = reverse(operation, args=[self.attempt.pk, "cleanup-preview"])
        confirm_url = reverse(operation, args=[self.attempt.pk, "cleanup-apply"])

        def form(client, visible, absent):
            page = client.post(preview_url, follow=True)
            self.assertEqual(page.status_code, 200)
            body = re.search(
                rf'<form [^>]*action="{re.escape(confirm_url)}"[^>]*>(.*?)</form>',
                page.content.decode(),
                re.DOTALL,
            ).group(1)
            for obj in visible:
                self.assertInHTML(f"<li>datasets · {obj.code}</li>", body)
            self.assertNotIn(absent.code, body)
            self.assertIn("Conferma la pulizia di 2 record", body)
            token = re.search(r'name="plan_digest" value="([a-f0-9]{64})"', body)
            self.assertIsNotNone(token)
            return {"plan_digest": token.group(1)}

        old_form = form(self.client, (x, y), z)
        dependency.dataset = y
        dependency.save()
        current_form = form(second_client, (x, z), y)
        self.assertNotEqual(old_form, current_form)
        rejected = self.client.post(confirm_url, old_form, follow=True)
        self.assertContains(rejected, "Ricalcolarla")
        self.assertEqual(models.Dataset.objects.count(), 3)
        second_client.post(confirm_url, current_form)
        self.assertEqual(
            list(models.Dataset.objects.values_list("pk", flat=True)), [y.pk]
        )

    def test_cli_and_api_replay_only_the_successful_plan(self):
        self.dataset("one")
        self.client.force_login(self.actor)
        url = f"/exchange_agreement/api/bundle-imports/{self.attempt.pk}"
        preview = self.client.post(url + "/cleanup/preview")
        self.assertEqual(preview.status_code, 200, preview.content)
        token = preview.json()["plan_digest"]
        options = {"cleanup_apply": self.attempt.pk, "actor": self.actor.username}
        with self.assertRaises(CommandError):
            call_command("import_technical_profile_bundle", **options)
        other = applied_import(self.actor)
        other_token = bundle_cleanup.cleanup_bundle(other.pk, actor=self.actor)[
            "plan_digest"
        ]
        with self.assertRaises(CommandError):
            call_command(
                "import_technical_profile_bundle", plan_digest=other_token, **options
            )
        output = io.StringIO()
        call_command(
            "import_technical_profile_bundle",
            plan_digest=token,
            stdout=output,
            **options,
        )
        success = json.loads(output.getvalue())
        for data, status in (
            ({"plan_digest": token}, 200),
            ({"plan_digest": other_token}, 409),
            ({}, 409),
        ):
            response = self.client.post(
                url + "/cleanup/apply", data, content_type="application/json"
            )
            self.assertEqual(response.status_code, status, response.content)
            if status == 200:
                self.assertEqual(response.json(), success)
            else:
                self.assertIn("stage=cleanup", response.json()["detail"])
        self.assertEqual(LogEntry.objects.filter(action_flag=DELETION).count(), 1)
        self.assertEqual(self.client.get(url + "/report?stage=cleanup").json(), success)

    def test_legacy_cleaned_import_has_readable_history_and_rejects_replay(self):
        old = {
            "import_id": str(self.attempt.pk),
            "applied": True,
            "candidates": [],
            "preserved": [],
            "reused": [],
        }
        self.attempt.state = "cleaned"
        self.attempt.reports = {"cleanup": old}
        self.attempt.save()
        for token in (None, "0" * 64):
            with self.assertRaisesMessage(ValidationError, "report storico"):
                self.confirm(token)
        self.client.force_login(self.actor)
        url = f"/exchange_agreement/api/bundle-imports/{self.attempt.pk}/report"
        self.assertEqual(self.client.get(url, {"stage": "cleanup"}).json(), old)

    def test_legacy_applied_import_requires_a_fresh_preview(self):
        self.dataset("legacy")
        legacy = self.preview()
        token = legacy.pop("plan_digest")
        self.attempt.reports = {"cleanup_preview": legacy}
        self.attempt.save(update_fields=["reports"])
        with self.assertRaisesMessage(ValidationError, "Ricalcolarla"):
            self.confirm(token)
        self.assertTrue(models.Dataset.objects.filter(code="legacy").exists())
        self.assertEqual(self.preview()["plan_digest"], token)
        self.assertTrue(self.confirm(token)["applied"])

    def test_failure_after_delete_rolls_back_then_same_preview_can_succeed(self):
        self.dataset("first")
        self.dataset("second")
        preview = self.preview()
        token = preview["plan_digest"]
        original = models.Dataset.delete

        def fail_after_delete(obj):
            original(obj)
            raise RuntimeError("interruzione simulata")

        with (
            patch.object(models.Dataset, "delete", fail_after_delete),
            self.assertRaises(RuntimeError),
        ):
            self.confirm(token)
        self.assertEqual(models.Dataset.objects.count(), 2)
        self.assertFalse(LogEntry.objects.filter(action_flag=DELETION).exists())
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.reports, {"cleanup_preview": preview})
        self.assertEqual(
            set(self.attempt.items.values_list("status", flat=True)), {"applied"}
        )
        self.assertTrue(self.confirm(token)["applied"])

    def pending_profile_and_link(self):
        flow = models.OrchestrationFlowVersion.objects.create(
            code="flow",
            version="1",
            name="Flow",
            description="Test",
            deployment_name="flow/test",
        )
        profile = models.ProcessingProfileVersion.objects.create(
            code="draft",
            version="1",
            name="Draft",
            description="Test",
            orchestration_flow_version=flow,
        )
        track_creation(self.attempt, profile, "processing_profile")
        indicator = models.Indicator.objects.create(
            code="speed", name="Speed", description="Operating speed"
        )
        version = models.IndicatorVersion.objects.create(
            indicator=indicator,
            code="speed-v1",
            version="1",
            description="Test",
            formula_description="Speed",
        )
        return profile, version

    def test_relational_writer_commits_first(self):
        profile, version = self.pending_profile_and_link()
        token = self.preview()["plan_digest"]

        def writer():
            return models.ProcessingProfileIndicatorVersion.objects.create(
                processing_profile_version=profile, indicator_version=version
            )

        with self.assertRaisesMessage(ValidationError, "cambiata"):
            run_contending_transactions(writer, lambda: self.confirm(token))
        self.assertTrue(
            profile.indicator_version_links.filter(indicator_version=version).exists()
        )
        self.assertEqual(self.preview()["preserved"][0]["reason"], "shared_reference")

    def test_cleanup_commits_before_relational_writer(self):
        profile, version = self.pending_profile_and_link()
        token = self.preview()["plan_digest"]

        def writer():
            return models.ProcessingProfileIndicatorVersion.objects.create(
                processing_profile_version=profile, indicator_version=version
            )

        with self.assertRaises(models.ProcessingProfileVersion.DoesNotExist):
            run_contending_transactions(
                lambda: self.confirm(token), writer, before_delete=True
            )
        self.assertFalse(models.ProcessingProfileVersion.objects.exists())
        self.assertFalse(models.ProcessingProfileIndicatorVersion.objects.exists())
        self.assertTrue(models.IndicatorVersion.objects.filter(pk=version.pk).exists())

    def test_edit_waiting_for_cleanup_cannot_recreate_a_deleted_dataset(self):
        old = self.dataset("edited")
        token = self.preview()["plan_digest"]

        def writer():
            old.name = "Updated after preview"
            old.save()

        with self.assertRaisesMessage(ValidationError, "eliminato"):
            run_contending_transactions(
                lambda: self.confirm(token), writer, before_delete=True
            )
        self.assertFalse(models.Dataset.objects.filter(pk=old.pk).exists())

    def test_admin_edit_waiting_for_cleanup_reports_the_conflict(self):
        old = self.dataset("edited")
        token = self.preview()["plan_digest"]
        self.client.force_login(self.actor)
        url = reverse(
            "admin:admin_dataset_exchange_datasetadminproxy_change", args=[old.pk]
        )

        def writer():
            return self.client.post(
                url,
                {
                    "code": old.code,
                    "name": "Modified",
                    "status": "active",
                    "_save": "1",
                },
                follow=True,
            )

        _, response = run_contending_transactions(
            lambda: self.confirm(token), writer, before_delete=True
        )
        self.assertContains(response, "Salvataggio annullato")
        self.assertFalse(models.Dataset.objects.filter(pk=old.pk).exists())

    def test_simultaneous_confirmations_return_one_success(self):
        self.dataset("one")
        token = self.preview()["plan_digest"]
        first, replay = run_contending_transactions(
            lambda: self.confirm(token), lambda: self.confirm(token), before_delete=True
        )
        self.assertEqual(first, replay)
        self.assertEqual(LogEntry.objects.filter(action_flag=DELETION).count(), 1)

    def test_unrelated_write_can_commit_during_apply(self):
        self.dataset("one")
        other = models.Dataset.objects.create(code="independent", name="Old")
        token = self.preview()["plan_digest"]

        def writer():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '4s'")
                other.name = "Edited"
                other.save(update_fields=["name"])
            finally:
                connections.close_all()

        original_order = bundle_cleanup._delete_order

        def after_check(candidates):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(writer).result(timeout=5)
            return original_order(candidates)

        with patch.object(bundle_cleanup, "_delete_order", after_check):
            self.confirm(token)
        other.refresh_from_db()
        self.assertEqual(other.name, "Edited")


class SnapshotWriterTests(_ContractRevisionFixtureMixin, TransactionTestCase):
    def setUp(self):
        # The candidate is reached only by its code in a formal consistency check.
        self.actor = get_user_model().objects.create_superuser(username="importer")
        self.attempt = applied_import(self.actor)
        indicator = models.Indicator.objects.create(
            code="context",
            name="Context",
            description="Comparison set",
            formula_symbol="CONTEXT",
        )
        self.context = models.IndicatorVersion.objects.create(
            indicator=indicator,
            code="context-v1",
            version="1",
            description="Context",
            formula_description="Context",
            definition_kind="base",
            formula_language_version=LANGUAGE_VERSION,
        )
        track_creation(self.attempt, self.context, "indicator_versions")
        self.token = bundle_cleanup.cleanup_bundle(self.attempt.pk, actor=self.actor)[
            "plan_digest"
        ]

    def confirm(self):
        return bundle_cleanup.cleanup_bundle(
            self.attempt.pk, actor=self.actor, apply=True, plan_digest=self.token
        )

    def write_snapshot(self):
        def publish_with_context(version, *, actor):
            version.indicator.formula_symbol = "DISTANCE"
            version.indicator.save()
            version.definition_kind = "base"
            version.formula_language_version = LANGUAGE_VERSION
            version.consistency_checks = "DISTANCE = CONTEXT"
            version.save()
            version = verify_definition(
                version, actor=actor, context_bindings={"CONTEXT": self.context.code}
            )
            return publish_indicator_version(version, actor=actor)

        with (
            transaction.atomic(),
            patch(
                "tests_integration.exchange_agreement.test_contract_configuration_revisions.publish_indicator_version",
                side_effect=publish_with_context,
            ),
        ):
            super().setUp()
            revision = self._revision(number=1, valid_from=self.contract.start_date)
            selected = revision.indicator_configurations.get()
            selected.thresholds = {}
            selected.penalties = {}
            selected.save()
            return self._approve_first_revision(revision)

    def test_snapshot_writer_commits_first(self):
        with self.assertRaisesMessage(ValidationError, "cambiata"):
            run_contending_transactions(self.write_snapshot, self.confirm)
        revision = models.ContractConfigurationRevision.objects.get(status="approved")
        metadata = revision.configuration_snapshot["formal_metadata"][
            self.profile_indicator.indicator_version.code
        ]
        self.assertIn(
            self.context.code, [entry["code"] for entry in metadata["definitions"]]
        )
        self.assertTrue(
            models.IndicatorVersion.objects.filter(pk=self.context.pk).exists()
        )

    def test_cleanup_commits_before_code_is_resolved(self):
        with self.assertRaisesMessage(
            ValidationError, "Contesto di verifica non risolto"
        ):
            run_contending_transactions(
                self.confirm, self.write_snapshot, before_delete=True
            )
        self.assertFalse(
            models.IndicatorVersion.objects.filter(pk=self.context.pk).exists()
        )
        self.assertFalse(models.ContractConfigurationRevision.objects.exists())

    def test_prepared_revision_waits_for_cleanup_before_approval(self):
        # This writer only approves an already prepared revision. No earlier
        # verification or publication in its transaction can acquire the graph lock.
        super().setUp()
        revision = self._revision(number=1, valid_from=self.contract.start_date)
        _, approved = run_contending_transactions(
            self.confirm,
            lambda: self._approve_first_revision(revision),
            before_delete=True,
        )
        self.assertEqual(approved.status, "approved")
        self.assertNotIn(self.context.code, json.dumps(approved.configuration_snapshot))

    def test_stale_draft_edit_cannot_overwrite_an_approved_snapshot(self):
        super().setUp()
        revision = self._revision(number=1, valid_from=self.contract.start_date)
        stale = models.ContractConfigurationRevision.objects.get(pk=revision.pk)

        def writer():
            stale.change_reason = "Late draft edit"
            stale.save()

        with self.assertRaises(ValidationError):
            run_contending_transactions(
                lambda: self._approve_first_revision(revision), writer
            )
        revision.refresh_from_db()
        self.assertEqual(revision.status, "approved")
        self.assertTrue(revision.snapshot_checksum)
