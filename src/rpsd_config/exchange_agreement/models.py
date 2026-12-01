# SPDX-FileCopyrightText: 2025-2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
import re
import uuid
from datetime import date, timedelta
from pathlib import Path

# models.py (EN version)
from django.conf import settings
from django.contrib.gis.db import models as gis_models
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateRangeField, RangeOperators
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, RegexValidator
from django.db import models, transaction
from django.db.models import F, Func
from django.db.models.functions import Lower, Now  # for db_default in Django 5.x
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from rpsd_config.exchange_agreement.services.flow_catalog_registry import (
    ENGINE_PREFECT,
    validate_flow_executable_references,
)
from rpsd_config.exchange_agreement.services.indicator_registry import (
    EXECUTION_DBT,
    EXECUTION_EXTERNAL,
    EXECUTION_PREFECT,
    validate_execution_reference_fields,
    validate_technical_contract,
)
from rpsd_config.exchange_agreement.services.revision_registry import (
    validate_business_configuration,
)

# ==========================
# Common base
# ==========================


class TimeStampedModel(models.Model):
    """
    Abstract base model adding automatic timestamp fields.
    Uses Now() + db_default for better write performance on Django 5.x.
    """

    created_at = models.DateTimeField(
        auto_now_add=True, db_index=True, db_default=Now()
    )
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        abstract = True


CANONICAL_VALIDATION_WHATS = (
    "netex",
    "siri-pt",
    "siri-et",
    "siri-st",
    "siri-sm",
    "siri-vm",
    "siri-ct",
    "siri-cm",
    "siri-gm",
    "siri-fm",
    "siri-sx",
)


# ==========================
# Stakeholders
# ==========================


class Agency(TimeStampedModel):
    AGENCY_KEY_REGEX = r"^[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])$"
    agency_key_validator = RegexValidator(
        regex=AGENCY_KEY_REGEX,
        message=_(
            "Agency key must match ^[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])$ "
            "(lowercase letters, digits, hyphen)."
        ),
    )

    name = models.CharField(max_length=255, unique=True)
    agency_key = models.CharField(
        max_length=40,
        unique=True,
        db_index=True,
        validators=[agency_key_validator],
        help_text=_(
            "Stable immutable key used for IAM group paths (example: atpl-milano)."
        ),
    )
    description = models.TextField(blank=True)

    class Meta:
        verbose_name = "Agency"
        verbose_name_plural = "Agencies"
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @classmethod
    def normalize_agency_key(cls, raw_value: str) -> str:
        normalized = slugify((raw_value or "").strip(), allow_unicode=False)
        normalized = normalized.strip("-")
        if not normalized:
            normalized = "agency"
        if len(normalized) < 3:
            normalized = f"{normalized}-agency"
        if len(normalized) > 40:
            normalized = normalized[:40].rstrip("-")
        if len(normalized) < 3:
            normalized = (normalized + "000")[:3]
        return normalized

    def _build_unique_agency_key(self) -> str:
        base = self.normalize_agency_key(self.name or self.agency_key or "")
        candidate = base
        suffix = 2
        qs = type(self).objects.all()
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        while qs.filter(agency_key=candidate).exists():
            suffix_part = f"-{suffix}"
            trimmed = base[: 40 - len(suffix_part)].rstrip("-")
            if not trimmed:
                trimmed = "agency"
            candidate = f"{trimmed}{suffix_part}"
            suffix += 1
        return candidate

    def clean(self):
        super().clean()
        errors = {}
        if not self.agency_key:
            self.agency_key = self._build_unique_agency_key()
        if self.agency_key != self.agency_key.lower():
            errors["agency_key"] = _("agency_key must be lowercase.")
        if self.pk:
            current_key = (
                type(self)
                .objects.filter(pk=self.pk)
                .values_list("agency_key", flat=True)
                .first()
            )
            if current_key and current_key != self.agency_key:
                errors["agency_key"] = _("agency_key is immutable once set.")
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.agency_key:
            self.agency_key = self._build_unique_agency_key()
        self.full_clean()
        return super().save(*args, **kwargs)


class Company(TimeStampedModel):
    name = models.CharField(max_length=255, unique=True)
    description = models.TextField(blank=True)

    class Meta:
        verbose_name = "Company"
        verbose_name_plural = "Companies"
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


def _platform_initialization_file_path(*, category: str, filename: str) -> str:
    extension = Path(filename).suffix.lower()
    return f"platform/initialization/{category}/{uuid.uuid4().hex}{extension}"


def netex_profile_upload_path(instance, filename):
    return _platform_initialization_file_path(category="netex", filename=filename)


def siri_profile_upload_path(instance, filename):
    return _platform_initialization_file_path(category="siri", filename=filename)


def indicator_profile_upload_path(instance, filename):
    """Migration-only path required by historical migration 0019."""
    return _platform_initialization_file_path(category="indicators", filename=filename)


BUNDLE_IDENTITY_FIELDS = {
    "asset_type",
    "what",
    "version",
    "original_filename",
    "checksum_sha256",
    "size_bytes",
    "bundle_manifest",
    "storage_url",
    "storage_provider",
    "storage_key",
    "content_type",
}


class ConfigurationAssetQuerySet(models.QuerySet):
    """Preserve file identity while allowing activation and event updates."""

    def update(self, **kwargs):
        if BUNDLE_IDENTITY_FIELDS.intersection(kwargs):
            raise ValidationError(
                "Asset identity and content are immutable.",
                code="immutable_schema_bundle",
            )
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        if BUNDLE_IDENTITY_FIELDS.intersection(fields):
            raise ValidationError(
                "Bulk asset metadata updates are unsupported.",
                code="immutable_schema_bundle",
            )
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("Store assets through validated per-object writes.")


class ConfigurationAsset(TimeStampedModel):
    objects = ConfigurationAssetQuerySet.as_manager()

    class AssetType(models.TextChoices):
        XSD_SCHEMA = "xsd_schema", _("Schema XSD")
        XSD_BUNDLE = "xsd_bundle", _("Bundle XSD")
        JSON_SCHEMA = "json_schema", _("Schema JSON")
        DOCUMENT = "document", _("Documento")
        ARCHIVE = "archive", _("Archivio generico")
        OTHER = "other", _("Altro file tecnico")
        NETEX_XSD = "netex_xsd", _("NeTEx XSD (compatibilità)")
        SIRI_PROFILE = "siri_profile", _("SIRI profile")

    class Status(models.TextChoices):
        STORED = "stored", _("Stored")
        ACTIVE = "active", _("Active")
        ARCHIVED = "archived", _("Archived")

    ASSET_TYPE_EXTENSIONS = {
        AssetType.XSD_SCHEMA: {"xsd"},
        AssetType.XSD_BUNDLE: {"zip"},
        AssetType.JSON_SCHEMA: {"json"},
        AssetType.NETEX_XSD: {"xsd", "zip"},
        AssetType.SIRI_PROFILE: {"xsd", "xml", "zip"},
    }

    asset_type = models.CharField(
        max_length=32,
        choices=AssetType.choices,
        db_index=True,
    )
    what = models.CharField(
        max_length=64,
        db_index=True,
        validators=[RegexValidator(r"^[a-z0-9][a-z0-9_-]{0,63}$")],
    )
    label = models.CharField(max_length=128, blank=True, default="")
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.STORED,
        db_index=True,
    )
    is_active = models.BooleanField(default=False, db_index=True)
    storage_url = models.CharField(max_length=1024)
    storage_provider = models.CharField(max_length=32)
    storage_key = models.CharField(max_length=512, blank=True, default="")
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=128, blank=True, default="")
    checksum_sha256 = models.CharField(max_length=64, db_index=True)
    size_bytes = models.PositiveBigIntegerField(default=0)
    bundle_manifest = models.JSONField(default=dict, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="configuration_assets_uploaded",
    )
    uploaded_at = models.DateTimeField(default=timezone.now, db_index=True)
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="configuration_assets_activated",
    )
    activated_at = models.DateTimeField(blank=True, null=True, db_index=True)
    archived_at = models.DateTimeField(blank=True, null=True, db_index=True)
    publish_status = models.CharField(max_length=16, blank=True, default="")
    last_publish_error = models.TextField(blank=True, default="")

    class Meta:
        verbose_name = "Configuration asset"
        verbose_name_plural = "Configuration assets"
        ordering = ["asset_type", "what", "-version", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["asset_type", "what", "version"],
                name="uniq_config_asset_type_what_version",
            ),
            models.UniqueConstraint(
                fields=["asset_type", "what"],
                condition=models.Q(is_active=True),
                name="uniq_active_config_asset_type_what",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    asset_type__in=[
                        "xsd_schema",
                        "xsd_bundle",
                        "json_schema",
                        "document",
                        "archive",
                        "other",
                        "netex_xsd",
                        "siri_profile",
                    ]
                ),
                name="config_asset_supported_dataset_type",
            ),
        ]
        indexes = [
            models.Index(
                fields=["asset_type", "what", "status"],
                name="exchange_ag_asset__0b9d8a_idx",
            ),
            models.Index(
                fields=["is_active", "asset_type", "what"],
                name="exchange_ag_is_act_0a33d7_idx",
            ),
        ]

    def __str__(self) -> str:
        target = self.what or self.asset_type
        return (
            f"{target} · {self.get_asset_type_display()} · "
            f"v{self.version} ({self.status})"
        )

    @classmethod
    def normalize_what_from_filename(cls, filename: str) -> str:
        return Path(filename or "").name.rsplit(".", 1)[0].strip().lower()

    @classmethod
    def validate_asset_code(cls, code: str) -> str:
        """Validate an explicit stable code usable in API paths."""
        if not isinstance(code, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{0,63}", code
        ):
            raise ValidationError("Invalid asset code.", code="invalid_asset_code")
        return code

    @classmethod
    def validate_filename_for_type(cls, asset_type: str, filename: str) -> str:
        """Check a safe filename and type-specific extension, not its identity."""
        name = filename or ""
        if (
            not name
            or name in {".", ".."}
            or len(name) > 255
            or "/" in name
            or "\\" in name
            or any(ord(char) < 32 for char in name)
        ):
            raise ValidationError("Invalid asset filename.")
        if asset_type not in cls.AssetType.values:
            raise ValidationError("Unsupported asset type.")
        allowed = cls.ASSET_TYPE_EXTENSIONS.get(asset_type)
        if allowed is not None and Path(name).suffix.lower().lstrip(".") not in allowed:
            raise ValidationError("Asset filename extension is not supported.")
        return name

    def clean(self):
        super().clean()
        errors = {}
        try:
            self.validate_filename_for_type(self.asset_type, self.original_filename)
        except ValidationError as exc:
            errors["original_filename"] = exc.messages
        try:
            self.validate_asset_code(self.what)
        except ValidationError as exc:
            errors["what"] = exc.messages
        if self.version < 1:
            errors["version"] = "Asset version must be positive."
        if self.asset_type == self.AssetType.XSD_BUNDLE and not self.bundle_manifest:
            errors["bundle_manifest"] = "An XSD bundle requires a manifest."
        if self.bundle_manifest and self.asset_type not in {
            self.AssetType.XSD_BUNDLE,
            self.AssetType.NETEX_XSD,
            self.AssetType.SIRI_PROFILE,
        }:
            errors["bundle_manifest"] = (
                "This asset type cannot contain an XSD manifest."
            )

        if self.bundle_manifest:
            from rpsd_config.exchange_agreement.services.schema_bundles import (
                validate_bundle_manifest,
            )

            try:
                validate_bundle_manifest(self.bundle_manifest)
                if self.bundle_manifest["bundle_sha256"] != self.checksum_sha256:
                    raise ValidationError("Bundle digest differs from asset checksum.")
            except ValidationError as exc:
                errors["bundle_manifest"] = exc.messages
        if self.pk:
            original = type(self).objects.get(pk=self.pk)
            if any(
                getattr(self, field) != getattr(original, field)
                for field in BUNDLE_IDENTITY_FIELDS
            ):
                errors["what"] = _("Asset identity and content are immutable.")

        if self.is_active:
            self.status = self.Status.ACTIVE
            if self.activated_at is None:
                self.activated_at = timezone.now()
        elif self.status == self.Status.ACTIVE:
            self.is_active = True
            if self.activated_at is None:
                self.activated_at = timezone.now()
        if self.status == self.Status.ARCHIVED and self.archived_at is None:
            self.archived_at = timezone.now()

        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.pk:
            type(self).objects.select_for_update().get(pk=self.pk)
        self.full_clean()
        return super().save(*args, **kwargs)


class ConfigurationAssetEvent(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        PUBLISHED = "published", _("Published")
        FAILED = "failed", _("Failed")

    asset = models.ForeignKey(
        ConfigurationAsset,
        on_delete=models.CASCADE,
        related_name="events",
    )
    event_type = models.CharField(max_length=64, db_index=True)
    routing_key = models.CharField(max_length=128, db_index=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    published_at = models.DateTimeField(blank=True, null=True, db_index=True)

    class Meta:
        verbose_name = "Configuration asset event"
        verbose_name_plural = "Configuration asset events"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["status", "event_type"],
                name="exchange_ag_status_b0c3a4_idx",
            ),
            models.Index(
                fields=["asset", "status"],
                name="exchange_ag_asset_i_b487ba_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.event_type} asset={self.asset_id} ({self.status})"


# -----------------------------------------------
# Consider adding a model here that defines access keys and specific URLs to
# allow third-party systems to upload datasets into the system.
# -----------------------------------------------


class Authority(TimeStampedModel):
    class AuthorityType(models.TextChoices):
        REGION = "region", _("Region")
        MUNICIPALITY = "municipality", _("Municipality")
        OTHER = "other", _("Other")

    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    geographic_extent = gis_models.MultiPolygonField(
        null=True, blank=True, srid=4326, help_text="Geographic extent in WGS84"
    )
    authority_type = models.CharField(max_length=20, choices=AuthorityType.choices)

    class Meta:
        verbose_name = "Authority"
        verbose_name_plural = "Authorities"
        constraints = [
            models.UniqueConstraint(
                fields=["name", "authority_type"], name="uniq_authority_name_type"
            ),
        ]
        ordering = ["name"]

    def __str__(self) -> str:
        # Avoid get_*_display for better type checking
        try:
            label = self.AuthorityType(self.authority_type).label
        except ValueError:
            label = self.authority_type or ""
        return f"{self.name} ({label})"


class AuthorityMembership(TimeStampedModel):
    """Human user allowed to consult contracts assigned to an authority."""

    authority = models.ForeignKey(
        Authority,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="authority_memberships",
    )
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="authority_memberships_created",
    )

    class Meta:
        verbose_name = "Authority membership"
        verbose_name_plural = "Authority memberships"
        ordering = ["authority__name", "user__username"]
        constraints = [
            models.UniqueConstraint(
                fields=["authority", "user"],
                name="unique_authority_membership_user",
            )
        ]

    def __str__(self) -> str:
        return f"{self.authority.name} - {self.user}"


# ====================================================================================
# Consider whether to add a model to store per-company API keys.
# ====================================================================================


# ==========================
# Service net: Lots
# ==========================


class Lot(TimeStampedModel):
    LOT_CODE_REGEX = r"^[A-Z0-9](?:[A-Z0-9-]{0,62}[A-Z0-9])?$"
    lot_code_validator = RegexValidator(
        regex=LOT_CODE_REGEX,
        message=_(
            "Lot code must contain only uppercase letters, digits and hyphens, "
            "and cannot start or end with a hyphen."
        ),
    )

    id = models.BigAutoField(primary_key=True)
    short_description = models.CharField(
        max_length=64,
        db_index=True,
        validators=[lot_code_validator],
        help_text=_("Stable lot code used in business identifiers."),
    )
    agency = models.ForeignKey(
        Agency,
        on_delete=models.PROTECT,
        related_name="lots",
        blank=True,
        null=True,
        help_text=_("Agency that owns this service lot."),
    )
    description = models.CharField(max_length=255)
    # Consider adding the lot polygon geometry in a future iteration.

    class Meta:
        verbose_name = "Lot"
        verbose_name_plural = "Lots"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                Lower("short_description"),
                "agency",
                name="unique_lot_short_description_per_agency_ci",
            )
        ]

    def __str__(self) -> str:
        return f"Lot {self.short_description} - {self.description}"

    @classmethod
    def normalize_short_description(cls, raw_value: str) -> str:
        normalized = slugify((raw_value or "").strip(), allow_unicode=False).upper()
        return normalized[:64].strip("-")

    def clean(self):
        super().clean()
        self.short_description = self.normalize_short_description(
            self.short_description
        )
        if not self.short_description:
            raise ValidationError({"short_description": _("Lot code is required.")})

    def save(self, *args, **kwargs):
        self.short_description = self.normalize_short_description(
            self.short_description
        )
        super().save(*args, **kwargs)


# ==========================
# Dataset & Structures
# ==========================


def structure_validation_path(instance, filename):
    """
    Legacy helper kept for migration compatibility with old FileField storage.
    """
    return f"catalog/structures/{instance.id}/validation/{filename}"


class Dataset(TimeStampedModel):
    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        DEPRECATED = "deprecated", _("Deprecated")

    CODE_REGEX = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
    code_validator = RegexValidator(
        regex=CODE_REGEX,
        message=_(
            "Dataset code must contain lowercase letters, digits and hyphens "
            "(examples: netex, siri-vm)."
        ),
    )

    code = models.SlugField(
        unique=True,
        validators=[code_validator],
        help_text="Canonical TransportMessage.what value, e.g. netex or siri-vm.",
    )
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )

    class Meta:
        verbose_name = "Dataset"
        verbose_name_plural = "Datasets"
        ordering = ["code"]

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"

    def clean(self):
        super().clean()
        self.code = (self.code or "").strip().lower()

    @transaction.atomic
    def save(self, *args, **kwargs):
        if (
            not self._state.adding
            and not type(self).objects.select_for_update().filter(pk=self.pk).exists()
        ):
            raise ValidationError(
                "Il dataset da modificare è stato eliminato.",
                code="catalog_record_removed",
            )
        self.full_clean()
        return super().save(*args, **kwargs)


class CatalogVersionQuerySet(models.QuerySet):
    """Require validated saves and audited lifecycle services for technical versions."""

    def update(self, **kwargs):
        raise ValidationError("Use validated saves or the audited lifecycle service.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Bulk catalog updates bypass lifecycle validation.")

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("Create catalog versions through validated saves.")

    @transaction.atomic
    def delete(self):
        if self.select_for_update().exclude(status="draft").exists():
            raise ValidationError("Only draft versions can be deleted.")
        return super().delete()


class DatasetSpecification(TimeStampedModel):
    """Versioned technical specification of a logical dataset."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        PUBLISHED = "published", _("Published")
        DEPRECATED = "deprecated", _("Deprecated")
        WITHDRAWN = "withdrawn", _("Withdrawn")

    class Format(models.TextChoices):
        XML = "xml", "XML"
        CSV = "csv", "CSV"
        XLSX = "xlsx", "Excel (XLSX)"
        TXT = "txt", "Text (TXT)"

    format = models.CharField(
        max_length=8, choices=Format.choices, verbose_name="Formato del dataset"
    )
    dataset = models.ForeignKey(
        Dataset,
        on_delete=models.PROTECT,
        related_name="specifications",
    )
    code = models.CharField(max_length=96, unique=True)
    version = models.CharField(max_length=32)
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    metadata = models.JSONField(default=dict, blank=True)
    parameter_schema = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Parametri configurabili per questo input nella revisione contrattuale."
        ),
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="dataset_specifications_published",
    )
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    assets = models.ManyToManyField(
        ConfigurationAsset,
        through="DatasetSpecificationAsset",
        related_name="dataset_specifications",
        blank=True,
    )

    objects = CatalogVersionQuerySet.as_manager()

    class Meta:
        verbose_name = "Dataset specification"
        verbose_name_plural = "Dataset specifications"
        ordering = ["dataset__code", "version", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "version"],
                name="uniq_dataset_specification_version",
            )
        ]
        indexes = [
            models.Index(
                fields=["dataset", "status"],
                name="ix_dataset_spec_dataset_status",
            )
        ]

    def __str__(self) -> str:
        return f"{self.code} ({self.status})"

    def clean(self):
        super().clean()
        self.code = (self.code or "").strip()
        self.version = (self.version or "").strip()
        errors = {}
        if not self.code:
            errors["code"] = _("Specification code is required.")
        if not self.version:
            errors["version"] = _("Specification version is required.")
        if not isinstance(self.metadata, dict):
            errors["metadata"] = _("Metadata must be a JSON object.")

        if isinstance(self.metadata, dict) and "format" in self.metadata:
            errors["metadata"] = _("Use the dedicated dataset format field.")

        from rpsd_config.exchange_agreement.services.parameter_schema import (
            validate_parameter_schema,
        )

        try:
            validate_parameter_schema(self.parameter_schema)
        except ValidationError as exc:
            errors["parameter_schema"] = exc.messages

        if self._state.adding and (
            self.status != self.Status.DRAFT
            or self.published_at is not None
            or self.published_by_id is not None
        ):
            errors["status"] = _("New catalog versions must start as draft.")
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).first()
            if original is not None:
                if (
                    self.published_at != original.published_at
                    or self.published_by_id != original.published_by_id
                ):
                    errors["published_at"] = _("Use the audited lifecycle service.")
                if self.status != original.status:
                    errors["status"] = _(
                        "Use the dataset specification lifecycle service to "
                        "change status."
                    )
                if original.status != self.Status.DRAFT:
                    semantic_fields = (
                        "dataset_id",
                        "code",
                        "version",
                        "description",
                        "metadata",
                        "format",
                        "parameter_schema",
                    )
                    changed = [
                        field
                        for field in semantic_fields
                        if getattr(self, field) != getattr(original, field)
                    ]
                    if changed:
                        errors["__all__"] = _(
                            "Published, deprecated or withdrawn specifications are "
                            "immutable; create a new version instead."
                        )
        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.pk:
            type(self).objects.select_for_update().get(pk=self.pk)
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.status != self.Status.DRAFT:
            raise ValidationError(
                _("Only draft dataset specifications can be deleted.")
            )
        return super().delete(*args, **kwargs)


class DatasetSpecificationAssetQuerySet(models.QuerySet):
    """Require validated per-object writes under the specification lock."""

    def update(self, **kwargs):
        raise ValidationError("Use per-object asset association writes.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Use per-object asset association writes.")

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("Use per-object asset association writes.")


class DatasetSpecificationAsset(models.Model):
    objects = DatasetSpecificationAssetQuerySet.as_manager()

    class Role(models.TextChoices):
        VALIDATION_SCHEMA = "validation_schema", _("Validation schema")
        CONSTRAINT = "constraint", _("Constraint")
        DOCUMENTATION = "documentation", _("Documentation")
        EXAMPLE = "example", _("Example")
        OTHER = "other", _("Other")

    dataset_specification = models.ForeignKey(
        DatasetSpecification,
        on_delete=models.CASCADE,
        related_name="asset_links",
    )
    configuration_asset = models.ForeignKey(
        ConfigurationAsset,
        on_delete=models.PROTECT,
        related_name="dataset_specification_links",
    )
    role = models.CharField(max_length=32, choices=Role.choices)
    required = models.BooleanField(default=True)

    class Meta:
        verbose_name = "Dataset specification asset"
        verbose_name_plural = "Dataset specification assets"
        ordering = ["role", "configuration_asset_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["dataset_specification", "configuration_asset", "role"],
                name="uniq_dataset_spec_asset_role",
            )
        ]

    def __str__(self) -> str:
        return f"{self.dataset_specification.code}:{self.role}"

    def clean(self):
        super().clean()
        specification = self.dataset_specification
        current_status = specification.status
        if specification.pk:
            current_status = DatasetSpecification.objects.values_list(
                "status", flat=True
            ).get(pk=specification.pk)
        if current_status != DatasetSpecification.Status.DRAFT:
            raise ValidationError(
                _("Assets can be changed only while the specification is draft.")
            )
        if self.pk:
            original_id = (
                type(self)
                .objects.values_list("dataset_specification_id", flat=True)
                .get(pk=self.pk)
            )
            if original_id != self.dataset_specification_id:
                raise ValidationError(
                    "An asset association cannot move to another specification."
                )

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.dataset_specification_id:
            DatasetSpecification.objects.select_for_update().get(
                pk=self.dataset_specification_id
            )
        self.full_clean()
        return super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)


@receiver(pre_delete, sender=DatasetSpecificationAsset)
def protect_dataset_asset_association(sender, instance, **kwargs):
    """Protect frozen composition during queryset and cascading deletes."""
    specification = DatasetSpecification.objects.select_for_update().get(
        pk=instance.dataset_specification_id
    )
    if specification.status != DatasetSpecification.Status.DRAFT:
        raise ValidationError(
            "Assets can be changed only while the specification is draft."
        )


class DatasetSpecificationStatusEvent(models.Model):
    dataset_specification = models.ForeignKey(
        DatasetSpecification,
        on_delete=models.PROTECT,
        related_name="status_events",
    )
    from_status = models.CharField(max_length=16, blank=True)
    to_status = models.CharField(
        max_length=16,
        choices=DatasetSpecification.Status.choices,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="dataset_specification_status_changes",
    )
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Dataset specification status event"
        verbose_name_plural = "Dataset specification status events"
        ordering = ["changed_at", "id"]

    def __str__(self) -> str:
        return (
            f"{self.dataset_specification.code}:"
            f"{self.from_status or '-'}->{self.to_status}"
        )


class IndicatorIdentityQuerySet(models.QuerySet):
    """Keep formula symbols behind the locked identity validation boundary."""

    def update(self, **kwargs):
        if {"formula_symbol", "code"} & kwargs.keys():
            raise ValidationError("Change formula symbols through validated saves.")
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        if {"formula_symbol", "code"} & set(fields):
            raise ValidationError("Change formula symbols through validated saves.")
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("Create indicator identities through validated saves.")


class Indicator(TimeStampedModel):
    """Stable business identity of a monitored indicator."""

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        DEPRECATED = "deprecated", _("Deprecated")

    CODE_REGEX = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
    code = models.SlugField(
        max_length=96,
        unique=True,
        validators=[
            RegexValidator(
                regex=CODE_REGEX,
                message=_(
                    "Indicator code must contain lowercase letters, digits and hyphens."
                ),
            )
        ],
    )
    name = models.CharField(max_length=128)
    description = models.TextField()
    formula_symbol = models.CharField(
        max_length=96,
        unique=True,
        null=True,
        blank=True,
        validators=[RegexValidator(r"^[A-Z][A-Z0-9_]*$")],
        verbose_name="Simbolo matematico",
        help_text=(
            "Identità nelle formule, es. CORSE_PDE; distinta dal codice "
            "corse-pde. Stabile dopo la pubblicazione."
        ),
    )
    objects = IndicatorIdentityQuerySet.as_manager()
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )

    class Meta:
        verbose_name = "Indicator"
        verbose_name_plural = "Indicators"
        ordering = ["code"]

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"

    def clean(self):
        super().clean()
        self.formula_symbol = (self.formula_symbol or "").strip() or None
        self.code = (self.code or "").strip()
        self.name = (self.name or "").strip()
        self.description = (self.description or "").strip()
        errors = {}
        if not self.name:
            errors["name"] = _("Indicator name is required.")
        if not self.description:
            errors["description"] = _("Indicator description is required.")
        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args, **kwargs):
        from rpsd_config.exchange_agreement.services.indicator_dependencies import (
            lock_indicator_graph,
        )

        lock_indicator_graph()
        self.formula_symbol = (self.formula_symbol or "").strip() or None
        if self.pk:
            old = type(self).objects.select_for_update().get(pk=self.pk)
            published = old.versions.exclude(status="draft")
            frozen_symbol = published.exclude(definition_kind="").exists()
            if (old.formula_symbol != self.formula_symbol and frozen_symbol) or (
                old.code != self.code and published.exists()
            ):
                raise ValidationError(
                    {
                        "formula_symbol": (
                            "Il simbolo di un indicatore pubblicato è immutabile."
                        )
                    }
                )
        self.full_clean()
        return super().save(*args, **kwargs)


class IndicatorVersionQuerySet(models.QuerySet):
    """Prevent bulk writes from bypassing validation and lifecycle locks."""

    def update(self, **kwargs):
        raise ValidationError(
            "Use the indicator lifecycle service.", code="immutable_version"
        )

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Bulk indicator updates are not supported.")

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("Create indicator versions through validated saves.")

    @transaction.atomic
    def delete(self):
        if any(version.status != "draft" for version in self.select_for_update()):
            raise ValidationError(
                "Only draft indicators can be deleted.", code="immutable_version"
            )
        return super().delete()


class IndicatorVersion(TimeStampedModel):
    """Immutable published technical definition of an indicator."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        PUBLISHED = "published", _("Published")
        DEPRECATED = "deprecated", _("Deprecated")
        WITHDRAWN = "withdrawn", _("Withdrawn")

    class ExecutionEngine(models.TextChoices):
        NONE = "", _("No execution reference")
        PREFECT = EXECUTION_PREFECT, _("Prefect")
        DBT = EXECUTION_DBT, _("dbt")
        EXTERNAL = EXECUTION_EXTERNAL, _("External")

    class DefinitionKind(models.TextChoices):
        BASE = "base", "Base"
        PROJECTION = "projection", "Proiezione"
        COMPOSITE = "composite", "Composto"

    input_specifications = models.ManyToManyField(
        "DatasetSpecification",
        through="IndicatorVersionInput",
        through_fields=("indicator_version", "dataset_specification"),
        related_name="requiring_indicator_versions",
        blank=True,
    )
    prerequisites = models.ManyToManyField(
        "self",
        through="IndicatorVersionDependency",
        through_fields=("dependent", "prerequisite"),
        symmetrical=False,
        related_name="dependent_versions",
        blank=True,
    )
    dimensions = models.ManyToManyField(
        "IndicatorDimension",
        through="IndicatorVersionDimension",
        related_name="declaring_indicator_versions",
        blank=True,
    )

    indicator = models.ForeignKey(
        Indicator,
        on_delete=models.PROTECT,
        related_name="versions",
    )
    code = models.CharField(max_length=96, unique=True)
    version = models.CharField(max_length=32)
    description = models.TextField()
    formula_description = models.TextField()
    definition_kind = models.CharField(
        max_length=16,
        choices=DefinitionKind.choices,
        blank=True,
        default="",
        verbose_name="Tipo di definizione",
        help_text=(
            "Base, proiezione o composto; vuoto solo per definizioni non formalizzate."
        ),
    )
    formula_definition = models.TextField(
        blank=True,
        default="",
        verbose_name="Formula formalizzata",
        help_text=(
            "Linguaggio controllato: verificato sui metadati, mai eseguito "
            "sui dataset da Django."
        ),
    )
    formula_language_version = models.CharField(
        max_length=64,
        blank=True,
        default="",
        verbose_name="Versione del linguaggio",
        help_text=(
            "Usare rpsd-formula-v1 per il linguaggio delle formule; non "
            "è la versione dell'indicatore."
        ),
    )
    formula_value_kind = models.CharField(
        max_length=16,
        blank=True,
        default="",
        editable=False,
        choices=[("set", "Insieme"), ("number", "Numero")],
        verbose_name="Tipo matematico verificato",
    )
    consistency_checks = models.TextField(
        blank=True,
        default="",
        verbose_name="Controlli formali di coerenza",
        help_text="Una uguaglianza per riga; non aggiungono dipendenze di esecuzione.",
    )
    consistency_notes = models.TextField(
        blank=True,
        default="",
        verbose_name="Note di coerenza",
        help_text="Descrizione informativa, non analizzata automaticamente.",
    )
    annual_aggregation_description = models.TextField(
        blank=True,
        default="",
        verbose_name="Aggregazione annuale",
        help_text=(
            "Definizione matematica descrittiva; non frequenza di scheduling "
            "o soglia contrattuale."
        ),
    )
    formal_verification = models.JSONField(
        default=dict,
        blank=True,
        editable=False,
        verbose_name="Evidenza di verifica statica",
    )
    input_schema = models.JSONField(default=dict, blank=True)
    output_schema = models.JSONField(default=dict, blank=True)
    parameter_schema = models.JSONField(default=dict, blank=True)
    objects = IndicatorVersionQuerySet.as_manager()
    execution_engine = models.CharField(
        max_length=16,
        choices=ExecutionEngine.choices,
        blank=True,
        default=ExecutionEngine.NONE,
    )
    execution_reference = models.CharField(max_length=255, blank=True)
    artifact_identifier = models.CharField(max_length=512, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="indicator_versions_published",
    )
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        verbose_name = "Indicator version"
        verbose_name_plural = "Indicator versions"
        ordering = ["indicator__code", "version", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["indicator", "version"],
                name="uniq_indicator_version",
            )
        ]
        indexes = [
            models.Index(
                fields=["indicator", "status"],
                name="ix_indicator_version_status",
            )
        ]

    def __str__(self) -> str:
        return f"{self.code} ({self.status})"

    @property
    def input_contract(self):
        """Temporary compatibility alias for older Python callers."""
        return self.input_schema

    @input_contract.setter
    def input_contract(self, value):
        self.input_schema = value

    @property
    def output_contract(self):
        """Temporary compatibility alias for older Python callers."""
        return self.output_schema

    @output_contract.setter
    def output_contract(self, value):
        self.output_schema = value

    def clean(self):
        super().clean()
        self.code = (self.code or "").strip()
        self.version = (self.version or "").strip()
        self.description = (self.description or "").strip()
        self.formula_description = (self.formula_description or "").strip()
        errors = {}
        from rpsd_config.exchange_agreement.services.formal_definitions import (
            validate_formal_fields,
        )

        try:
            validate_formal_fields(self)
        except ValidationError as exc:
            errors.update(
                exc.message_dict
                if hasattr(exc, "message_dict")
                else {"formula_definition": exc.messages}
            )
        if not self.code:
            errors["code"] = _("Indicator version code is required.")
        if not self.version:
            errors["version"] = _("Indicator version is required.")
        if not self.description:
            errors["description"] = _("Indicator version description is required.")
        if not self.formula_description:
            errors["formula_description"] = _("Formula description is required.")
        from rpsd_config.exchange_agreement.services.parameter_schema import (
            validate_parameter_schema,
        )

        try:
            validate_parameter_schema(self.parameter_schema)
        except ValidationError as exc:
            errors["parameter_schema"] = exc.messages
        for field_name in ("input_schema", "output_schema"):
            try:
                setattr(
                    self,
                    field_name,
                    validate_technical_contract(
                        getattr(self, field_name),
                        field_name=field_name,
                    ),
                )
            except ValidationError as exc:
                errors[field_name] = exc.messages
        try:
            (
                self.execution_reference,
                self.artifact_identifier,
            ) = validate_execution_reference_fields(
                engine=self.execution_engine,
                execution_reference=self.execution_reference,
                artifact_identifier=self.artifact_identifier,
                require_complete=self.status == self.Status.PUBLISHED,
            )
        except ValidationError as exc:
            if hasattr(exc, "message_dict"):
                errors.update(exc.message_dict)
            else:
                errors["execution_engine"] = exc.messages

        if not self.pk and (
            self.status != self.Status.DRAFT
            or self.published_at is not None
            or self.published_by_id is not None
        ):
            errors["status"] = _(
                "New indicator versions must start as draft and use the "
                "lifecycle service."
            )
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).first()
            if original is not None:
                if (
                    self.status != original.status
                    or self.published_at != original.published_at
                    or self.published_by_id != original.published_by_id
                ):
                    errors["status"] = _(
                        "Use the indicator version lifecycle service to change status."
                    )
                if original.status != self.Status.DRAFT:
                    semantic_fields = (
                        "indicator_id",
                        "code",
                        "version",
                        "description",
                        "formula_description",
                        "definition_kind",
                        "formula_definition",
                        "formula_language_version",
                        "formula_value_kind",
                        "consistency_checks",
                        "consistency_notes",
                        "annual_aggregation_description",
                        "formal_verification",
                        "input_schema",
                        "output_schema",
                        "parameter_schema",
                        "execution_engine",
                        "execution_reference",
                        "artifact_identifier",
                    )
                    if any(
                        getattr(self, field) != getattr(original, field)
                        for field in semantic_fields
                    ):
                        errors["__all__"] = _(
                            "Published, deprecated or withdrawn indicator versions "
                            "are immutable."
                        )
        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args, **kwargs):
        from rpsd_config.exchange_agreement.services.indicator_dependencies import (
            lock_indicator_graph,
        )

        lock_indicator_graph()
        if self.pk:
            type(self).objects.select_for_update().get(pk=self.pk)
        self.full_clean()
        return super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args, **kwargs):
        current_status = self.status
        if self.pk:
            current_status = (
                type(self)
                .objects.select_for_update()
                .values_list("status", flat=True)
                .get(pk=self.pk)
            )
        if current_status != self.Status.DRAFT:
            raise ValidationError(_("Only draft indicator versions can be deleted."))
        return super().delete(*args, **kwargs)


class IndicatorVersionStatusEvent(models.Model):
    indicator_version = models.ForeignKey(
        IndicatorVersion,
        on_delete=models.PROTECT,
        related_name="status_events",
    )
    from_status = models.CharField(max_length=16, blank=True)
    to_status = models.CharField(
        max_length=16,
        choices=IndicatorVersion.Status.choices,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="indicator_version_status_changes",
    )
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Indicator version status event"
        verbose_name_plural = "Indicator version status events"
        ordering = ["changed_at", "id"]

    def __str__(self) -> str:
        return f"{self.indicator_version}:{self.from_status or '-'}->{self.to_status}"


class FlowCatalogVersionBase(TimeStampedModel):
    """Shared catalog metadata; executable workflow details remain in Prefect."""

    class Engine(models.TextChoices):
        PREFECT = ENGINE_PREFECT, _("Prefect")

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        PUBLISHED = "published", _("Published")
        DEPRECATED = "deprecated", _("Deprecated")
        WITHDRAWN = "withdrawn", _("Withdrawn")

    code = models.CharField(max_length=96, unique=True)
    version = models.CharField(max_length=32)
    name = models.CharField(max_length=128)
    description = models.TextField()
    engine = models.CharField(
        max_length=16,
        choices=Engine.choices,
        default=Engine.PREFECT,
    )
    deployment_name = models.CharField(max_length=255, blank=True)
    artifact_identifier = models.CharField(max_length=512, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_versions_published",
    )
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return f"{self.code} ({self.status})"

    def semantic_field_names(self) -> tuple[str, ...]:
        return (
            "code",
            "version",
            "name",
            "description",
            "engine",
            "deployment_name",
            "artifact_identifier",
        )

    def clean(self):
        super().clean()
        self.code = (self.code or "").strip()
        self.version = (self.version or "").strip()
        self.name = (self.name or "").strip()
        self.description = (self.description or "").strip()
        errors = {}
        for field_name, message in (
            ("code", _("Flow catalog code is required.")),
            ("version", _("Flow catalog version is required.")),
            ("name", _("Flow name is required.")),
            ("description", _("Flow description is required.")),
        ):
            if not getattr(self, field_name):
                errors[field_name] = message
        try:
            (
                self.deployment_name,
                self.artifact_identifier,
            ) = validate_flow_executable_references(
                engine=self.engine,
                deployment_name=self.deployment_name,
                artifact_identifier=self.artifact_identifier,
                require_complete=self.status == self.Status.PUBLISHED,
            )
        except ValidationError as exc:
            errors["deployment_name"] = exc.messages

        if not self.pk and self.status != self.Status.DRAFT:
            errors["status"] = _(
                "New flow versions must start as draft and use the lifecycle service."
            )
        if self._state.adding and (
            self.status != self.Status.DRAFT
            or self.published_at is not None
            or self.published_by_id is not None
        ):
            errors["status"] = _("New catalog versions must start as draft.")
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).first()
            if original is not None:
                if (
                    self.published_at != original.published_at
                    or self.published_by_id != original.published_by_id
                ):
                    errors["published_at"] = _("Use the audited lifecycle service.")
                if self.status != original.status:
                    errors["status"] = _(
                        "Use the flow catalog lifecycle service to change status."
                    )
                if original.status != self.Status.DRAFT and any(
                    getattr(self, field) != getattr(original, field)
                    for field in self.semantic_field_names()
                ):
                    errors["__all__"] = _(
                        "Published, deprecated or withdrawn flow versions are "
                        "immutable."
                    )
        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.pk:
            type(self).objects.select_for_update().get(pk=self.pk)
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        current_status = self.status
        if self.pk:
            current_status = (
                type(self).objects.values_list("status", flat=True).get(pk=self.pk)
            )
        if current_status != self.Status.DRAFT:
            raise ValidationError(_("Only draft flow versions can be deleted."))
        return super().delete(*args, **kwargs)


class InputFlowVersion(FlowCatalogVersionBase):
    dataset_specification = models.ForeignKey(
        DatasetSpecification,
        on_delete=models.PROTECT,
        related_name="input_flow_versions",
    )

    objects = CatalogVersionQuerySet.as_manager()

    class Meta:
        verbose_name = "Input flow version"
        verbose_name_plural = "Input flow versions"
        ordering = ["dataset_specification__code", "version", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["dataset_specification", "version"],
                name="uniq_input_flow_specification_version",
            )
        ]
        indexes = [
            models.Index(
                fields=["dataset_specification", "status"],
                name="ix_input_flow_spec_status",
            )
        ]

    def semantic_field_names(self) -> tuple[str, ...]:
        return super().semantic_field_names() + ("dataset_specification_id",)


class OrchestrationFlowVersion(FlowCatalogVersionBase):
    objects = CatalogVersionQuerySet.as_manager()

    class Meta:
        verbose_name = "Orchestration flow version"
        verbose_name_plural = "Orchestration flow versions"
        ordering = ["version", "code"]


class InputFlowVersionStatusEvent(models.Model):
    input_flow_version = models.ForeignKey(
        InputFlowVersion,
        on_delete=models.PROTECT,
        related_name="status_events",
    )
    from_status = models.CharField(max_length=16, blank=True)
    to_status = models.CharField(max_length=16, choices=InputFlowVersion.Status.choices)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="input_flow_version_status_changes",
    )
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Input flow version status event"
        verbose_name_plural = "Input flow version status events"
        ordering = ["changed_at", "id"]

    def __str__(self) -> str:
        return f"{self.input_flow_version}:{self.from_status or '-'}->{self.to_status}"


class OrchestrationFlowVersionStatusEvent(models.Model):
    orchestration_flow_version = models.ForeignKey(
        OrchestrationFlowVersion,
        on_delete=models.PROTECT,
        related_name="status_events",
    )
    from_status = models.CharField(max_length=16, blank=True)
    to_status = models.CharField(
        max_length=16,
        choices=OrchestrationFlowVersion.Status.choices,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orchestration_flow_version_status_changes",
    )
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Orchestration flow version status event"
        verbose_name_plural = "Orchestration flow version status events"
        ordering = ["changed_at", "id"]

    def __str__(self) -> str:
        return (
            f"{self.orchestration_flow_version}:"
            f"{self.from_status or '-'}->{self.to_status}"
        )


class ProcessingProfileVersion(TimeStampedModel):
    """Immutable, platform-approved composition of processing capabilities."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        PUBLISHED = "published", _("Published")
        DEPRECATED = "deprecated", _("Deprecated")
        WITHDRAWN = "withdrawn", _("Withdrawn")

    code = models.CharField(max_length=96, unique=True)
    version = models.CharField(max_length=32)
    name = models.CharField(max_length=128)
    description = models.TextField()
    orchestration_flow_version = models.ForeignKey(
        OrchestrationFlowVersion,
        on_delete=models.PROTECT,
        related_name="processing_profile_versions",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="processing_profile_versions_published",
    )
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)

    indicator_versions = models.ManyToManyField(
        "IndicatorVersion",
        through="ProcessingProfileIndicatorVersion",
        through_fields=("processing_profile_version", "indicator_version"),
        related_name="allowing_profile_versions",
        blank=True,
    )
    input_flow_versions = models.ManyToManyField(
        "InputFlowVersion",
        through="ProcessingProfileInputFlow",
        through_fields=("processing_profile_version", "input_flow_version"),
        related_name="using_profile_versions",
        blank=True,
    )

    objects = CatalogVersionQuerySet.as_manager()

    class Meta:
        verbose_name = "Processing profile version"
        verbose_name_plural = "Processing profile versions"
        ordering = ["name", "version", "code"]
        indexes = [
            models.Index(fields=["status", "code"], name="ix_process_profile_status")
        ]

    def __str__(self) -> str:
        return f"{self.name} {self.version} ({self.status})"

    def clean(self):
        super().clean()
        self.code = (self.code or "").strip()
        self.version = (self.version or "").strip()
        self.name = (self.name or "").strip()
        self.description = (self.description or "").strip()
        errors = {}
        for field_name, message in (
            ("code", _("Processing profile code is required.")),
            ("version", _("Processing profile version is required.")),
            ("name", _("Processing profile name is required.")),
            ("description", _("Processing profile description is required.")),
        ):
            if not getattr(self, field_name):
                errors[field_name] = message
        if not self.pk and self.status != self.Status.DRAFT:
            errors["status"] = _(
                "New processing profile versions must start as draft and use "
                "the lifecycle service."
            )
        if self._state.adding and (
            self.status != self.Status.DRAFT
            or self.published_at is not None
            or self.published_by_id is not None
        ):
            errors["status"] = _("New catalog versions must start as draft.")
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).first()
            if original is not None:
                if (
                    self.published_at != original.published_at
                    or self.published_by_id != original.published_by_id
                ):
                    errors["published_at"] = _("Use the audited lifecycle service.")
                if self.status != original.status:
                    errors["status"] = _(
                        "Use the processing profile lifecycle service to change status."
                    )
                if original.status != self.Status.DRAFT:
                    semantic_fields = (
                        "code",
                        "version",
                        "name",
                        "description",
                        "orchestration_flow_version_id",
                    )
                    if any(
                        getattr(self, field) != getattr(original, field)
                        for field in semantic_fields
                    ):
                        errors["__all__"] = _(
                            "Published, deprecated or withdrawn processing profiles "
                            "are immutable; duplicate the profile instead."
                        )
        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.pk:
            type(self).objects.select_for_update().get(pk=self.pk)
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        current_status = self.status
        if self.pk:
            current_status = (
                type(self).objects.values_list("status", flat=True).get(pk=self.pk)
            )
        if current_status != self.Status.DRAFT:
            raise ValidationError(_("Only draft processing profiles can be deleted."))
        return super().delete(*args, **kwargs)


class ProfileCompositionQuerySet(models.QuerySet):
    """Keep ORM relation writes validated and serialized with profile publication."""

    def update(self, **kwargs):
        raise ValidationError("Use validated profile composition saves.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Use validated profile composition saves.")

    @transaction.atomic
    def bulk_create(self, objs, **kwargs):
        if kwargs.get("ignore_conflicts") or kwargs.get("update_conflicts"):
            raise ValidationError(
                "Conflict-skipping composition writes are unsupported."
            )
        objs = list(objs)
        for obj in objs:
            obj.save(using=self.db, force_insert=True)
        return objs

    @transaction.atomic
    def delete(self):
        for obj in self.select_for_update():
            owner = ProcessingProfileVersion.objects.select_for_update().get(
                pk=obj.processing_profile_version_id
            )
            if owner.status != "draft":
                raise ValidationError("Published profile composition is immutable.")
        return super().delete()


class ProcessingProfileInputFlow(models.Model):
    processing_profile_version = models.ForeignKey(
        ProcessingProfileVersion,
        on_delete=models.CASCADE,
        related_name="input_flow_links",
    )
    dataset = models.ForeignKey(
        Dataset,
        on_delete=models.PROTECT,
        related_name="processing_profile_input_links",
    )
    input_flow_version = models.ForeignKey(
        InputFlowVersion,
        on_delete=models.PROTECT,
        related_name="processing_profile_input_links",
    )

    objects = ProfileCompositionQuerySet.as_manager()

    class Meta:
        verbose_name = "Processing profile input flow"
        verbose_name_plural = "Processing profile input flows"
        ordering = ["dataset__code", "input_flow_version__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["processing_profile_version", "dataset"],
                name="uniq_process_profile_dataset",
            )
        ]

    def __str__(self) -> str:
        return f"{self.processing_profile_version.code}:{self.dataset.code}"

    def clean(self):
        super().clean()
        errors = {}
        if self.pk:
            original_profile_id = (
                type(self)
                .objects.values_list("processing_profile_version_id", flat=True)
                .get(pk=self.pk)
            )
            original_status = ProcessingProfileVersion.objects.values_list(
                "status", flat=True
            ).get(pk=original_profile_id)
            if original_status != ProcessingProfileVersion.Status.DRAFT:
                errors["processing_profile_version"] = _(
                    "Input flows of a non-draft profile are immutable."
                )
        if self.processing_profile_version_id:
            status = ProcessingProfileVersion.objects.values_list(
                "status", flat=True
            ).get(pk=self.processing_profile_version_id)
            if status != ProcessingProfileVersion.Status.DRAFT:
                errors["processing_profile_version"] = _(
                    "Input flows can be changed only while the profile is draft."
                )
        if self.dataset_id and self.input_flow_version_id:
            flow_dataset_id = self.input_flow_version.dataset_specification.dataset_id
            if self.dataset_id != flow_dataset_id:
                errors["input_flow_version"] = _(
                    "The input flow specification must belong to the selected dataset."
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            ProcessingProfileVersion.objects.select_for_update().get(
                pk=self.processing_profile_version_id
            )
            self.full_clean()
            return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            status = (
                ProcessingProfileVersion.objects.select_for_update()
                .values_list("status", flat=True)
                .get(pk=self.processing_profile_version_id)
            )
            if status != ProcessingProfileVersion.Status.DRAFT:
                raise ValidationError(
                    _("Input flows can be changed only while the profile is draft.")
                )
            return super().delete(*args, **kwargs)


class ProcessingProfileIndicatorVersion(models.Model):
    processing_profile_version = models.ForeignKey(
        ProcessingProfileVersion,
        on_delete=models.CASCADE,
        related_name="indicator_version_links",
    )
    indicator_version = models.ForeignKey(
        IndicatorVersion,
        on_delete=models.PROTECT,
        related_name="processing_profile_links",
    )
    proposed_by_default = models.BooleanField(default=False)

    objects = ProfileCompositionQuerySet.as_manager()

    class Meta:
        verbose_name = "Processing profile indicator version"
        verbose_name_plural = "Processing profile indicator versions"
        ordering = ["indicator_version__indicator__code", "indicator_version__version"]
        constraints = [
            models.UniqueConstraint(
                fields=["processing_profile_version", "indicator_version"],
                name="uniq_process_profile_indicator",
            )
        ]

    def __str__(self) -> str:
        return f"{self.processing_profile_version.code}:{self.indicator_version.code}"

    def clean(self):
        super().clean()
        if not self.processing_profile_version_id:
            return
        if self.pk:
            original_profile_id = (
                type(self)
                .objects.values_list("processing_profile_version_id", flat=True)
                .get(pk=self.pk)
            )
            original_status = ProcessingProfileVersion.objects.values_list(
                "status", flat=True
            ).get(pk=original_profile_id)
            if original_status != ProcessingProfileVersion.Status.DRAFT:
                raise ValidationError(
                    {
                        "processing_profile_version": _(
                            "Indicators of a non-draft profile are immutable."
                        )
                    }
                )
        status = ProcessingProfileVersion.objects.values_list("status", flat=True).get(
            pk=self.processing_profile_version_id
        )
        if status != ProcessingProfileVersion.Status.DRAFT:
            raise ValidationError(
                {
                    "processing_profile_version": _(
                        "Indicators can be changed only while the profile is draft."
                    )
                }
            )

    def save(self, *args, **kwargs):
        with transaction.atomic():
            ProcessingProfileVersion.objects.select_for_update().get(
                pk=self.processing_profile_version_id
            )
            self.full_clean()
            return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            status = (
                ProcessingProfileVersion.objects.select_for_update()
                .values_list("status", flat=True)
                .get(pk=self.processing_profile_version_id)
            )
            if status != ProcessingProfileVersion.Status.DRAFT:
                raise ValidationError(
                    _("Indicators can be changed only while the profile is draft.")
                )
            return super().delete(*args, **kwargs)


class ProcessingProfileVersionStatusEvent(models.Model):
    processing_profile_version = models.ForeignKey(
        ProcessingProfileVersion,
        on_delete=models.PROTECT,
        related_name="status_events",
    )
    from_status = models.CharField(max_length=16, blank=True)
    to_status = models.CharField(
        max_length=16,
        choices=ProcessingProfileVersion.Status.choices,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="processing_profile_version_status_changes",
    )
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Processing profile version status event"
        verbose_name_plural = "Processing profile version status events"
        ordering = ["changed_at", "id"]

    def __str__(self) -> str:
        return (
            f"{self.processing_profile_version}:"
            f"{self.from_status or '-'}->{self.to_status}"
        )


# ==========================
# Contracts
# ==========================


def contract_program_path(instance, filename):
    # Use contract_code for folder
    return f"contracts/{instance.contract_code}/program/{filename}"


def contract_doc_path(instance, filename):
    # Use related contract code
    return f"contracts/{instance.contract.contract_code}/documents/{filename}"


def _add_years_safe(value: date, years: int) -> date:
    """Add full years to a date, clamping leap-day to Feb 28 when needed."""
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(month=2, day=28, year=value.year + years)


def _default_invitation_expiration():
    return timezone.now() + timedelta(days=7)


class Contract(TimeStampedModel):
    """
    Contract lifecycle model.

    - A contract belongs to exactly one lot, one client agency and one
      contractor company.
    - `version` and `contract_type` are auto-managed on create:
      first contract for the tuple (lot, agency, company) => version 0 + start,
      next contracts => incremental version + renewal.
    - If `end_date` is omitted, it defaults to `start_date + 6 years`.
    - Overlaps on the same lot are forbidden.
    - Closed contracts are immutable (except automatic audit timestamps).
    """

    class ContractType(models.TextChoices):
        START = "start", _("Start")
        RENEWAL = "renewal", _("Renewal")

    class ContractStatus(models.TextChoices):
        DRAFT = "draft", _("Draft")
        ACTIVE = "active", _("Active")
        CLOSED = "closed", _("Closed")

    contract_code = models.CharField(max_length=64, unique=True)
    client_agency = models.ForeignKey(
        Agency,
        on_delete=models.PROTECT,
        related_name="contracts_as_client",
        help_text="Client agency",
    )
    contractor_company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name="contracts_as_contractor",
        help_text="Contractor company",
    )
    governing_authority = models.ForeignKey(
        Authority,
        on_delete=models.PROTECT,
        related_name="contracts",
        blank=True,
        null=True,
        help_text="Governing authority with read-only visibility of the contract.",
    )
    start_date = models.DateField()
    end_date = models.DateField(blank=True, null=True)

    tender_id = models.CharField(
        max_length=64,
        blank=True,
        help_text=(
            "Associated tender/procurement identifier (optional; no dedicated table)"
        ),
    )

    contract_type = models.CharField(max_length=7, choices=ContractType.choices)
    version = models.PositiveIntegerField(
        help_text="Auto progressive serial for (lot, client_agency, contractor_company)"
    )

    # Program (es. NetEx)
    contract_program_file = models.FileField(
        upload_to=contract_program_path,
        blank=True,
        null=True,
        validators=[FileExtensionValidator(allowed_extensions=["xml", "zip"])],
        help_text="NetEx file (XML/ZIP) with the contractual program",
    )
    lot = models.ForeignKey(Lot, on_delete=models.PROTECT, related_name="contracts")
    status = models.CharField(
        max_length=16,
        choices=ContractStatus.choices,
        default=ContractStatus.DRAFT,
    )
    closed_at = models.DateTimeField(blank=True, null=True)
    closed_reason = models.CharField(max_length=255, blank=True)
    replaced_by = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="replaces",
    )

    class Meta:
        verbose_name = "Contract"
        verbose_name_plural = "Contracts"
        constraints = [
            models.UniqueConstraint(
                fields=["lot", "client_agency", "contractor_company", "version"],
                name="unique_contract_version_per_lot_pair",
            ),
            models.CheckConstraint(
                condition=models.Q(end_date__gte=models.F("start_date"))
                | models.Q(end_date__isnull=True),
                name="contract_date_range_ok",
            ),
            ExclusionConstraint(
                name="exclude_contract_overlap_per_lot",
                expressions=[
                    ("lot", RangeOperators.EQUAL),
                    (
                        Func(
                            F("start_date"),
                            F("end_date"),
                            function="daterange",
                            template="%(function)s(%(expressions)s, '[]')",
                            output_field=DateRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
            ),
        ]
        indexes = [
            models.Index(fields=["client_agency", "contractor_company"]),
            models.Index(fields=["lot", "start_date"]),
        ]
        ordering = ["-start_date", "contract_code"]

    @property
    def contract_type_label(self) -> str:
        """Human-readable label for contract_type, robust for type checkers."""
        try:
            return self.ContractType(self.contract_type).label
        except ValueError:
            return self.contract_type or ""

    @property
    def is_active_today(self) -> bool:
        t = date.today()
        return (
            self.status == self.ContractStatus.ACTIVE
            and self.start_date <= t
            and (self.end_date is None or self.end_date >= t)
        )

    def clean(self):
        errors = {}
        replaced_by_id = getattr(self, "replaced_by_id", None)
        lot_id = getattr(self, "lot_id", None)
        client_agency_id = getattr(self, "client_agency_id", None)
        effective_end_date = self.end_date
        if effective_end_date is None and self.start_date is not None:
            effective_end_date = _add_years_safe(self.start_date, 6)

        if effective_end_date is not None and effective_end_date < self.start_date:
            errors["end_date"] = _(
                "End date must be greater than or equal to start date."
            )

        if self.status == self.ContractStatus.CLOSED:
            if self.closed_at is None:
                errors["closed_at"] = _(
                    "Closed contracts must have a closing timestamp."
                )
            if not self.closed_reason:
                errors["closed_reason"] = _(
                    "Closed contracts must include a closing reason."
                )
        else:
            if self.closed_at is not None:
                errors["closed_at"] = _(
                    "closed_at must be empty unless contract is closed."
                )
            if self.closed_reason:
                errors["closed_reason"] = _(
                    "closed_reason must be empty unless contract is closed."
                )
            if replaced_by_id is not None:
                errors["replaced_by"] = _(
                    "Only closed contracts can reference a replacement."
                )

        if (
            replaced_by_id is not None
            and self.pk is not None
            and replaced_by_id == self.pk
        ):
            errors["replaced_by"] = _("A contract cannot replace itself.")

        lot_agency_id = getattr(getattr(self, "lot", None), "agency_id", None)
        if lot_agency_id and client_agency_id and lot_agency_id != client_agency_id:
            errors["lot"] = _("Selected lot does not belong to the client agency.")

        if lot_id and self.start_date and effective_end_date:
            overlaps = type(self).objects.filter(
                lot_id=lot_id,
                start_date__lte=effective_end_date,
            )
            overlaps = overlaps.filter(
                models.Q(end_date__isnull=True)
                | models.Q(end_date__gte=self.start_date)
            )
            if self.pk:
                overlaps = overlaps.exclude(pk=self.pk)
            if overlaps.exists():
                errors["lot"] = _(
                    "Another contract already exists for this lot"
                    " in the selected period. "
                    "Close/update the existing contract first."
                )

        if errors:
            raise ValidationError(errors)

    def _enforce_closed_immutability(self):
        if not self.pk:
            return

        original = type(self).objects.get(pk=self.pk)
        if original.status != self.ContractStatus.CLOSED:
            return

        protected_fields = {
            "contract_code",
            "client_agency_id",
            "contractor_company_id",
            "governing_authority_id",
            "start_date",
            "end_date",
            "tender_id",
            "contract_type",
            "version",
            "contract_program_file",
            "lot_id",
            "status",
            "closed_at",
            "closed_reason",
            "replaced_by_id",
        }

        changed_fields = []
        for field_name in protected_fields:
            current_value = getattr(self, field_name)
            original_value = getattr(original, field_name)
            if current_value != original_value:
                changed_fields.append(field_name)

        if changed_fields:
            raise ValidationError(
                _("Closed contracts are immutable (except automatic audit timestamps).")
            )

    def _set_auto_version_and_type_for_new_contract(self):
        if self.pk:
            return
        lot_id = getattr(self, "lot_id", None)
        client_agency_id = getattr(self, "client_agency_id", None)
        contractor_company_id = getattr(self, "contractor_company_id", None)
        if not (lot_id and client_agency_id and contractor_company_id):
            return

        existing_qs = type(self).objects.filter(
            lot_id=lot_id,
            client_agency_id=client_agency_id,
            contractor_company_id=contractor_company_id,
        )
        latest = existing_qs.order_by("-version").first()
        if latest is None:
            self.version = 0
            self.contract_type = self.ContractType.START
        else:
            self.version = latest.version + 1
            self.contract_type = self.ContractType.RENEWAL

    def _enforce_auto_fields_immutability(self):
        if not self.pk:
            return

        original = type(self).objects.get(pk=self.pk)
        if self.version != original.version:
            raise ValidationError(
                {"version": _("Version is auto-managed and cannot be edited.")}
            )
        if self.contract_type != original.contract_type:
            raise ValidationError(
                {
                    "contract_type": _(
                        "Contract type is auto-managed and cannot be edited."
                    )
                }
            )

    def save(self, *args, **kwargs):
        self._set_auto_version_and_type_for_new_contract()
        if self.end_date is None and self.start_date is not None:
            self.end_date = _add_years_safe(self.start_date, 6)

        self._enforce_auto_fields_immutability()
        self._enforce_closed_immutability()
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.contract_code} ({self.contract_type_label})"


# 2do
# evaluate how to associate, to a contract, the users/emails that will be
# allowed to access the contract’s admin sections
# evaluate possible integrations with IAM to provision the new users


class ContractDocument(TimeStampedModel):
    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, related_name="documents"
    )
    name = models.CharField(max_length=255, blank=True)
    file = models.FileField(
        upload_to=contract_doc_path,
        validators=[
            FileExtensionValidator(
                allowed_extensions=["pdf", "doc", "docx", "odt", "zip"]
            )
        ],
    )

    class Meta:
        verbose_name = "Contract document"
        verbose_name_plural = "Contract documents"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.name or self.file.name.split("/")[-1]


class ContractPublication(TimeStampedModel):
    """
    Immutable publication snapshot for a contract.

    Each publication stores a versioned JSON snapshot of the contract aggregate
    as it existed at publication time.
    """

    contract = models.ForeignKey(
        Contract,
        on_delete=models.CASCADE,
        related_name="publications",
    )
    configuration_revision = models.ForeignKey(
        "ContractConfigurationRevision",
        on_delete=models.PROTECT,
        related_name="publications",
    )
    publication_version = models.PositiveIntegerField()
    published_at = models.DateTimeField(default=timezone.now, db_index=True)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_publications_created",
    )
    snapshot_schema_version = models.CharField(
        max_length=32,
        default="canonical-json-v1",
    )
    snapshot = models.JSONField(default=dict)
    snapshot_checksum = models.CharField(max_length=71)

    class Meta:
        verbose_name = "Contract publication"
        verbose_name_plural = "Contract publications"
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "publication_version"],
                name="unique_contract_publication_version",
            )
        ]
        indexes = [
            models.Index(fields=["contract", "-published_at"]),
            models.Index(fields=["snapshot_checksum"]),
        ]
        ordering = ["-published_at", "-publication_version"]

    def clean(self):
        super().clean()
        errors = {}
        if self.publication_version is None or self.publication_version < 1:
            errors["publication_version"] = _("Publication version must be >= 1.")
        if not isinstance(self.snapshot, dict):
            errors["snapshot"] = _("Snapshot must be a JSON object.")
        if not self.snapshot_schema_version:
            errors["snapshot_schema_version"] = _(
                "Snapshot schema version is required."
            )
        checksum_value = self.snapshot_checksum.removeprefix("sha256:")
        if (
            not self.snapshot_checksum.startswith("sha256:")
            or len(checksum_value) != 64
            or any(character not in "0123456789abcdef" for character in checksum_value)
        ):
            errors["snapshot_checksum"] = _(
                "Snapshot checksum must use sha256:<64 lowercase hex characters>."
            )
        if self.configuration_revision_id:
            revision = self.configuration_revision
            if revision.contract_id != self.contract_id:
                errors["configuration_revision"] = _(
                    "The configuration revision must belong to the publication "
                    "contract."
                )
            if revision.status != ContractConfigurationRevision.Status.APPROVED:
                errors["configuration_revision"] = _(
                    "Only an approved configuration revision can be published."
                )
            if self.snapshot_schema_version != revision.snapshot_schema_version:
                errors["snapshot_schema_version"] = _(
                    "Publication and revision snapshot schema versions must match."
                )
            if self.snapshot != revision.configuration_snapshot:
                errors["snapshot"] = _(
                    "The publication must contain the exact approved revision snapshot."
                )
            if self.snapshot_checksum != revision.snapshot_checksum:
                errors["snapshot_checksum"] = _(
                    "Publication and revision snapshot checksums must match."
                )
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).first()
            immutable_fields = (
                "contract_id",
                "configuration_revision_id",
                "publication_version",
                "published_at",
                "published_by_id",
                "snapshot_schema_version",
                "snapshot",
                "snapshot_checksum",
            )
            if original is not None and any(
                getattr(self, field) != getattr(original, field)
                for field in immutable_fields
            ):
                errors["__all__"] = _("Contract publications are immutable.")
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Contract publications are immutable."))

    def __str__(self) -> str:
        return f"{self.contract.contract_code} v{self.publication_version}"


class RevisionDeletionQuerySet(models.QuerySet):
    @transaction.atomic
    def delete(self):
        counts = {}
        total = 0
        for row in self.select_for_update().order_by("pk"):
            deleted, details = row.delete()
            total += deleted
            for key, value in details.items():
                counts[key] = counts.get(key, 0) + value
        return total, counts


class ContractConfigurationRevision(TimeStampedModel):
    """Complete temporal snapshot of a contract's technical configuration."""

    objects = RevisionDeletionQuerySet.as_manager()

    SNAPSHOT_SCHEMA_VERSION = "canonical-json-v1"

    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        APPROVED = "approved", _("Approved")
        WITHDRAWN = "withdrawn", _("Withdrawn")

    contract = models.ForeignKey(
        Contract,
        on_delete=models.CASCADE,
        related_name="configuration_revisions",
    )
    revision_number = models.PositiveIntegerField()
    code = models.CharField(max_length=128, unique=True)
    processing_profile_version = models.ForeignKey(
        ProcessingProfileVersion,
        on_delete=models.PROTECT,
        related_name="contract_revisions",
    )
    valid_from = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    change_reason = models.TextField()
    replaces_revision = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        related_name="replacement_revisions",
        null=True,
        blank=True,
    )
    snapshot_schema_version = models.CharField(
        max_length=32,
        default=SNAPSHOT_SCHEMA_VERSION,
    )
    configuration_snapshot = models.JSONField(default=dict, blank=True)
    snapshot_checksum = models.CharField(max_length=71, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_configuration_revisions_created",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_configuration_revisions_approved",
    )
    approved_at = models.DateTimeField(null=True, blank=True, db_index=True)
    withdrawn_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_configuration_revisions_withdrawn",
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True, db_index=True)
    withdrawal_reason = models.TextField(blank=True)

    class Meta:
        verbose_name = "Contract configuration revision"
        verbose_name_plural = "Contract configuration revisions"
        ordering = ["contract__contract_code", "valid_from", "revision_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "revision_number"],
                name="unique_contract_revision_number",
            ),
            models.UniqueConstraint(
                fields=["contract", "valid_from"],
                condition=models.Q(status="approved"),
                name="unique_approved_contract_revision_date",
            ),
        ]
        indexes = [
            models.Index(
                fields=["contract", "status", "valid_from"],
                name="ix_contract_rev_resolution",
            )
        ]

    def __str__(self) -> str:
        return f"{self.contract.contract_code}:{self.code} ({self.status})"

    def clean(self):
        super().clean()
        self.code = (self.code or "").strip()
        self.change_reason = (self.change_reason or "").strip()
        errors = {}
        if not self.code:
            errors["code"] = _("Revision code is required.")
        if not self.change_reason:
            errors["change_reason"] = _("Change reason is required.")
        if self.replaces_revision_id:
            if self.replaces_revision_id == self.pk:
                errors["replaces_revision"] = _("A revision cannot replace itself.")
            elif self.replaces_revision.contract_id != self.contract_id:
                errors["replaces_revision"] = _(
                    "The replaced revision must belong to the same contract."
                )
        if not self.pk and self.status != self.Status.DRAFT:
            errors["status"] = _(
                "New revisions must start as draft and use the lifecycle service."
            )
        if self.status == self.Status.DRAFT:
            if self.configuration_snapshot:
                errors["configuration_snapshot"] = _(
                    "Draft revisions cannot store an approved snapshot."
                )
            if self.snapshot_checksum:
                errors["snapshot_checksum"] = _(
                    "Draft revisions cannot store an approved checksum."
                )
        if self.snapshot_checksum:
            checksum_value = self.snapshot_checksum.removeprefix("sha256:")
            if (
                not self.snapshot_checksum.startswith("sha256:")
                or len(checksum_value) != 64
                or any(
                    character not in "0123456789abcdef" for character in checksum_value
                )
            ):
                errors["snapshot_checksum"] = _(
                    "Snapshot checksum must use sha256:<64 lowercase hex characters>."
                )
        if self.status == self.Status.APPROVED:
            if (
                not isinstance(self.configuration_snapshot, dict)
                or not self.configuration_snapshot
            ):
                errors["configuration_snapshot"] = _(
                    "Approved revisions require a configuration snapshot."
                )
            if not self.snapshot_checksum:
                errors["snapshot_checksum"] = _(
                    "Approved revisions require a snapshot checksum."
                )
            if self.snapshot_schema_version not in {
                "canonical-json-v1",
                "canonical-json-v2",
                "canonical-json-v3",
                "canonical-json-v4",
            }:
                errors["snapshot_schema_version"] = _(
                    "Unsupported revision snapshot schema version."
                )
            if self.approved_at is None:
                errors["approved_at"] = _(
                    "Approved revisions require an approval timestamp."
                )
        if self.status == self.Status.WITHDRAWN and not self.withdrawal_reason.strip():
            errors["withdrawal_reason"] = _(
                "Withdrawn revisions require a withdrawal reason."
            )
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).first()
            if original is not None:
                if self.status != original.status:
                    errors["status"] = _(
                        "Use the contract revision lifecycle service to change status."
                    )
                if original.status != self.Status.DRAFT:
                    immutable_fields = (
                        "contract_id",
                        "revision_number",
                        "code",
                        "processing_profile_version_id",
                        "valid_from",
                        "change_reason",
                        "replaces_revision_id",
                        "snapshot_schema_version",
                        "configuration_snapshot",
                        "snapshot_checksum",
                        "withdrawal_reason",
                    )
                    if any(
                        getattr(self, field) != getattr(original, field)
                        for field in immutable_fields
                    ):
                        errors["__all__"] = _(
                            "Approved or withdrawn revisions are immutable."
                        )
        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args, **kwargs):
        if not self._state.adding:
            type(self).objects.select_for_update().get(pk=self.pk)
        self.full_clean()
        return super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args, **kwargs):
        status = self.status
        if self.pk:
            status = (
                type(self)
                .objects.select_for_update()
                .values_list("status", flat=True)
                .get(pk=self.pk)
            )
        if status != self.Status.DRAFT:
            raise ValidationError(_("Only draft revisions can be deleted."))
        self.indicator_configurations.all().delete()
        return super().delete(*args, **kwargs)


class ContractConfigurationRevisionStatusEvent(models.Model):
    """Append-only audit event for revision lifecycle decisions."""

    revision = models.ForeignKey(
        ContractConfigurationRevision,
        on_delete=models.CASCADE,
        related_name="status_events",
    )
    from_status = models.CharField(
        max_length=16,
        choices=ContractConfigurationRevision.Status.choices,
    )
    to_status = models.CharField(
        max_length=16,
        choices=ContractConfigurationRevision.Status.choices,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_configuration_revision_status_changes",
    )
    reason = models.TextField()
    snapshot_checksum = models.CharField(max_length=71, blank=True)
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Contract configuration revision status event"
        verbose_name_plural = "Contract configuration revision status events"
        ordering = ["changed_at", "id"]

    def __str__(self) -> str:
        return f"{self.revision.code}:{self.from_status}->{self.to_status}"


class ContractInputSelection(models.Model):
    revision = models.ForeignKey(
        ContractConfigurationRevision,
        on_delete=models.CASCADE,
        related_name="input_selections",
    )
    processing_profile_input_flow = models.ForeignKey(
        ProcessingProfileInputFlow,
        on_delete=models.PROTECT,
        related_name="contract_input_selections",
    )

    class Meta:
        verbose_name = "Contract input selection"
        verbose_name_plural = "Contract input selections"
        ordering = ["processing_profile_input_flow__dataset__code"]
        constraints = [
            models.UniqueConstraint(
                fields=["revision", "processing_profile_input_flow"],
                name="unique_contract_revision_input",
            )
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.pk:
            original_revision_id = (
                type(self).objects.values_list("revision_id", flat=True).get(pk=self.pk)
            )
            original_status = ContractConfigurationRevision.objects.values_list(
                "status", flat=True
            ).get(pk=original_revision_id)
            if original_status != ContractConfigurationRevision.Status.DRAFT:
                errors["revision"] = _(
                    "Inputs of an approved or withdrawn revision are immutable."
                )
        if self.revision_id:
            revision_status = ContractConfigurationRevision.objects.values_list(
                "status", flat=True
            ).get(pk=self.revision_id)
            if revision_status != ContractConfigurationRevision.Status.DRAFT:
                errors["revision"] = _(
                    "Inputs can be changed only while the revision is draft."
                )
        if self.revision_id and self.processing_profile_input_flow_id:
            if (
                self.processing_profile_input_flow.processing_profile_version_id
                != self.revision.processing_profile_version_id
            ):
                errors["processing_profile_input_flow"] = _(
                    "The input must belong to the revision processing profile."
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            ContractConfigurationRevision.objects.select_for_update().get(
                pk=self.revision_id
            )
            self.full_clean()
            return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            status = (
                ContractConfigurationRevision.objects.select_for_update()
                .values_list("status", flat=True)
                .get(pk=self.revision_id)
            )
            if status != ContractConfigurationRevision.Status.DRAFT:
                raise ValidationError(
                    _("Inputs can be changed only while the revision is draft.")
                )
            return super().delete(*args, **kwargs)


class ContractRevisionIndicatorQuerySet(models.QuerySet):
    """Prevent bulk writes from bypassing revision locks and validation."""

    def update(self, **kwargs):
        raise ValidationError("Update revision indicators through validated saves.")

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("Create revision indicators through validated saves.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Update revision indicators through validated saves.")

    @transaction.atomic
    def delete(self):
        rows = list(self.select_related("revision").order_by("revision_id", "pk"))
        for row in rows:
            revision = ContractConfigurationRevision.objects.select_for_update().get(
                pk=row.revision_id
            )
            if revision.status != "draft":
                raise ValidationError(
                    "Only draft indicator configurations can be deleted."
                )
        IndicatorPenalty.objects.filter(
            contract_revision_indicator_id__in=[r.pk for r in rows]
        ).delete()
        return super().delete()


class ContractRevisionIndicator(models.Model):
    """Select a profile-approved indicator version for one contract revision."""

    objects = ContractRevisionIndicatorQuerySet.as_manager()

    revision = models.ForeignKey(
        ContractConfigurationRevision,
        on_delete=models.CASCADE,
        related_name="indicator_configurations",
    )
    processing_profile_indicator_version = models.ForeignKey(
        ProcessingProfileIndicatorVersion,
        on_delete=models.PROTECT,
        related_name="contract_indicator_configurations",
    )
    thresholds = models.JSONField(default=dict, blank=True)
    aggregation = models.JSONField(default=dict, blank=True)
    penalties = models.JSONField(default=dict, blank=True)
    parameters = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Indicatore della revisione"
        verbose_name_plural = "Indicatori della revisione"
        ordering = [
            "processing_profile_indicator_version__indicator_version__indicator__code"
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["revision", "processing_profile_indicator_version"],
                name="unique_revision_profile_indicator",
            )
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.pk:
            original_revision_id = (
                type(self).objects.values_list("revision_id", flat=True).get(pk=self.pk)
            )
            if original_revision_id != self.revision_id:
                errors["revision"] = _(
                    "A selection cannot move between revisions; create a new selection."
                )
            original_status = ContractConfigurationRevision.objects.values_list(
                "status", flat=True
            ).get(pk=original_revision_id)
            if original_status != ContractConfigurationRevision.Status.DRAFT:
                errors["revision"] = _(
                    "Indicators of an approved or withdrawn revision are immutable."
                )
        for field_name in ("thresholds", "aggregation", "penalties", "parameters"):
            try:
                setattr(
                    self,
                    field_name,
                    validate_business_configuration(
                        getattr(self, field_name), field_name=field_name
                    ),
                )
            except ValidationError as exc:
                errors[field_name] = exc.messages
        if self.revision_id:
            revision_status = ContractConfigurationRevision.objects.values_list(
                "status", flat=True
            ).get(pk=self.revision_id)
            if revision_status != ContractConfigurationRevision.Status.DRAFT:
                errors["revision"] = _(
                    "Indicators can be changed only while the revision is draft."
                )
        if self.revision_id and self.processing_profile_indicator_version_id:
            profile_link = self.processing_profile_indicator_version
            if (
                profile_link.processing_profile_version_id
                != self.revision.processing_profile_version_id
            ):
                errors["processing_profile_indicator_version"] = _(
                    "The indicator version must belong to the revision profile."
                )
            from rpsd_config.exchange_agreement.services.parameter_schema import (
                validate_indicator_parameters,
            )

            try:
                validate_indicator_parameters(
                    profile_link.indicator_version.parameter_schema,
                    self.parameters,
                    partial=True,
                )
            except ValidationError as exc:
                errors["parameters"] = exc.messages
            duplicates = (
                type(self)
                .objects.filter(
                    revision_id=self.revision_id,
                    processing_profile_indicator_version__indicator_version__indicator_id=(
                        profile_link.indicator_version.indicator_id
                    ),
                )
                .exclude(pk=self.pk)
            )
            if duplicates.exists():
                errors["processing_profile_indicator_version"] = _(
                    "Only one version per logical indicator can be selected."
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            revision_ids = {self.revision_id}
            if self.pk:
                revision_ids.add(
                    type(self)
                    .objects.values_list("revision_id", flat=True)
                    .get(pk=self.pk)
                )
            list(
                ContractConfigurationRevision.objects.select_for_update()
                .filter(pk__in=revision_ids)
                .order_by("pk")
            )
            # Discard cached relations: status and profile must reflect the lock.
            self._state.fields_cache.pop("revision", None)
            self.full_clean()
            return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            status = (
                ContractConfigurationRevision.objects.select_for_update()
                .values_list("status", flat=True)
                .get(pk=self.revision_id)
            )
            if status != ContractConfigurationRevision.Status.DRAFT:
                raise ValidationError(
                    _("Indicators can be changed only while the revision is draft.")
                )
            self.evaluation_penalties.all().delete()
            return super().delete(*args, **kwargs)


@receiver(pre_delete, sender=ContractConfigurationRevision)
def protect_non_draft_contract_revision_delete(sender, instance, **kwargs):
    status = (
        ContractConfigurationRevision.objects.select_for_update()
        .values_list("status", flat=True)
        .get(pk=instance.pk)
    )
    if status != ContractConfigurationRevision.Status.DRAFT:
        raise ValidationError(_("Only draft revisions can be deleted."))


@receiver(pre_delete, sender=ContractInputSelection)
@receiver(pre_delete, sender=ContractRevisionIndicator)
def protect_frozen_contract_revision_children(sender, instance, **kwargs):
    status = (
        ContractConfigurationRevision.objects.select_for_update()
        .values_list("status", flat=True)
        .get(pk=instance.revision_id)
    )
    if status != ContractConfigurationRevision.Status.DRAFT:
        raise ValidationError(
            _("Approved or withdrawn revision content cannot be deleted.")
        )


class IntegrationPrincipal(TimeStampedModel):
    """Technical M2M client associated with a transport company."""

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        SUSPENDED = "suspended", _("Suspended")
        REVOKED = "revoked", _("Revoked")

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="integration_principals",
    )
    name = models.CharField(max_length=128)
    environment = models.CharField(max_length=8, default="prod", db_index=True)
    keycloak_client_id = models.CharField(max_length=255, unique=True)
    keycloak_client_uuid = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    last_secret_rotation_at = models.DateTimeField(blank=True, null=True, db_index=True)
    client_secret_ciphertext = models.TextField(blank=True, default="")
    client_secret_key_id = models.CharField(max_length=64, blank=True, default="")
    client_secret_updated_at = models.DateTimeField(
        blank=True,
        null=True,
        db_index=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="integration_principals_created",
    )

    class Meta:
        verbose_name = "Integration principal"
        verbose_name_plural = "Integration principals"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "name", "environment"],
                name="unique_integration_principal_per_company_name_env",
            )
        ]
        indexes = [
            models.Index(fields=["company", "environment"]),
            models.Index(fields=["company", "status"]),
        ]

    def clean(self):
        super().clean()
        self.environment = (self.environment or "prod").strip().lower()
        self.keycloak_client_id = (self.keycloak_client_id or "").strip()
        self.keycloak_client_uuid = (self.keycloak_client_uuid or "").strip()
        self.name = (self.name or "").strip()
        if not self.name:
            raise ValidationError({"name": _("Name is required.")})
        if not self.keycloak_client_id:
            raise ValidationError(
                {"keycloak_client_id": _("Keycloak client id is required.")}
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.keycloak_client_id} ({self.company})"


class IntegrationGrant(TimeStampedModel):
    """Contract-scoped permission assigned to an M2M integration principal."""

    class Action(models.TextChoices):
        INGEST_WRITE = "ingest:write", _("Ingest write")

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        DISABLED = "disabled", _("Disabled")

    principal = models.ForeignKey(
        IntegrationPrincipal,
        on_delete=models.CASCADE,
        related_name="grants",
    )
    contract = models.ForeignKey(
        Contract,
        on_delete=models.CASCADE,
        related_name="integration_grants",
    )
    action = models.CharField(
        max_length=64,
        choices=Action.choices,
        default=Action.INGEST_WRITE,
        db_index=True,
    )
    data_category = models.CharField(max_length=64, blank=True, null=True)
    valid_from = models.DateTimeField(blank=True, null=True, db_index=True)
    valid_to = models.DateTimeField(blank=True, null=True, db_index=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="integration_grants_created",
    )

    class Meta:
        verbose_name = "Integration grant"
        verbose_name_plural = "Integration grants"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(valid_from__isnull=True)
                    | models.Q(valid_to__isnull=True)
                    | models.Q(valid_to__gte=models.F("valid_from"))
                ),
                name="integration_grant_valid_window",
            ),
            models.UniqueConstraint(
                fields=["principal", "contract", "action"],
                condition=models.Q(data_category__isnull=True, status="active"),
                name="uniq_active_integration_grant_no_category",
            ),
            models.UniqueConstraint(
                fields=["principal", "contract", "action", "data_category"],
                condition=models.Q(data_category__isnull=False, status="active"),
                name="uniq_active_integration_grant_with_category",
            ),
        ]
        indexes = [
            models.Index(
                fields=["principal", "status", "action"],
                name="ix_igr_pri_stat_act",
            ),
            models.Index(
                fields=["principal", "contract", "status"],
                name="ix_igr_pri_ctr_stat",
            ),
            models.Index(
                fields=["contract", "status", "action"],
                name="ix_igr_ctr_stat_act",
            ),
        ]

    def clean(self):
        super().clean()
        self.action = (self.action or self.Action.INGEST_WRITE).strip()
        normalized_category = (self.data_category or "").strip().lower()
        self.data_category = normalized_category or None
        errors = {}
        if self.action not in {choice[0] for choice in self.Action.choices}:
            errors["action"] = _("Unsupported integration grant action.")
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            errors["valid_to"] = _(
                "valid_to must be greater than or equal to valid_from."
            )
        principal_company_id = getattr(self.principal, "company_id", None)
        contract_company_id = getattr(self.contract, "contractor_company_id", None)
        if principal_company_id and contract_company_id:
            if principal_company_id != contract_company_id:
                errors["contract"] = _(
                    "Integration grant contract must belong to the principal company."
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        category = self.data_category or "*"
        return (
            f"{self.principal.keycloak_client_id} -> "
            f"{self.contract.contract_code} {self.action} {category}"
        )


class ContractMembership(TimeStampedModel):
    """
    RBAC assignment scoped to a single contract.

    Superusers keep global access, while non-superusers are authorized via
    contract memberships.
    """

    class Role(models.TextChoices):
        CONTRACT_ADMIN = "contract_admin", _("Contract admin")
        CONTRACT_EDITOR = "contract_editor", _("Contract editor")
        CONTRACT_READER = "contract_reader", _("Contract reader")

    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, related_name="memberships"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="contract_memberships",
    )
    role = models.CharField(max_length=32, choices=Role.choices)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_memberships_created",
    )

    class Meta:
        verbose_name = "Contract membership"
        verbose_name_plural = "Contract memberships"
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "user"], name="unique_contract_membership_user"
            )
        ]
        indexes = [
            models.Index(fields=["contract", "role"]),
            models.Index(fields=["user"]),
        ]

    def __str__(self) -> str:
        return f"{self.contract.contract_code} - {self.user} ({self.role})"

    @classmethod
    def role_rank(cls, role: str) -> int:
        order = {
            cls.Role.CONTRACT_READER: 0,
            cls.Role.CONTRACT_EDITOR: 1,
            cls.Role.CONTRACT_ADMIN: 2,
        }
        return order.get(role, -1)

    @property
    def can_manage_contract(self) -> bool:
        return self.role in {self.Role.CONTRACT_ADMIN, self.Role.CONTRACT_EDITOR}


class AgencyMembership(TimeStampedModel):
    """RBAC assignment scoped to an agency."""

    class Role(models.TextChoices):
        AGENCY_ADMIN = "agency_admin", _("Agency admin")
        AGENCY_EDITOR = "agency_editor", _("Agency editor")
        AGENCY_READER = "agency_reader", _("Agency reader")

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        REVOKED = "revoked", _("Revoked")
        SYNC_ERROR = "sync_error", _("Sync error")

    class Source(models.TextChoices):
        INVITATION = "invitation", _("Invitation")
        BOOTSTRAP = "bootstrap", _("Bootstrap")
        KEYCLOAK_SYNC = "keycloak_sync", _("Keycloak sync")
        ADMIN_ACTION = "admin_action", _("Admin action")
        MANUAL_MIGRATION = "manual_migration", _("Manual migration")

    agency = models.ForeignKey(
        Agency, on_delete=models.CASCADE, related_name="memberships"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agency_memberships",
    )
    role = models.CharField(max_length=32, choices=Role.choices)
    status = models.CharField(
        max_length=32, choices=Status.choices, default=Status.ACTIVE
    )
    source = models.CharField(
        max_length=32,
        choices=Source.choices,
        default=Source.MANUAL_MIGRATION,
    )
    keycloak_group_path = models.CharField(max_length=255, blank=True)
    keycloak_user_id = models.CharField(max_length=255, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_sync_error = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agency_memberships_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agency_memberships_updated",
    )
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agency_memberships_revoked",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Agency membership"
        verbose_name_plural = "Agency memberships"
        constraints = [
            models.UniqueConstraint(
                fields=["agency", "user"], name="unique_agency_membership_user"
            )
        ]
        indexes = [
            models.Index(fields=["agency", "role"]),
            models.Index(fields=["agency", "status"]),
            models.Index(fields=["user"]),
            models.Index(fields=["user", "status"]),
        ]

    def __str__(self) -> str:
        return f"{self.agency.agency_key} - {self.user} ({self.role})"

    @classmethod
    def role_rank(cls, role: str) -> int:
        order = {
            cls.Role.AGENCY_READER: 0,
            cls.Role.AGENCY_EDITOR: 1,
            cls.Role.AGENCY_ADMIN: 2,
        }
        return order.get(role, -1)

    @property
    def can_manage_agency(self) -> bool:
        return self.status == self.Status.ACTIVE and self.role == self.Role.AGENCY_ADMIN

    @property
    def is_active(self) -> bool:
        return self.status == self.Status.ACTIVE


class AgencyInvitation(TimeStampedModel):
    """Invitation token to assign an agency-scoped role."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        ACCEPTED = "accepted", _("Accepted")
        REJECTED = "rejected", _("Rejected")
        EXPIRED = "expired", _("Expired")
        REVOKED = "revoked", _("Revoked")

    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    agency = models.ForeignKey(
        Agency, on_delete=models.CASCADE, related_name="invitations"
    )
    email = models.EmailField(
        blank=True,
        null=True,
        help_text=_(
            "Optional target email. If empty, the invitation is open and can be used "
            "by the first user who accepts the token."
        ),
    )
    role_to_assign = models.CharField(
        max_length=32, choices=AgencyMembership.Role.choices
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agency_invitations_created",
    )
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agency_invitations_accepted",
    )
    rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agency_invitations_rejected",
    )
    expires_at = models.DateTimeField(default=_default_invitation_expiration)
    accepted_at = models.DateTimeField(blank=True, null=True)
    rejected_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )

    class Meta:
        verbose_name = "Agency invitation"
        verbose_name_plural = "Agency invitations"
        constraints = [
            models.UniqueConstraint(
                fields=["agency", "email", "role_to_assign"],
                condition=models.Q(status="pending", email__isnull=False),
                name="unique_pending_agency_invitation_per_email_role",
            ),
            models.UniqueConstraint(
                fields=["agency", "role_to_assign"],
                condition=models.Q(status="pending", email__isnull=True),
                name="unique_pending_open_agency_invitation_per_role",
            ),
        ]
        indexes = [
            models.Index(fields=["agency", "status"]),
            models.Index(fields=["email"]),
            models.Index(fields=["token"]),
        ]

    def clean(self):
        errors = {}
        if self.status == self.Status.ACCEPTED:
            if self.accepted_at is None:
                errors["accepted_at"] = _("Accepted invitations must have accepted_at.")
            if self.accepted_by is None:
                errors["accepted_by"] = _("Accepted invitations must have accepted_by.")
            if self.email and self.accepted_by is not None:
                accepted_email = getattr(self.accepted_by, "email", "")
                if accepted_email.lower() != self.email.lower():
                    errors["accepted_by"] = _(
                        "Accepted user email does not match"
                        " the invitation target email."
                    )
            if self.rejected_at is not None:
                errors["rejected_at"] = _(
                    "rejected_at must be empty unless invitation status is rejected."
                )
            if self.rejected_by is not None:
                errors["rejected_by"] = _(
                    "rejected_by must be empty unless invitation status is rejected."
                )
        elif self.status == self.Status.REJECTED:
            if self.rejected_at is None:
                errors["rejected_at"] = _("Rejected invitations must have rejected_at.")
            if self.rejected_by is None:
                errors["rejected_by"] = _("Rejected invitations must have rejected_by.")
            if self.email and self.rejected_by is not None:
                rejected_email = getattr(self.rejected_by, "email", "")
                if rejected_email.lower() != self.email.lower():
                    errors["rejected_by"] = _(
                        "Rejected user email does not match"
                        " the invitation target email."
                    )
            if self.accepted_at is not None:
                errors["accepted_at"] = _(
                    "accepted_at must be empty unless invitation status is accepted."
                )
            if self.accepted_by is not None:
                errors["accepted_by"] = _(
                    "accepted_by must be empty unless invitation status is accepted."
                )
        else:
            if self.accepted_at is not None:
                errors["accepted_at"] = _(
                    "accepted_at must be empty unless invitation status is accepted."
                )
            if self.accepted_by is not None:
                errors["accepted_by"] = _(
                    "accepted_by must be empty unless invitation status is accepted."
                )
            if self.rejected_at is not None:
                errors["rejected_at"] = _(
                    "rejected_at must be empty unless invitation status is rejected."
                )
            if self.rejected_by is not None:
                errors["rejected_by"] = _(
                    "rejected_by must be empty unless invitation status is rejected."
                )
        if self.status == self.Status.PENDING and self.expires_at <= timezone.now():
            errors["expires_at"] = _("Pending invitations must expire in the future.")
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def is_valid(self) -> bool:
        return self.status == self.Status.PENDING and self.expires_at > timezone.now()

    def __str__(self) -> str:
        target = self.email or "open-invite"
        return f"{self.agency.agency_key} -> {target} ({self.role_to_assign})"


class ContractInvitation(TimeStampedModel):
    """
    Invitation token to assign a role on a specific contract.

    The system only generates and stores tokens; invitation delivery is handled
    manually outside the application.

    Invitation modes:
    - Targeted invitation: `email` is set, and only a user with the same email
      can accept the token.
    - Open invitation: `email` is empty, and the first user who accepts the
      token consumes it.
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        ACCEPTED = "accepted", _("Accepted")
        REJECTED = "rejected", _("Rejected")
        EXPIRED = "expired", _("Expired")
        REVOKED = "revoked", _("Revoked")

    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, related_name="invitations"
    )
    email = models.EmailField(
        blank=True,
        null=True,
        help_text=_(
            "Optional target email. If empty, the invitation is open and can be used "
            "by the first user who accepts the token."
        ),
    )
    role_to_assign = models.CharField(
        max_length=32, choices=ContractMembership.Role.choices
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_invitations_created",
    )
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_invitations_accepted",
    )
    rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contract_invitations_rejected",
    )
    expires_at = models.DateTimeField(default=_default_invitation_expiration)
    accepted_at = models.DateTimeField(blank=True, null=True)
    rejected_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )

    class Meta:
        verbose_name = "Contract invitation"
        verbose_name_plural = "Contract invitations"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    role_to_assign__in=[
                        ContractMembership.Role.CONTRACT_EDITOR,
                        ContractMembership.Role.CONTRACT_READER,
                    ]
                ),
                name="contract_invitation_role_editor_or_reader_only",
            ),
            models.UniqueConstraint(
                fields=["contract", "email", "role_to_assign"],
                condition=models.Q(status="pending", email__isnull=False),
                name="unique_pending_contract_invitation_per_email_role",
            ),
            models.UniqueConstraint(
                fields=["contract", "role_to_assign"],
                condition=models.Q(status="pending", email__isnull=True),
                name="unique_pending_open_contract_invitation_per_role",
            ),
        ]
        indexes = [
            models.Index(fields=["contract", "status"]),
            models.Index(fields=["email"]),
            models.Index(fields=["token"]),
        ]

    def clean(self):
        errors = {}

        if self.role_to_assign == ContractMembership.Role.CONTRACT_ADMIN:
            errors["role_to_assign"] = _(
                "Contract invitations can assign only"
                " contract_editor or contract_reader."
            )

        if self.status == self.Status.ACCEPTED:
            if self.accepted_at is None:
                errors["accepted_at"] = _("Accepted invitations must have accepted_at.")
            if self.accepted_by is None:
                errors["accepted_by"] = _("Accepted invitations must have accepted_by.")
            if self.email and self.accepted_by is not None:
                accepted_email = getattr(self.accepted_by, "email", "")
                if accepted_email.lower() != self.email.lower():
                    errors["accepted_by"] = _(
                        "Accepted user email does not match"
                        " the invitation target email."
                    )
            if self.rejected_at is not None:
                errors["rejected_at"] = _(
                    "rejected_at must be empty unless invitation status is rejected."
                )
            if self.rejected_by is not None:
                errors["rejected_by"] = _(
                    "rejected_by must be empty unless invitation status is rejected."
                )
        elif self.status == self.Status.REJECTED:
            if self.rejected_at is None:
                errors["rejected_at"] = _("Rejected invitations must have rejected_at.")
            if self.rejected_by is None:
                errors["rejected_by"] = _("Rejected invitations must have rejected_by.")
            if self.email and self.rejected_by is not None:
                rejected_email = getattr(self.rejected_by, "email", "")
                if rejected_email.lower() != self.email.lower():
                    errors["rejected_by"] = _(
                        "Rejected user email does not match"
                        " the invitation target email."
                    )
            if self.accepted_at is not None:
                errors["accepted_at"] = _(
                    "accepted_at must be empty unless invitation status is accepted."
                )
            if self.accepted_by is not None:
                errors["accepted_by"] = _(
                    "accepted_by must be empty unless invitation status is accepted."
                )
        else:
            if self.accepted_at is not None:
                errors["accepted_at"] = _(
                    "accepted_at must be empty unless invitation status is accepted."
                )
            if self.accepted_by is not None:
                errors["accepted_by"] = _(
                    "accepted_by must be empty unless invitation status is accepted."
                )
            if self.rejected_at is not None:
                errors["rejected_at"] = _(
                    "rejected_at must be empty unless invitation status is rejected."
                )
            if self.rejected_by is not None:
                errors["rejected_by"] = _(
                    "rejected_by must be empty unless invitation status is rejected."
                )

        if self.status == self.Status.PENDING and self.expires_at <= timezone.now():
            errors["expires_at"] = _("Pending invitations must expire in the future.")

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def is_valid(self) -> bool:
        return self.status == self.Status.PENDING and self.expires_at > timezone.now()

    def __str__(self) -> str:
        target = self.email or "open-invite"
        return f"{self.contract.contract_code} -> {target} ({self.role_to_assign})"


# Rule models are loaded after the historical domain to keep additive migrations.
from rpsd_config.exchange_agreement.validation_models import (  # noqa: E402, F401
    ContractDependencyConfiguration,
    DatasetVersionRule,
    DependencyRequiredDimension,
    IndicatorDimension,
    IndicatorVersionDependency,
    IndicatorVersionDimension,
    IndicatorVersionInput,
    IndicatorVersionRule,
    IndicatorVersionRuleDimension,
    ValidationRule,
    ValidationRuleStatusEvent,
    ValidationRuleVersion,
    ValidationTypeVersion,
)


@receiver(pre_delete)
def protect_catalog_and_profile_deletion(sender, instance, **kwargs):
    """Cover cascades and bulk collectors in addition to instance methods."""
    if isinstance(
        instance,
        (
            DatasetSpecification,
            InputFlowVersion,
            OrchestrationFlowVersion,
            ProcessingProfileVersion,
        ),
    ):
        if (
            type(instance).objects.select_for_update().get(pk=instance.pk).status
            != "draft"
        ):
            raise ValidationError("Only draft catalog versions can be deleted.")
    if isinstance(
        instance, (ProcessingProfileInputFlow, ProcessingProfileIndicatorVersion)
    ):
        owner = ProcessingProfileVersion.objects.select_for_update().get(
            pk=instance.processing_profile_version_id
        )
        if owner.status != "draft":
            raise ValidationError("Published profile composition is immutable.")


# Register revision-owned evaluations after both domain and rule catalogs exist.
from rpsd_config.exchange_agreement.bundle_models import (  # noqa: E402, F401
    BundleImport,
    BundleImportItem,
)
from rpsd_config.exchange_agreement.evaluation_models import (  # noqa: E402, F401
    EvaluationPenaltyDimension,
    EvaluationThresholdDimension,
    IndicatorEvaluationThreshold,
    IndicatorPenalty,
)
