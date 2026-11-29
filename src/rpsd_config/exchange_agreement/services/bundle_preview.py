# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Compare a validated profile bundle with the catalog using natural keys."""

from pathlib import PurePosixPath

from rpsd_core.config_bundle.issues import key_text
from rpsd_core.config_bundle.models import SECTIONS, section_records
from rpsd_core.config_bundle.ordering import sort

from rpsd_config.exchange_agreement import models
from rpsd_config.exchange_agreement.services.bundle_reader import (
    bundle_issue,
    config_bundle_report,
    read_bundle,
)
from rpsd_config.exchange_agreement.services.configuration_exports import (
    consistent_configuration_read,
)
from rpsd_config.exchange_agreement.services.validation_catalog import (
    require_catalog_admin,
)

# Wire field -> ORM field when the names or natural references differ.
CATALOG = {
    "assets": (models.ConfigurationAsset, {"code": "what"}),
    "datasets": (models.Dataset, {}),
    "dataset_specifications": (
        models.DatasetSpecification,
        {"dataset": "dataset__code"},
    ),
    "validation_types": (models.ValidationTypeVersion, {}),
    "validation_rules": (models.ValidationRule, {}),
    "validation_rule_versions": (
        models.ValidationRuleVersion,
        {
            "rule": "rule__code",
            "validation_type": "validation_type_version__validation_type",
            "language_version": "validation_type_version__language_version",
        },
    ),
    "dimensions": (models.IndicatorDimension, {}),
    "indicators": (models.Indicator, {}),
    "indicator_versions": (models.IndicatorVersion, {"indicator": "indicator__code"}),
    "orchestration_flows": (models.OrchestrationFlowVersion, {}),
    "input_flows": (
        models.InputFlowVersion,
        {"dataset_specification": "dataset_specification__code"},
    ),
    "processing_profile": (
        models.ProcessingProfileVersion,
        {"orchestration_flow": "orchestration_flow_version__code"},
    ),
}

SECONDARY_KEYS = {
    "dataset_specifications": ("dataset", "version"),
    "indicators": ("formula_symbol",),
    "indicator_versions": ("indicator", "version"),
    "input_flows": ("dataset_specification", "version"),
}


def _rule_binding(binding):
    return {
        "rule": binding.rule_version.rule.code,
        "version": binding.rule_version.version,
    }


def _specification_links(spec):
    return {
        "assets": [
            {
                "asset_type": link.configuration_asset.asset_type,
                "code": link.configuration_asset.what,
                "version": link.configuration_asset.version,
                "role": link.role,
                "required": link.required,
            }
            for link in spec.asset_links.select_related("configuration_asset")
        ],
        "rules": [
            {**_rule_binding(link), "failure_policy": link.failure_policy}
            for link in spec.rule_bindings.select_related("rule_version__rule")
        ],
    }


def _indicator_links(version):
    return {
        "dimensions": [
            {
                "dimension": link.dimension.code,
                "is_carried": link.is_carried,
                "is_monitoring": link.is_monitoring,
                "is_contractual": link.is_contractual,
                "allowed_values": link.allowed_values,
            }
            for link in version.dimension_links.select_related("dimension")
        ],
        "inputs": list(version.input_specifications.values_list("code", flat=True)),
        "rules": [
            {
                **_rule_binding(link),
                "dataset_specification": link.dataset_specification.code,
                "impact": link.impact,
                "affected_dimensions": list(
                    link.affected_dimensions.values_list("code", flat=True)
                ),
            }
            for link in version.rule_bindings.select_related(
                "rule_version__rule", "dataset_specification"
            )
        ],
        "dependencies": [
            {
                "prerequisite": link.prerequisite.code,
                "origin": link.origin,
                "technical_reason": link.technical_reason,
                "required_dimensions": list(
                    link.required_dimensions.values_list("code", flat=True)
                ),
            }
            for link in version.dependency_links.select_related("prerequisite")
        ],
    }


def _profile_links(profile):
    return {
        "indicators": [
            {
                "indicator_version": link.indicator_version.code,
                "proposed_by_default": link.proposed_by_default,
            }
            for link in profile.indicator_version_links.select_related(
                "indicator_version"
            )
        ],
        "input_flows": [
            {"dataset": link.dataset.code, "input_flow": link.input_flow_version.code}
            for link in profile.input_flow_links.select_related(
                "dataset", "input_flow_version"
            )
        ],
    }


COMPOSITIONS = {
    "dataset_specifications": _specification_links,
    "indicator_versions": _indicator_links,
    "processing_profile": _profile_links,
}


def _expected_record(section, record):
    if section != "assets":
        return record
    fields = {k: v for k, v in record.items() if k != "file"}
    return {
        **fields,
        "original_filename": PurePosixPath(record["file"]).name,
        "bundle_manifest": record["bundle_manifest"] or {},
    }


def catalog_projection(section, actual, fields):
    """Project an ORM row onto the same fields used for bundle equality."""
    aliases = CATALOG[section][1]
    projection = COMPOSITIONS[section](actual) if section in COMPOSITIONS else {}
    for field in set(fields) - projection.keys():
        value = actual
        for part in aliases.get(field, field).split("__"):
            value = getattr(value, part)
        projection[field] = value
    sort({section: projection if section == "processing_profile" else [projection]})
    return projection


def _differences(section, actual, expected):
    projection = catalog_projection(section, actual, expected)
    return sorted(field for field in expected if projection[field] != expected[field])


def _catalog_actions(bundle, *, lock=False):
    actions = []
    issues = []
    for section, (model, aliases) in CATALOG.items():
        for record in section_records(bundle, section):
            expected = _expected_record(section, record)
            key = key_text(section, record)
            identity = {
                aliases.get(name, name): expected[name] for name in SECTIONS[section]
            }
            matches = model.objects.filter(**identity)
            if lock:
                matches = matches.select_for_update(of=("self",))
            current_id = matches.values_list("pk", flat=True).first()
            secondary_fields = SECONDARY_KEYS.get(section, ())
            secondary = {
                aliases.get(name, name): expected[name] for name in secondary_fields
            }
            fields = (
                _differences(section, model.objects.get(pk=current_id), expected)
                if current_id is not None
                else []
            )
            if fields:
                issues.extend(
                    bundle_issue(
                        "identity_conflict",
                        "Stessa identità con contenuto diverso.",
                        section=section,
                        key=key,
                        field=field,
                    )
                    for field in fields
                )
            elif (
                secondary
                and model.objects.filter(**secondary).exclude(**identity).exists()
            ):
                fields = list(secondary_fields)
                issues.append(
                    bundle_issue(
                        "secondary_key_conflict",
                        "La chiave univoca appartiene a un'altra identità.",
                        section=section,
                        key=key,
                        field=", ".join(fields),
                    )
                )
            actions.append(
                {
                    "section": section,
                    "key": key,
                    "action": "conflict"
                    if fields
                    else "reuse"
                    if current_id is not None
                    else "create",
                    "status": "blocked" if fields else "planned",
                }
            )
    return actions, issues


def preview_bundle(upload, *, actor):
    """Return a read-only preview in test mode, without contacting Prefect."""
    require_catalog_admin(actor)
    bundle, data, issues = read_bundle(upload)
    if issues:
        return config_bundle_report(issues, data, stage="read", mode="test")
    with consistent_configuration_read():
        actions, issues = _catalog_actions(bundle)
    report = config_bundle_report(
        issues,
        data,
        stage="preview",
        mode="test",
        prefect_check="skipped",
    )
    if issues:
        for action in actions:
            action["status"] = "blocked"
    return {**report, "actions": actions}
