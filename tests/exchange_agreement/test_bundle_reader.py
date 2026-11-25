# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
import io
import zipfile

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase

from rpsd_config.exchange_agreement.services.bundle_preview import preview_bundle
from rpsd_config.exchange_agreement.services.bundle_reader import read_bundle


class BundleReaderTests(SimpleTestCase):
    def test_duplicate_json_keys_fail_before_the_static_validator(self):
        source = io.BytesIO()
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("bundle.json", '{"digest":"first","digest":"second"}')
        source.seek(0)

        bundle, _, issues = read_bundle(source)

        self.assertIsNone(bundle)
        self.assertEqual([issue.check for issue in issues], ["bundle_read"])
        self.assertIn("Chiave JSON ripetuta: digest", issues[0].message)

    def test_archive_paths_fail_before_extraction(self):
        source = io.BytesIO()
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("bundle.json", "{}")
            archive.writestr("assets/../example.zip", "")
        source.seek(0)

        bundle, _, issues = read_bundle(source)

        self.assertIsNone(bundle)
        self.assertEqual([issue.check for issue in issues], ["bundle_read"])
        self.assertIn("percorso", issues[0].message)

    def test_anonymous_actor_cannot_preview_a_bundle(self):
        with self.assertRaises(PermissionDenied):
            preview_bundle(io.BytesIO(b""), actor=AnonymousUser())
