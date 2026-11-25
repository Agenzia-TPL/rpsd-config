# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
from unittest.mock import patch

import requests
from django.test import SimpleTestCase, override_settings

from rpsd_config.exchange_agreement.services.bundle_prefect import check_deployments


@override_settings(
    CONFIG_BUNDLE_PREFECT_API_URL="https://prefect.example.test/api",
    CONFIG_BUNDLE_PREFECT_API_TOKEN="test-token",
    CONFIG_BUNDLE_PREFECT_TIMEOUT_SECONDS=2,
)
class BundlePrefectTests(SimpleTestCase):
    @patch("requests.Session")
    def test_test_mode_never_opens_a_session(self, session):
        self.assertEqual(
            check_deployments({"import/netex"}, mode="test"),
            ("skipped", "", []),
        )
        session.assert_not_called()

    @patch("requests.Session")
    def test_normal_mode_reads_existing_deployment(self, session):
        get = session.return_value.__enter__.return_value.get
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"name": "netex", "id": "demo"}

        self.assertEqual(
            check_deployments({"import/netex"}, mode="normal"),
            ("passed", "prefect.example.test", []),
        )
        get.assert_called_once_with(
            "https://prefect.example.test/api/deployments/name/import/netex",
            headers={"Authorization": "Bearer test-token"},
            timeout=2,
            allow_redirects=False,
        )

    @patch("requests.Session")
    def test_transport_authentication_and_missing_deployment_are_distinct(
        self, session
    ):
        get = session.return_value.__enter__.return_value.get
        for code, check in (
            (404, "prefect_deployment_missing"),
            (401, "prefect_authentication_failed"),
        ):
            with self.subTest(code=code):
                get.return_value.status_code = code
                result, _, issues = check_deployments({"import/netex"}, mode="normal")
                self.assertEqual(result, "failed")
                self.assertEqual(issues[0].check, check)

        get.side_effect = requests.Timeout
        result, _, issues = check_deployments({"import/netex"}, mode="normal")
        self.assertEqual(result, "unavailable")
        self.assertEqual(issues[0].check, "prefect_unavailable")
