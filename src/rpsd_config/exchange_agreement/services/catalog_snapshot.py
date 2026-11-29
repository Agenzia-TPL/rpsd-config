# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Versioned technical catalog export for offline bundle preparation."""

import json

from django.conf import settings
from django.utils import timezone
from pydantic import ValidationError
from rpsd_core.config_bundle import models as wire

from rpsd_config.exchange_agreement.services.bundle_preview import (
    CATALOG,
    catalog_projection,
)
from rpsd_config.exchange_agreement.services.configuration_exports import (
    ConfigurationExportError,
    consistent_configuration_read,
)
from rpsd_config.exchange_agreement.services.formal_definitions import digest

# Rule variants share the same projected field names. Selecting fields from the
# bundle contract also excludes storage addresses, credentials and audit fields.
RECORD_TYPES = {
    "assets": wire.Asset,
    "datasets": wire.Dataset,
    "dataset_specifications": wire.DatasetSpecification,
    "validation_types": wire.XPathType,
    "validation_rules": wire.ValidationRule,
    "validation_rule_versions": wire.XPathRuleVersion,
    "dimensions": wire.Dimension,
    "indicators": wire.Indicator,
    "indicator_versions": wire.IndicatorVersion,
    "orchestration_flows": wire.OrchestrationFlow,
    "input_flows": wire.InputFlow,
    "processing_profile": wire.ProcessingProfile,
}


def _check_schema_references(sections):
    # ORM foreign keys already cover the regular links. XSD rules carry an
    # additional natural reference inside a JSON string without a DB constraint.
    assets = set()
    for row in sections["assets"]:
        record = row["record"]
        manifest = record["bundle_manifest"]
        if manifest:
            try:
                wire.BundleManifest.model_validate(manifest)
            except ValidationError as exc:
                raise ConfigurationExportError(
                    f"Manifest non valido per {record['code']}@{record['version']}.",
                    status=409,
                ) from exc
            if manifest.get("bundle_sha256") != record["checksum_sha256"]:
                raise ConfigurationExportError(
                    f"Manifest incoerente per {record['code']}@{record['version']}.",
                    status=409,
                )
            if record["asset_type"] in {"xsd_bundle", "netex_xsd", "siri_profile"}:
                assets.add(
                    (
                        record["code"],
                        str(record["version"]),
                        record["checksum_sha256"],
                        manifest.get("entrypoint"),
                    )
                )
    for row in sections["validation_rule_versions"]:
        record = row["record"]
        if record["validation_type"] != "xsd_bundle":
            continue
        try:
            descriptor = json.loads(record["definition"])
        except ValueError:
            continue  # An unfinished draft may not yet declare an asset.
        if isinstance(descriptor, dict) and {
            "asset_code",
            "asset_version",
        }.intersection(descriptor):
            ref = tuple(
                descriptor.get(k)
                for k in ("asset_code", "asset_version", "bundle_sha256", "entrypoint")
            )
            if not all(isinstance(v, str) for v in ref) or ref not in assets:
                raise ConfigurationExportError(
                    f"Riferimento XSD errato: {record['rule']}@{record['version']}.",
                    status=409,
                )


def export_snapshot():
    instance = settings.CONFIG_CATALOG_INSTANCE_ID.strip()
    if not instance or any(char.isspace() for char in instance):
        raise ConfigurationExportError(
            "Configurare CONFIG_CATALOG_INSTANCE_ID per questa installazione.",
            status=503,
        )
    sections = {}
    with consistent_configuration_read():
        for section, (model, aliases) in CATALOG.items():
            fields = set(RECORD_TYPES[section].model_fields)
            if section == "assets":
                fields.remove("file")
                fields.add("original_filename")
            rows = []
            relations = {v.split("__")[0] for v in aliases.values() if "__" in v}
            objects = model.objects.all()
            if relations:
                objects = objects.select_related(*sorted(relations))
            for obj in objects.iterator():
                record = catalog_projection(section, obj, fields)
                rows.append(
                    {
                        "record": record,
                        "status": getattr(obj, "status", None),
                        "is_active": getattr(obj, "is_active", None),
                        "fingerprint": digest(record),
                    }
                )
            keys = wire.SECTIONS[section]
            sections[section] = sorted(
                rows, key=lambda row: tuple(row["record"][k] for k in keys)
            )
    _check_schema_references(sections)
    body = {
        "schema_version": "config-catalog-snapshot-v1",
        "instance_id": instance,
        "sections": sections,
    }
    return {**body, "revision": digest(body), "exported_at": timezone.now().isoformat()}


def snapshot_bytes():
    return (
        json.dumps(
            export_snapshot(), sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        + "\n"
    ).encode()
