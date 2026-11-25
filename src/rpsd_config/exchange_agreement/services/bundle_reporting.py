# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
from collections import Counter

from django.http import Http404, HttpResponse
from django.utils.html import format_html

from rpsd_config.exchange_agreement.services.configuration_handoff import json_text


def bundle_report_response(attempt, stage, output_format):
    """Render the stored report without exposing the archive URL."""
    if not stage:
        stage = next(
            (
                name
                for name in ("cleanup", "cleanup_preview", "apply", "preview", "read")
                if name in attempt.reports
            ),
            "",
        )
    report = attempt.reports.get(stage)
    if report is None:
        raise Http404("Report non disponibile.")
    if output_format == "json":
        body, content_type = json_text(report), "application/json"
    elif output_format in {"md", "html"}:
        actions = Counter((a["action"], a["status"]) for a in report.get("actions", []))
        outcome = report.get("outcome", "pulizia")
        prefect_check = report.get("prefect_check", "n/d")
        lines = [
            f"# Import {attempt.pk} · {stage}",
            "",
            f"Modalità **{attempt.mode}** · esito **{outcome}**",
            f"Applicato **{report['applied']}** · verifica Prefect **{prefect_check}**",
            f"Digest **{attempt.bundle_digest or 'n/d'}**",
            f"Richiesto da **{attempt.actor or 'n/d'}**",
            "",
            *[
                f"- {action} / {status} · {count}"
                for (action, status), count in actions.items()
            ],
            *[
                f"- {i['severity']} · {i['section']} {i['key']} {i['field']}"
                f" · {i['message']}"
                for i in report.get("issues", [])
            ],
        ]
        if actions:
            lines.extend(["", "## Oggetti del piano"])
            lines.extend(
                f"- {a['section']} · {a['key']} · {a['action']} / {a['status']}"
                for a in report["actions"]
            )
        if "candidates" in report:
            lines.extend(
                [
                    f"- Candidati · {len(report['candidates'])}",
                    f"- Conservati · {len(report['preserved'])}",
                    f"- Riusati · {len(report['reused'])}",
                    "",
                    "## Record rimovibili",
                    *[
                        f"- {entry['section']} · {entry['natural_key']}"
                        for entry in report["candidates"]
                    ],
                    "",
                    "## Record conservati",
                    *[
                        f"- {entry['section']} · {entry['natural_key']}"
                        f" · {entry['reason']}"
                        for entry in report["preserved"]
                    ],
                    "",
                    "## Record riusati",
                    *[
                        f"- {entry['section']} · {entry['natural_key']}"
                        for entry in report["reused"]
                    ],
                ]
            )
        body = "\n".join(lines) + "\n"
        if output_format == "html":
            body, content_type = (
                format_html("<pre>{}</pre>", body),
                "text/html; charset=utf-8",
            )
        else:
            content_type = "text/markdown; charset=utf-8"
    else:
        raise Http404("Formato non disponibile.")
    response = HttpResponse(body, content_type=content_type)
    response["Content-Disposition"] = (
        f'attachment; filename="bundle-{attempt.pk}-{stage}.{output_format}"'
    )
    return response
