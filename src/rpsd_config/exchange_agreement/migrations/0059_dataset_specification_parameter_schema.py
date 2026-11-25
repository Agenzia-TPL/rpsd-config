# SPDX-FileCopyrightText: 2026 AGENZIA TPL BACINO CITTA' METROPOLITANA MILANO, MONZA E BRIANZA, LODI, PAVIA
# SPDX-License-Identifier: EUPL-1.2
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("exchange_agreement", "0058_formula_language_guidance"),
    ]

    operations = [
        migrations.AddField(
            model_name="datasetspecification",
            name="parameter_schema",
            field=models.JSONField(
                default=dict,
                blank=True,
                help_text=(
                    "Parametri configurabili per questo input "
                    "nella revisione contrattuale."
                ),
            ),
        ),
    ]
