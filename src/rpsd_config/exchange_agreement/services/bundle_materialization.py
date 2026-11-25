# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Write the declared catalog roots and their compositions in dependency order."""

import mimetypes
from functools import partial
from pathlib import PurePosixPath
from uuid import uuid4

from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Model
from rpsd_core.config_bundle.issues import key_text
from rpsd_core.config_bundle.models import SECTIONS, section_records
from rpsd_core.config_bundle.ordering import COMPOSITIONS

from rpsd_config.exchange_agreement import models as domain
from rpsd_config.exchange_agreement.services.bundle_preview import (
    CATALOG,
    _differences,
    _expected_record,
)
from rpsd_config.exchange_agreement.services.configuration_assets import (
    create_asset_event,
    load_configuration_asset_content,
)
from rpsd_config.exchange_agreement.services.formal_definitions import (
    digest,
    verify_definition,
)
from rpsd_config.exchange_agreement.services.seed_manifests import object_fingerprint

# A wire field and its exact target identity. Both fields of a rule's type are
# consumed together; no foreign key is resolved by a label or a latest version.
REFERENCES = {
    "dataset_specifications": {"dataset": ("datasets", ("dataset",))},
    "validation_rule_versions": {
        "rule": ("validation_rules", ("rule",)),
        "validation_type_version": (
            "validation_types",
            ("validation_type", "language_version"),
        ),
    },
    "indicator_versions": {"indicator": ("indicators", ("indicator",))},
    "input_flows": {
        "dataset_specification": ("dataset_specifications", ("dataset_specification",))
    },
    "processing_profile": {
        "orchestration_flow_version": ("orchestration_flows", ("orchestration_flow",))
    },
}


def _store_asset(record, values, archive, provider, saved_urls, actor):
    filename = PurePosixPath(record["file"]).name
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    storage_url, metadata = provider.save(
        archive.read(record["file"]),
        filename=filename,
        content_type=content_type,
        who="rpsd-config",
        what=f"config-assets/bundle/{uuid4().hex}",
        custom_metadata={
            "asset_type": record["asset_type"],
            "what": record["code"],
            "version": record["version"],
        },
    )
    saved_urls.append(storage_url)
    return domain.ConfigurationAsset.objects.create(
        **values,
        content_type=content_type,
        storage_url=storage_url,
        storage_provider=metadata.provider,
        storage_key=metadata.object_id,
        uploaded_by=actor,
    )


def _remember(attempt, section, key, obj, source, *, created, actor):
    obj.refresh_from_db()
    content_type = ContentType.objects.get_for_model(obj)
    if created:
        LogEntry.objects.create(
            user=actor,
            content_type=content_type,
            object_id=str(obj.pk),
            object_repr=str(obj)[:200],
            action_flag=ADDITION,
            change_message=f"Import bundle {attempt.pk}",
        )
    return domain.BundleImportItem(
        bundle_import=attempt,
        section=section,
        natural_key=key,
        content_type=content_type,
        object_id=obj.pk,
        action="create" if created else "reuse",
        status="applied",
        source_fingerprint=digest(source),
        stored_fingerprint=object_fingerprint(obj),
    )


def _record_values(section, record, objects):
    values = {
        key: value
        for key, value in _expected_record(section, record).items()
        if key not in COMPOSITIONS.get(section, {})
    }
    if section == "assets":
        values["what"] = values.pop("code")
    for field, (target, keys) in REFERENCES.get(section, {}).items():
        identity = tuple(values.pop(name) for name in keys)
        values[field] = objects[target, identity]
    return values


def _materialize_links(section, record, owner, lookup, create, actor):
    def rule(record):
        return lookup("validation_rule_versions", record["rule"], record["version"])

    spec = partial(lookup, "dataset_specifications")
    dimension = partial(lookup, "dimensions")
    version = partial(lookup, "indicator_versions")
    if section == "dataset_specifications":
        for r in record["assets"]:
            create(
                domain.DatasetSpecificationAsset,
                dataset_specification=owner,
                configuration_asset=lookup(
                    "assets", r["asset_type"], r["code"], r["version"]
                ),
                role=r["role"],
                required=r["required"],
            )
        for r in record["rules"]:
            create(
                domain.DatasetVersionRule,
                dataset_specification=owner,
                rule_version=rule(r),
                failure_policy=r["failure_policy"],
                created_by=actor,
            )
    elif section == "indicator_versions":
        for r in record["dimensions"]:
            create(
                domain.IndicatorVersionDimension,
                indicator_version=owner,
                dimension=dimension(r["dimension"]),
                **{k: v for k, v in r.items() if k != "dimension"},
            )
        for code in record["inputs"]:
            create(
                domain.IndicatorVersionInput,
                indicator_version=owner,
                dataset_specification=spec(code),
            )
        for r in record["rules"]:
            binding = create(
                domain.IndicatorVersionRule,
                indicator_version=owner,
                dataset_specification=spec(r["dataset_specification"]),
                rule_version=rule(r),
                impact=r["impact"],
            )
            for code in r["affected_dimensions"]:
                create(
                    domain.IndicatorVersionRuleDimension,
                    binding=binding,
                    dimension=dimension(code),
                )
            binding.validate_complete()
        for r in record["dependencies"]:
            edge = create(
                domain.IndicatorVersionDependency,
                dependent=owner,
                prerequisite=version(r["prerequisite"]),
                origin=r["origin"],
                technical_reason=r["technical_reason"],
            )
            for code in r["required_dimensions"]:
                create(
                    domain.DependencyRequiredDimension,
                    dependency=edge,
                    dimension=dimension(code),
                )
    elif section == "processing_profile":
        for r in record["input_flows"]:
            create(
                domain.ProcessingProfileInputFlow,
                processing_profile_version=owner,
                dataset=lookup("datasets", r["dataset"]),
                input_flow_version=lookup("input_flows", r["input_flow"]),
            )
        for r in record["indicators"]:
            create(
                domain.ProcessingProfileIndicatorVersion,
                processing_profile_version=owner,
                indicator_version=version(r["indicator_version"]),
                proposed_by_default=r["proposed_by_default"],
            )


def materialize_bundle(
    bundle, actions, archive, provider, saved_urls, *, attempt, actor
):
    """Materialize a locked, accepted plan via ordinary Django model writes."""
    objects, roots, items, identifiers = {}, [], [], {}
    events = []
    records = (
        (section, record)
        for section in CATALOG
        for record in section_records(bundle, section)
    )
    for action, (record_section, record) in zip(actions, records, strict=True):
        section, key = action["section"], action["key"]
        if section != record_section or key != key_text(section, record):
            raise ValidationError("Il piano non corrisponde al bundle.")
        model, aliases = CATALOG[section]
        keys = SECTIONS[section]
        natural_key = tuple(record[name] for name in keys)
        created = action["action"] == "create"
        if created:
            values = _record_values(section, record, objects)
            if section == "assets":
                obj = _store_asset(record, values, archive, provider, saved_urls, actor)
                events.append(
                    create_asset_event(asset=obj, event_type="config_asset.created")
                )
            else:
                obj = model.objects.create(**values)
        else:
            obj = model.objects.get(
                **{aliases.get(name, name): record[name] for name in keys}
            )
            if section == "assets":
                load_configuration_asset_content(obj)
        objects[section, natural_key] = obj
        identifiers[obj] = f"{section}/{key}"
        roots.append((section, key, obj, record, created))

    def lookup(section, *values):
        return objects[section, values]

    for section, key, owner, record, created in roots:
        if created:

            def create(model, **values):
                child = model.objects.create(**values)
                source = {
                    name: identifiers[value] if isinstance(value, Model) else value
                    for name, value in values.items()
                    if name != "created_by"
                }
                relation_key = "/".join(
                    source[name]
                    for name, value in values.items()
                    if isinstance(value, Model)
                    and value != owner
                    and name != "created_by"
                )
                if "role" in values:
                    relation_key += "/" + values["role"]
                child_key = f"{key}/{child._meta.model_name}/{relation_key}"
                identifiers[child] = f"{section}/{child_key}"
                items.append(
                    _remember(
                        attempt,
                        section,
                        child_key,
                        child,
                        source,
                        created=True,
                        actor=actor,
                    )
                )
                return child

            _materialize_links(section, record, owner, lookup, create, actor)

    context = {
        lookup("indicators", r["indicator"]).formula_symbol: r["code"]
        for r in bundle["indicator_versions"]
    }
    for section, key, obj, record, created in roots:
        if section == "indicator_versions" and created and obj.definition_kind:
            obj = verify_definition(
                obj,
                actor=actor,
                provenance={
                    "bundle_digest": bundle["digest"],
                    "sources": bundle["sources"],
                },
                context_bindings=context,
            )
        _, aliases = CATALOG[section]
        fields = _differences(section, obj, _expected_record(section, record), aliases)
        if fields:
            raise ValidationError(
                f"{section}/{key}: valore salvato differente per {', '.join(fields)}."
            )
        items.append(
            _remember(attempt, section, key, obj, record, created=created, actor=actor)
        )
    # Only tracking rows use bulk_create. Catalog rows use their domain methods.
    domain.BundleImportItem.objects.bulk_create(items)
    return events
