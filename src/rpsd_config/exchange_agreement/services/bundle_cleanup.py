# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Plan and remove import-owned catalog records while keeping history."""

from django.contrib.admin.models import ADDITION, DELETION, LogEntry
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.db.models.deletion import ProtectedError

from rpsd_config.exchange_agreement.bundle_models import BundleImport, BundleImportItem
from rpsd_config.exchange_agreement.services.draft_cleanup import (
    MODELS,
    _delete_order,
    key,
)
from rpsd_config.exchange_agreement.services.formal_definitions import digest
from rpsd_config.exchange_agreement.services.indicator_dependencies import (
    lock_indicator_graph,
)
from rpsd_config.exchange_agreement.services.seed_cleanup import (
    _owned_parent,
    _required_outside,
)
from rpsd_config.exchange_agreement.services.seed_manifests import object_fingerprint
from rpsd_config.exchange_agreement.services.validation_catalog import (
    require_catalog_admin,
)


def _catalog_owner(obj):
    for field in ("processing_profile_version", "dataset_specification"):
        model_field = next((f for f in obj._meta.fields if f.name == field), None)
        if model_field and obj._meta.model_name in {
            "processingprofileinputflow",
            "processingprofileindicatorversion",
            "datasetspecificationasset",
        }:
            return model_field.related_model._meta.label_lower, getattr(
                obj, model_field.attname
            )
    return _owned_parent(obj)


def _cleanup_plan(attempt):
    owned = {}
    reasons = {}
    reused = list(
        attempt.items.filter(action="reuse")
        .order_by("section", "natural_key")
        .values("section", "natural_key")
    )
    inventory = {}
    for item in (
        attempt.items.filter(
            action="create",
            status__in=["applied", "preserved"],
        )
        .select_related("content_type")
        .select_for_update(of=("self",))
        .order_by("pk")
    ):
        model = item.content_type.model_class() if item.content_type else None
        label = model._meta.label_lower if model else ""
        identity = label, item.object_id
        inventory[identity] = item
        if not model or label not in {
            "exchange_agreement." + name for name in MODELS | {"configurationasset"}
        }:
            raise ValidationError(
                "Il registro contiene un tipo di oggetto non ammesso."
            )
        obj = model.objects.select_for_update().filter(pk=item.object_id).first()
        if obj is None:
            reasons[identity] = "missing"
            continue
        if (
            not LogEntry.objects.select_for_update()
            .filter(
                content_type=item.content_type,
                object_id=str(item.object_id),
                action_flag=ADDITION,
                change_message=f"Import bundle {attempt.pk}",
            )
            .exists()
        ):
            reasons[identity] = "ownership_unverified"
            continue
        owned[identity] = obj
        if obj._meta.model_name == "configurationasset":
            reasons[identity] = "asset_history"
        elif getattr(
            obj, "status", "draft"
        ) != "draft" and obj._meta.model_name not in {"indicator", "dataset"}:
            reasons[identity] = "not_draft"
        elif item.stored_fingerprint != object_fingerprint(obj):
            reasons[identity] = "modified"
        elif (
            BundleImportItem.objects.filter(
                content_type=item.content_type,
                object_id=item.object_id,
                action="reuse",
                status="applied",
                bundle_import__state=BundleImport.State.APPLIED,
            )
            .exclude(bundle_import=attempt)
            .exists()
        ):
            reasons[identity] = "reused_elsewhere"

    while True:
        pending = [obj for identity, obj in owned.items() if identity not in reasons]
        protected = _required_outside(pending, preserve_status_events=True)
        protected |= {key(obj) for obj in pending if _catalog_owner(obj) in reasons}
        if not protected:
            break
        reasons.update(dict.fromkeys(protected, "shared_reference"))
    candidates = [obj for identity, obj in owned.items() if identity not in reasons]

    def describe(item):
        return {
            "item_id": item.pk,
            "section": item.section,
            "natural_key": item.natural_key,
        }

    report = {
        "import_id": str(attempt.pk),
        "applied": False,
        "candidates": [describe(inventory[key(obj)]) for obj in candidates],
        "preserved": [
            {**describe(item), "reason": reasons[identity]}
            for identity, item in inventory.items()
            if identity in reasons
        ],
        "reused": reused,
    }
    # Candidate rows have already matched their import fingerprints under lock.
    # Bind the displayed inventory to those exact targets as well as the import.
    report["plan_digest"] = digest(
        {
            "report": report,
            "targets": [
                (key(obj), inventory[key(obj)].stored_fingerprint) for obj in candidates
            ],
        }
    )
    return report, candidates, inventory


def cleanup_bundle(import_id, *, actor, apply=False, plan_digest=None):
    """Confirm the preview presented by the caller and retain the original result."""
    require_catalog_admin(actor)
    try:
        with transaction.atomic(durable=True):
            return _cleanup(import_id, actor, apply, plan_digest)
    except ProtectedError as exc:
        raise ValidationError(
            "Un riferimento protegge il record. Ricalcolare l’anteprima."
        ) from exc
    except DatabaseError as exc:
        sqlstate = getattr(exc.__cause__, "sqlstate", None)
        if sqlstate in {"40001", "40P01", "55P03"}:
            raise ValidationError(
                "Scrittura concorrente. Riprovare la richiesta di pulizia."
            ) from exc
        if sqlstate == "23503":
            raise ValidationError(
                "Un riferimento protegge il record. Ricalcolare l’anteprima."
            ) from exc
        raise


def _cleanup(import_id, actor, apply, plan_digest):
    attempt = BundleImport.objects.select_for_update().get(pk=import_id)
    if attempt.state == BundleImport.State.CLEANED and apply:
        result = attempt.reports["cleanup"]
        confirmed_digest = result.get("plan_digest")
        if plan_digest and plan_digest == confirmed_digest:
            return result
        reason = (
            "L’impronta della richiesta manca o è diversa."
            if confirmed_digest
            else "Il report storico è privo dell’impronta di conferma."
        )
        raise ValidationError(
            f"Import già ripulito. {reason} "
            "Consultare il report storico di pulizia (stage=cleanup)."
        )
    if attempt.state not in {BundleImport.State.APPLIED, BundleImport.State.CLEANED}:
        raise ValidationError("Serve un import applicato.")
    if apply and (
        not plan_digest
        or plan_digest != attempt.reports.get("cleanup_preview", {}).get("plan_digest")
    ):
        raise ValidationError("Serve l’anteprima di pulizia corrente. Ricalcolarla.")
    lock_indicator_graph()
    report, candidates, inventory = _cleanup_plan(attempt)
    stage = "cleanup"
    if apply:
        if plan_digest != report["plan_digest"]:
            raise ValidationError(
                "L'anteprima di pulizia manca o è cambiata. Ricalcolarla."
            )
        for obj in _delete_order(candidates):
            item = inventory[key(obj)]
            LogEntry.objects.create(
                user=actor,
                content_type=item.content_type,
                object_id=str(obj.pk),
                object_repr=str(obj)[:200],
                action_flag=DELETION,
                change_message=f"Cleanup bundle {attempt.pk}",
            )
            count, _ = obj.delete()
            if count != 1:
                raise ValidationError(
                    "Cancellazioni diverse dal piano. Ricalcolare l’anteprima."
                )
        removed = [entry["item_id"] for entry in report["candidates"]]
        attempt.items.filter(pk__in=removed).update(status="removed")
        attempt.items.filter(pk__in=[p["item_id"] for p in report["preserved"]]).update(
            status="preserved"
        )
        report["applied"] = True
        attempt.state = BundleImport.State.CLEANED
    else:
        stage = "cleanup_preview"
    attempt.reports = {**attempt.reports, stage: report}
    attempt.save(update_fields=["state", "reports", "updated_at"])
    return report
