# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Register uploads and apply a fresh catalog plan transactionally."""

import hashlib
import io
import logging
import zipfile
from pathlib import PurePosixPath
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone
from rpsd_core.config_bundle.issues import key_text
from rpsd_core.config_bundle.models import section_records

from rpsd_config.exchange_agreement.bundle_models import BundleImport, BundleImportItem
from rpsd_config.exchange_agreement.services.bundle_materialization import (
    materialize_bundle,
)
from rpsd_config.exchange_agreement.services.bundle_prefect import (
    bundle_deployments,
    check_deployments,
)
from rpsd_config.exchange_agreement.services.bundle_preview import (
    CATALOG,
    _catalog_actions,
)
from rpsd_config.exchange_agreement.services.bundle_reader import (
    bundle_issue,
    config_bundle_report,
    read_bundle,
)
from rpsd_config.exchange_agreement.services.configuration_assets import (
    _lock_asset_family,
    _record_asset_event_result,
    _storage_provider,
    publish_asset_event,
)
from rpsd_config.exchange_agreement.services.configuration_exports import (
    consistent_configuration_read,
)
from rpsd_config.exchange_agreement.services.formal_definitions import digest
from rpsd_config.exchange_agreement.services.indicator_dependencies import (
    lock_indicator_graph,
)
from rpsd_config.exchange_agreement.services.validation_catalog import (
    require_catalog_admin,
)

logger = logging.getLogger(__name__)


def _report(attempt, issues, data, *, stage, prefect_check="not_run", actions=None):
    report = config_bundle_report(
        issues,
        data,
        stage=stage,
        mode=attempt.mode,
        prefect_check=prefect_check,
    )
    report["import_id"] = str(attempt.pk)
    if actions is not None:
        report["actions"] = actions
    return report


def _save_report(attempt, report, state):
    attempt.state = state
    attempt.reports = {**attempt.reports, report["stage"]: report}
    attempt.save()


def _track_preview(attempt, bundle, report):
    records = {
        (section, key_text(section, record)): record
        for section in CATALOG
        for record in section_records(bundle, section)
    }
    BundleImportItem.objects.bulk_create(
        [
            BundleImportItem(
                bundle_import=attempt,
                section=a["section"],
                natural_key=a["key"],
                action=a["action"],
                status=a["status"],
                source_fingerprint=digest(records[a["section"], a["key"]]),
                diagnostics=[
                    i
                    for i in report["issues"]
                    if (i["section"], i["key"]) == (a["section"], a["key"])
                ],
            )
            for a in report.get("actions", [])
        ]
    )


def _discard_new_files(provider, urls):
    for url in reversed(urls):
        try:
            provider.delete(url)
        except Exception:  # noqa: BLE001 - attempt report must still be persisted
            logger.exception("Failed to remove an uncommitted bundle storage object")


def register_bundle(upload, *, actor, mode, filename):
    """Save original bytes and the first read/preview result for an upload."""
    require_catalog_admin(actor)
    if connection.in_atomic_block:
        raise RuntimeError(
            "Un import deve poter salvare il report fuori da altre transazioni."
        )
    if mode not in BundleImport.Mode.values:
        raise ValidationError("Modalità non valida.")
    attempt = BundleImport.objects.create(
        actor=actor,
        mode=mode,
        original_filename=PurePosixPath(filename).name[:255],
    )
    limit = settings.CONFIG_ASSETS_MAX_UPLOAD_BYTES
    try:
        raw = upload.read(limit + 1)
    except OSError:
        report = _report(
            attempt,
            [bundle_issue("bundle_read", "Impossibile leggere l'archivio caricato.")],
            None,
            stage="read",
        )
        _save_report(attempt, report, BundleImport.State.REJECTED)
        return attempt, report
    if len(raw) > limit:
        report = _report(
            attempt,
            [
                bundle_issue(
                    "bundle_read", "L'archivio supera il limite di caricamento."
                )
            ],
            None,
            stage="read",
        )
        _save_report(attempt, report, BundleImport.State.REJECTED)
        return attempt, report
    url = ""
    try:
        provider = _storage_provider()
        url, _ = provider.save(
            raw,
            filename="bundle.zip",
            what=f"bundle-imports/{uuid4().hex}",
            who="rpsd-config",
            content_type="application/zip",
        )
        attempt.archive_url = url
        attempt.archive_sha256 = hashlib.sha256(raw).hexdigest()
        attempt.save(update_fields=["archive_url", "archive_sha256", "updated_at"])
    except Exception:  # noqa: BLE001 - record rejected storage attempts
        logger.exception("Could not save original bundle")
        if url:
            _discard_new_files(provider, [url])
        attempt.archive_url = ""
        report = _report(
            attempt,
            [
                bundle_issue(
                    "bundle_storage", "Impossibile conservare l'archivio originale."
                )
            ],
            None,
            stage="read",
        )
        _save_report(attempt, report, BundleImport.State.REJECTED)
        return attempt, report

    bundle, data, issues = read_bundle(io.BytesIO(raw))
    if bundle:
        attempt.bundle_digest = bundle["digest"]
        attempt.schema_version = bundle["schema_version"]
        attempt.provenance = {k: bundle[k] for k in ("producer", "sources")}
    report = _report(attempt, issues, data, stage="read")
    _save_report(
        attempt,
        report,
        BundleImport.State.REJECTED if issues else BundleImport.State.RECEIVED,
    )
    if issues:
        return attempt, report

    with consistent_configuration_read():
        actions, issues = _catalog_actions(bundle)
    prefect, endpoint, remote = check_deployments(bundle_deployments(bundle), mode=mode)
    issues.extend(remote)
    if issues:
        for a in actions:
            a["status"] = "blocked"
    report = _report(
        attempt,
        issues,
        bundle,
        stage="preview",
        prefect_check=prefect,
        actions=actions,
    )
    with transaction.atomic():
        attempt.prefect_endpoint = endpoint
        attempt.prefect_checked_at = (
            timezone.now() if mode == BundleImport.Mode.NORMAL else None
        )
        _track_preview(attempt, bundle, report)
        _save_report(
            attempt,
            report,
            BundleImport.State.REJECTED if issues else BundleImport.State.PREVIEW,
        )
    return attempt, report


def _read_stored_bundle(attempt, provider):
    raw, _ = provider.load(attempt.archive_url)
    if hashlib.sha256(raw).hexdigest() != attempt.archive_sha256:
        raise ValidationError("L'impronta dello ZIP originale è cambiata.")
    bundle, data, issues = read_bundle(io.BytesIO(raw))
    if not issues and bundle["digest"] != attempt.bundle_digest:
        raise ValidationError("Il digest del catalogo è cambiato.")
    return raw, bundle, data, issues


def apply_bundle(import_id, *, actor):
    """Apply only a registered accepted preview and retain any rejected result."""
    require_catalog_admin(actor)
    if connection.in_atomic_block:
        raise RuntimeError("L'applicazione richiede una transazione indipendente.")
    initial = BundleImport.objects.get(pk=import_id)
    if "apply" in initial.reports:
        return initial.reports["apply"]
    if initial.state != BundleImport.State.PREVIEW:
        raise ValidationError("Serve un'anteprima accettata.")

    saved, actions, issues = [], [], []
    bundle = None
    data = initial.reports["read"]["bundle"]
    prefect, endpoint = "not_run", ""
    materializing = False
    try:
        provider = _storage_provider()
        raw, bundle, data, issues = _read_stored_bundle(initial, provider)
        if not issues:
            prefect, endpoint, issues = check_deployments(
                bundle_deployments(bundle),
                mode=initial.mode,
            )
        with transaction.atomic(durable=True):
            attempt = BundleImport.objects.select_for_update().get(pk=import_id)
            if "apply" in attempt.reports:
                return attempt.reports["apply"]
            if attempt.state != BundleImport.State.PREVIEW:
                raise ValidationError("L'anteprima non è più disponibile.")
            if not issues:
                lock_indicator_graph()
                for asset_type, code in sorted(
                    {(a["asset_type"], a["code"]) for a in bundle["assets"]}
                ):
                    _lock_asset_family(asset_type, code)
                actions, issues = _catalog_actions(bundle, lock=True)
            if not issues:
                attempt.items.all().delete()
                materializing = True
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    events = materialize_bundle(
                        bundle,
                        actions,
                        archive,
                        provider,
                        saved,
                        attempt=attempt,
                        actor=actor,
                    )
                for event in events:
                    transaction.on_commit(
                        lambda event=event: _record_asset_event_result(
                            event.asset, publish_asset_event(event)
                        ),
                        robust=True,
                    )
                for action in actions:
                    action["status"] = "applied"
                report = _report(
                    attempt,
                    [],
                    data,
                    stage="apply",
                    prefect_check=prefect,
                    actions=actions,
                )
                report["applied"] = True
                attempt.prefect_endpoint = endpoint
                attempt.prefect_checked_at = (
                    timezone.now() if attempt.mode == BundleImport.Mode.NORMAL else None
                )
                _save_report(attempt, report, BundleImport.State.APPLIED)
                return report
    except Exception as exc:  # noqa: BLE001 - rollback diagnostics must survive
        logger.exception("Profile bundle application failed for import %s", import_id)
        if saved:
            _discard_new_files(provider, saved)
        message = str(exc) if isinstance(exc, ValidationError) else "Import annullato."
        issues = [bundle_issue("apply_failed", message)]

    with transaction.atomic():
        attempt = BundleImport.objects.select_for_update().get(pk=import_id)
        if "apply" in attempt.reports:
            return attempt.reports["apply"]
        planned_again = bool(actions and bundle)
        if not actions:
            actions = [
                dict(action) for action in attempt.reports["preview"].get("actions", [])
            ]
        for action in actions:
            action["status"] = (
                "rolled_back"
                if materializing and action["action"] == "create"
                else "blocked"
            )
        if planned_again:
            attempt.items.all().delete()
        report = _report(
            attempt,
            issues,
            data,
            stage="apply",
            prefect_check=prefect,
            actions=actions,
        )
        if planned_again:
            _track_preview(attempt, bundle, report)
        else:
            attempt.items.filter(status="planned").update(status="blocked")
        attempt.prefect_endpoint = endpoint
        if prefect != "not_run" and attempt.mode == BundleImport.Mode.NORMAL:
            attempt.prefect_checked_at = timezone.now()
        _save_report(attempt, report, BundleImport.State.REJECTED)
        return report
