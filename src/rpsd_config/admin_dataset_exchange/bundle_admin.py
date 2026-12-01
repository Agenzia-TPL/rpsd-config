# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Operator interface for the bundle import registry."""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

from rpsd_config.exchange_agreement.bundle_models import BundleImport, BundleImportItem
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

DETAIL = "admin:exchange_agreement_bundleimport_change"


class BundleUploadForm(forms.Form):
    bundle = forms.FileField(label="Archivio ZIP")
    mode = forms.ChoiceField(
        label="Modalità",
        choices=BundleImport.Mode.choices,
        initial=BundleImport.Mode.NORMAL,
        help_text="La modalità Test salta la ricerca dei deployment in Prefect.",
    )


class RegistryAdmin(admin.ModelAdmin):
    actions = None

    def has_view_permission(self, request, obj=None):
        try:
            require_catalog_admin(request.user)
        except PermissionDenied:
            return False
        return True

    def has_module_permission(self, request):
        return self.has_view_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BundleImport)
class BundleImportAdmin(RegistryAdmin):
    list_display = ("id", "original_filename", "mode", "state", "actor", "created_at")
    list_filter = ("mode", "state")
    search_fields = ("original_filename", "bundle_digest")
    fields = (
        "original_filename",
        "mode",
        "state",
        "actor",
        "created_at",
        "updated_at",
        "schema_version",
        "bundle_digest",
        "archive_sha256",
        "provenance",
        "prefect_endpoint",
        "prefect_checked_at",
    )
    readonly_fields = fields
    change_form_template = "admin/bundle_import/detail.html"

    def has_add_permission(self, request):
        return self.has_view_permission(request)

    def add_view(self, request, form_url="", extra_context=None):
        require_catalog_admin(request.user)
        form = BundleUploadForm(
            request.POST if request.method == "POST" else None,
            request.FILES if request.method == "POST" else None,
        )
        if form.is_valid():
            bundle = form.cleaned_data["bundle"]
            attempt, report = register_bundle(
                bundle,
                actor=request.user,
                mode=form.cleaned_data["mode"],
                filename=bundle.name,
            )
            self._notify_report(request, report)
            return redirect(DETAIL, attempt.pk)
        return TemplateResponse(
            request,
            "admin/bundle_import/upload.html",
            {
                **self.admin_site.each_context(request),
                **(extra_context or {}),
                "title": "Carica un bundle di profilo tecnico",
                "opts": self.model._meta,
                "form": form,
            },
        )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        require_catalog_admin(request.user)
        attempt = self.get_object(request, object_id)
        context = dict(extra_context or {})
        if attempt:
            context.update(
                report_stages=list(attempt.reports),
                can_apply=attempt.state == BundleImport.State.PREVIEW,
                can_preview_cleanup=attempt.state == BundleImport.State.APPLIED,
                cleanup_preview=attempt.reports.get("cleanup_preview"),
                items_url=reverse(
                    "admin:exchange_agreement_bundleimportitem_changelist"
                )
                + f"?bundle_import__id__exact={attempt.pk}",
            )
        return super().change_view(request, object_id, form_url, context)

    def get_urls(self):
        return [
            path(
                "<int:import_id>/report/",
                self.admin_site.admin_view(self.report),
                name="exchange_agreement_bundleimport_report",
            ),
            path(
                "<int:import_id>/operations/<slug:operation>/",
                self.admin_site.admin_view(self.run_operation),
                name="exchange_agreement_bundleimport_operation",
            ),
            *super().get_urls(),
        ]

    def report(self, request, import_id):
        require_catalog_admin(request.user)
        return bundle_report_response(
            get_object_or_404(BundleImport, pk=import_id),
            request.GET.get("stage", ""),
            request.GET.get("format", "json"),
        )

    def run_operation(self, request, import_id, operation):
        require_catalog_admin(request.user)
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        get_object_or_404(BundleImport, pk=import_id)
        try:
            if operation == "apply":
                self._notify_report(
                    request, apply_bundle(import_id, actor=request.user)
                )
            elif operation in {"cleanup-preview", "cleanup-apply"}:
                report = cleanup_bundle(
                    import_id,
                    actor=request.user,
                    apply=(operation == "cleanup-apply"),
                    plan_digest=request.POST.get("plan_digest"),
                )
                count = len(report["candidates"])
                self.message_user(
                    request,
                    f"Pulizia applicata. Rimossi {count} record."
                    if report["applied"]
                    else f"Anteprima della pulizia. {count} record rimovibili.",
                    messages.INFO,
                )
            else:
                raise Http404
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), messages.ERROR)
        return redirect(DETAIL, import_id)

    def _notify_report(self, request, report):
        if report["applied"]:
            self.message_user(request, "Bundle applicato in bozza.")
        elif report["outcome"] == "accepted":
            self.message_user(request, "Anteprima accettata. Puoi applicare l’import.")
        else:
            self.message_user(
                request, "Import rifiutato. Consulta il report.", messages.ERROR
            )


@admin.register(BundleImportItem)
class BundleImportItemAdmin(RegistryAdmin):
    list_display = ("bundle_import", "section", "natural_key", "action", "status")
    list_filter = ("section", "action", "status")
    search_fields = ("natural_key",)
    fields = (
        "bundle_import",
        "section",
        "natural_key",
        "action",
        "status",
        "content_type",
        "object_id",
        "source_fingerprint",
        "stored_fingerprint",
        "diagnostics",
    )
    readonly_fields = fields
