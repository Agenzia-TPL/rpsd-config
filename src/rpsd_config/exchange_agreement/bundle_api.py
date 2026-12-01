# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
from typing import Literal

from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404
from ninja import File, Form, Router, Schema
from ninja.errors import HttpError
from ninja.files import UploadedFile

from rpsd_config.exchange_agreement.bundle_models import BundleImport
from rpsd_config.exchange_agreement.services.bundle_cleanup import cleanup_bundle
from rpsd_config.exchange_agreement.services.bundle_import import (
    apply_bundle,
    register_bundle,
)
from rpsd_config.exchange_agreement.services.bundle_reporting import (
    bundle_report_response,
)
from rpsd_config.exchange_agreement.services.validation_catalog import (
    require_catalog_admin,
)

router = Router(tags=["Import profili tecnici"])


def _serialize(attempt):
    return {
        "id": attempt.pk,
        "filename": attempt.original_filename,
        "mode": attempt.mode,
        "state": attempt.state,
        "bundle_digest": attempt.bundle_digest,
        "created_at": attempt.created_at.isoformat(),
    }


def _actor(request):
    try:
        require_catalog_admin(request.user)
    except PermissionDenied as exc:
        raise HttpError(403, str(exc)) from exc
    return request.user


@router.get("/")
def list_bundle_imports(request, offset: int = 0):
    _actor(request)
    if offset < 0:
        raise HttpError(422, "Offset non valido.")
    return [_serialize(i) for i in BundleImport.objects.all()[offset : offset + 100]]


@router.post("/")
def upload_bundle(
    request,
    file: UploadedFile = File(...),
    mode: Literal["normal", "test"] = Form("normal"),
):
    attempt, report = register_bundle(
        file, actor=_actor(request), mode=mode, filename=file.name
    )
    return {**_serialize(attempt), "report": report}


@router.get("/{import_id}")
def get_bundle_import(request, import_id: int):
    _actor(request)
    attempt = get_object_or_404(BundleImport, pk=import_id)
    return {**_serialize(attempt), "reports": attempt.reports}


@router.get("/{import_id}/report")
def download_bundle_report(
    request,
    import_id: int,
    stage: str = "",
    output_format: Literal["json", "md", "html"] = "json",
):
    _actor(request)
    return bundle_report_response(
        get_object_or_404(BundleImport, pk=import_id), stage, output_format
    )


@router.post("/{import_id}/apply")
def apply_bundle_import(request, import_id: int):
    actor = _actor(request)
    get_object_or_404(BundleImport, pk=import_id)
    try:
        return apply_bundle(import_id, actor=actor)
    except ValidationError as exc:
        raise HttpError(409, " ".join(exc.messages)) from exc


@router.post("/{import_id}/cleanup/preview")
def preview_bundle_cleanup(request, import_id: int):
    return _cleanup(request, import_id, apply=False)


class CleanupConfirmation(Schema):
    """Fingerprint from the cleanup preview for this import."""

    plan_digest: str | None = None


@router.post("/{import_id}/cleanup/apply")
def apply_bundle_cleanup(
    request, import_id: int, confirmation: CleanupConfirmation | None = None
):
    return _cleanup(
        request,
        import_id,
        apply=True,
        plan_digest=confirmation.plan_digest if confirmation else None,
    )


def _cleanup(request, import_id, *, apply, plan_digest=None):
    actor = _actor(request)
    get_object_or_404(BundleImport, pk=import_id)
    try:
        return cleanup_bundle(
            import_id, actor=actor, apply=apply, plan_digest=plan_digest
        )
    except ValidationError as exc:
        raise HttpError(409, " ".join(exc.messages)) from exc
