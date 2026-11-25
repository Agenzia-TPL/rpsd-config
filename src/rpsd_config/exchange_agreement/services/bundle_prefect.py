# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
"""Read deployment references through the configured Prefect API."""

from urllib.parse import quote, urlsplit

import requests
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from rpsd_config.exchange_agreement.bundle_models import BundleImport, BundleImportItem
from rpsd_config.exchange_agreement.models import (
    ProcessingProfileVersion,
    ValidationRuleVersion,
)
from rpsd_config.exchange_agreement.services.bundle_reader import bundle_issue


def bundle_deployments(bundle):
    """Collect required flow references and optional Prefect catalog references."""
    return (
        {
            flow["deployment_name"]
            for flow in bundle["input_flows"] + bundle["orchestration_flows"]
        }
        | {
            version["execution_reference"]
            for version in bundle["indicator_versions"]
            if version["execution_engine"] == "prefect"
            and version["execution_reference"]
        }
        | {
            rule["execution_reference"]
            for rule in bundle["validation_rule_versions"]
            if rule["execution_reference"]
        }
    )


def requires_prefect_publication_check(profile):
    content_type = ContentType.objects.get_for_model(ProcessingProfileVersion)
    return (
        BundleImportItem.objects.filter(content_type=content_type, object_id=profile.pk)
        .filter(
            Q(action="create", status__in=["applied", "preserved"])
            | Q(
                action="reuse",
                status="applied",
                bundle_import__state=BundleImport.State.APPLIED,
            )
        )
        .exists()
    )


def profile_deployments(profile, versions):
    flows = profile.input_flow_links.select_related("input_flow_version")
    rules = ValidationRuleVersion.objects.filter(
        Q(
            dataset_bindings__dataset_specification_id__in=[
                link.input_flow_version.dataset_specification_id for link in flows
            ]
        )
        | Q(indicator_bindings__indicator_version__in=versions)
    ).exclude(execution_reference="")
    return (
        {profile.orchestration_flow_version.deployment_name}
        | {link.input_flow_version.deployment_name for link in flows}
        | {
            version.execution_reference
            for version in versions
            if version.execution_engine == "prefect" and version.execution_reference
        }
        | set(rules.values_list("execution_reference", flat=True))
    )


def check_deployments(deployments, *, mode):
    """Return an outcome, safe endpoint and issues without invoking any flow."""
    if mode == "test":
        return "skipped", "", []
    url = settings.CONFIG_BUNDLE_PREFECT_API_URL.rstrip("/")
    try:
        parts = urlsplit(url)
        endpoint = parts.hostname
    except ValueError:
        parts = None
        endpoint = None
    if (
        not endpoint
        or len(endpoint) > 512
        or parts.scheme not in {"https", "http"}
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        return (
            "unavailable",
            "",
            [bundle_issue("prefect_unavailable", "Configurare l'URL API di Prefect.")],
        )
    issues = []
    token = settings.CONFIG_BUNDLE_PREFECT_API_TOKEN
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with requests.Session() as session:
        for name in sorted(deployments):
            segments = name.split("/")
            if len(segments) != 2 or any(
                not value or value in {".", ".."} or any(c.isspace() for c in value)
                for value in segments
            ):
                issues.append(
                    bundle_issue(
                        "prefect_reference_invalid",
                        "Usare un riferimento flow/deployment.",
                        key=name,
                        field="deployment_name",
                    )
                )
                continue
            path = "/".join(quote(value, safe="") for value in segments)
            try:
                response = session.get(
                    f"{url}/deployments/name/{path}",
                    headers=headers,
                    allow_redirects=False,
                    timeout=settings.CONFIG_BUNDLE_PREFECT_TIMEOUT_SECONDS,
                )
            except requests.RequestException:
                issues.append(
                    bundle_issue(
                        "prefect_unavailable",
                        "API Prefect non raggiungibile.",
                        key=name,
                    )
                )
                return "unavailable", endpoint, issues
            status = response.status_code
            if status == 200:
                try:
                    data = response.json()
                    if (
                        isinstance(data, dict)
                        and data.get("id")
                        and data.get("name") == segments[1]
                    ):
                        continue
                except ValueError:
                    pass
            if status == 404:
                check, message = "prefect_deployment_missing", "Deployment non trovato."
            elif status in {401, 403}:
                check, message = (
                    "prefect_authentication_failed",
                    "Accesso a Prefect rifiutato.",
                )
            else:
                check, message = (
                    "prefect_unavailable",
                    "Risposta API Prefect non valida.",
                )
            issues.append(bundle_issue(check, message, key=name))
            if check == "prefect_unavailable":
                return "unavailable", endpoint, issues
            if check == "prefect_authentication_failed":
                break
    return ("failed" if issues else "passed"), endpoint, issues
