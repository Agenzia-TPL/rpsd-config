# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Read the pinned Tools bundle contract and verify Config storage limits."""

import io
import json
import re
import stat
import zipfile
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.exceptions import ValidationError
from rpsd_core.config_bundle import BundleReadError, Issue, check
from rpsd_core.config_bundle.report import build

from rpsd_config.exchange_agreement.models import ConfigurationAsset
from rpsd_config.exchange_agreement.services.formal_definitions import analyze_records
from rpsd_config.exchange_agreement.services.parameter_schema import (
    validate_parameter_schema,
)
from rpsd_config.exchange_agreement.services.schema_bundles import verify_schema_bundle
from rpsd_config.exchange_agreement.services.validation_registry import (
    validate_rule_definition,
)


def bundle_issue(check, message, *, section="", key="", field=""):
    """Return a diagnostic using the shared bundle report vocabulary."""
    return Issue(section, key, field, check, str(message))


def config_bundle_report(issues, data, *, stage, mode, prefect_check="not_run"):
    """Build a Config report with the same issue shape as the Tools validator."""
    report = build(issues, data, version("rpsd-config"))
    return {
        **report,
        "producer": {"name": "rpsd-config", "version": report["producer"]["version"]},
        "stage": stage,
        "mode": mode,
        "prefect_check": prefect_check,
        "applied": False,
    }


def _duplicate_free_object(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Chiave JSON ripetuta: {key}.")
        fields[key] = value
    return fields


def _invalid_constant(value):
    raise ValueError(f"Numero JSON non finito: {value}.")


def _inspect_archive(archive):
    members = archive.infolist()
    if len(members) > settings.CONFIG_ASSETS_XSD_MAX_FILES:
        raise ValueError("L'archivio contiene troppe voci.")
    if (
        sum(member.file_size for member in members)
        > settings.CONFIG_ASSETS_MAX_UPLOAD_BYTES
    ):
        raise ValueError("Le dimensioni complessive delle voci superano il limite.")
    names = set()
    for member in members:
        name = member.orig_filename
        mode = stat.S_IFMT(member.external_attr >> 16)
        if name in names or member.flag_bits & 1:
            raise ValueError("L'archivio contiene una voce duplicata o cifrata.")
        names.add(name)
        if member.is_dir() and name == "assets/" and mode in (0, stat.S_IFDIR):
            continue
        if (
            mode not in (0, stat.S_IFREG)
            or name != member.filename
            or (
                name != "bundle.json"
                and not re.fullmatch(r"assets/[A-Za-z0-9][A-Za-z0-9._-]{0,254}", name)
            )
        ):
            raise ValueError(
                "L'archivio contiene un percorso o un tipo di voce non ammesso."
            )
    if "bundle.json" not in names:
        raise ValueError("L'archivio non contiene bundle.json.")
    return names - {"bundle.json", "assets/"}


def _domain_checks(bundle, archive, asset_paths):
    issues = []
    declared = {asset["file"] for asset in bundle["assets"]}
    if declared != asset_paths:
        issues.append(
            bundle_issue(
                "asset_file",
                "I file nell'archivio devono coincidere con gli asset dichiarati.",
            )
        )
    for asset in bundle["assets"]:
        try:
            name = Path(asset["file"]).name
            ConfigurationAsset.validate_filename_for_type(asset["asset_type"], name)
            content = archive.read(asset["file"])
            if not content:
                raise ValidationError("L'asset è vuoto.")
            if asset["asset_type"] == "xsd_bundle":
                verify_schema_bundle(content, asset["bundle_manifest"])
            elif asset["asset_type"] == "json_schema":
                json.loads(content)
        except (KeyError, ValidationError, ValueError) as exc:
            issues.append(
                bundle_issue(
                    "invalid_asset",
                    exc,
                    section="assets",
                    key=f"{asset['asset_type']}/{asset['code']}@{asset['version']}",
                    field="file",
                )
            )
    for spec in bundle["dataset_specifications"]:
        try:
            validate_parameter_schema(spec["parameter_schema"])
        except ValidationError as exc:
            issues.append(
                bundle_issue(
                    "invalid_parameter_schema",
                    exc,
                    section="dataset_specifications",
                    key=spec["code"],
                    field="parameter_schema",
                )
            )
    for rule in bundle["validation_rule_versions"]:
        try:
            validate_rule_definition(
                **{
                    name: rule[name]
                    for name in (
                        "validation_type",
                        "language_version",
                        "definition",
                        "options",
                        "result_contract",
                    )
                }
            )
        except ValidationError as exc:
            issues.append(
                bundle_issue(
                    "invalid_rule_definition",
                    exc,
                    section="validation_rule_versions",
                    key=f"{rule['rule']}@{rule['version']}",
                    field="definition",
                )
            )
    symbols = {
        record["code"]: record["formula_symbol"] for record in bundle["indicators"]
    }
    try:
        analyze_records(
            [
                {
                    **version,
                    "symbol": symbols[version["indicator"]],
                    "dimensions": [
                        {**d, "code": d["dimension"]} for d in version["dimensions"]
                    ],
                }
                for version in bundle["indicator_versions"]
            ]
        )
    except (KeyError, ValidationError, ValueError) as exc:
        issues.append(
            bundle_issue("invalid_formal_definition", exc, section="indicator_versions")
        )
    return issues


def read_bundle(upload):
    """Return normalized data, original source metadata and diagnostics for one ZIP."""
    limit = settings.CONFIG_ASSETS_MAX_UPLOAD_BYTES
    data = None
    try:
        raw = upload.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("L'archivio supera il limite di caricamento.")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            asset_paths = _inspect_archive(archive)
            data = json.loads(
                archive.read("bundle.json"),
                object_pairs_hook=_duplicate_free_object,
                parse_constant=_invalid_constant,
            )
            with TemporaryDirectory(prefix="rpsd-config-bundle-") as temporary:
                source = Path(temporary) / "bundle.zip"
                source.write_bytes(raw)
                result = check(source)
            if result.issues or result.bundle is None:
                return None, data, result.issues
            normalized = result.bundle.model_dump(mode="json")
            issues = _domain_checks(normalized, archive, asset_paths)
            return (normalized if not issues else None), data, issues
    except (
        BundleReadError,
        OSError,
        RuntimeError,
        ValueError,
        zipfile.BadZipFile,
    ) as exc:
        return None, data, [bundle_issue("bundle_read", exc)]
