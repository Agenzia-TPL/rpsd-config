# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Plan and remove import-owned catalog records while keeping history."""

from django.contrib.admin.models import ADDITION, DELETION, LogEntry
from django.core.exceptions import ValidationError
from django.db import transaction

from rpsd_config.exchange_agreement.bundle_models import BundleImport, BundleImportItem
from rpsd_config.exchange_agreement.services.draft_cleanup import (
    MODELS,
    _delete_order,
    key,
)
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
    reused = list(attempt.items.filter(action="reuse").values("section", "natural_key"))
    inventory = {}
    for item in attempt.items.filter(
        action="create",
        status__in=["applied", "preserved"],
    ).select_related("content_type"):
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
        if not LogEntry.objects.filter(
            content_type=item.content_type,
            object_id=str(item.object_id),
            action_flag=ADDITION,
            change_message=f"Import bundle {attempt.pk}",
        ).exists():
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
        protected = _required_outside(pending, retiring=False)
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
    return report, candidates, inventory


@transaction.atomic
def cleanup_bundle(import_id, *, actor, apply=False):
    """Compare against the saved cleanup preview before removing catalog rows."""
    require_catalog_admin(actor)
    attempt = BundleImport.objects.select_for_update().get(pk=import_id)
    if attempt.state == BundleImport.State.CLEANED and apply:
        return attempt.reports["cleanup"]
    if attempt.state not in {BundleImport.State.APPLIED, BundleImport.State.CLEANED}:
        raise ValidationError("Serve un import applicato.")
    lock_indicator_graph()
    report, candidates, inventory = _cleanup_plan(attempt)
    stage = "cleanup"
    if apply:
        if attempt.reports.get("cleanup_preview") != report:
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
            obj.delete()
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
