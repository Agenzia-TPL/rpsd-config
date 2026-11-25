# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Persistent history and ownership evidence for catalog bundle imports."""

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import models


class BundleImport(models.Model):
    class Mode(models.TextChoices):
        NORMAL = "normal", "Normale"
        TEST = "test", "Test"

    class State(models.TextChoices):
        RECEIVED = "received", "Ricevuto"
        PREVIEW = "preview", "Anteprima accettata"
        REJECTED = "rejected", "Rifiutato"
        APPLIED = "applied", "Applicato"
        CLEANED = "cleaned", "Ripulito"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL
    )
    mode = models.CharField(max_length=8, choices=Mode.choices)
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.RECEIVED, db_index=True
    )
    archive_url = models.CharField(max_length=1024, blank=True)
    archive_sha256 = models.CharField(max_length=64, blank=True)
    original_filename = models.CharField(max_length=255)
    bundle_digest = models.CharField(max_length=64, blank=True, db_index=True)
    schema_version = models.CharField(max_length=64, blank=True)
    provenance = models.JSONField(default=dict)
    reports = models.JSONField(default=dict)
    prefect_checked_at = models.DateTimeField(null=True, blank=True)
    prefect_endpoint = models.CharField(max_length=512, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-pk",)
        verbose_name = "Import bundle"
        verbose_name_plural = "Import bundle"

    def __str__(self):
        return f"{self.original_filename} #{self.pk}"


class BundleImportItem(models.Model):
    bundle_import = models.ForeignKey(
        BundleImport, on_delete=models.PROTECT, related_name="items"
    )
    section = models.CharField(max_length=48)
    natural_key = models.TextField()
    content_type = models.ForeignKey(
        ContentType, null=True, blank=True, on_delete=models.PROTECT
    )
    object_id = models.PositiveBigIntegerField(null=True, blank=True)
    action = models.CharField(max_length=12)
    status = models.CharField(max_length=16)
    source_fingerprint = models.CharField(max_length=64, blank=True)
    stored_fingerprint = models.CharField(max_length=64, blank=True)
    diagnostics = models.JSONField(default=list)

    class Meta:
        ordering = ("pk",)
        indexes = [
            models.Index(
                fields=["content_type", "object_id"], name="ix_bundle_item_object"
            )
        ]
