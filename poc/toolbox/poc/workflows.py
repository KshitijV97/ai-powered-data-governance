"""Render OpenMetadata ingestion-framework workflow configs (YAML) for the POC.

The same configs are what the OpenMetadata UI "Agents" generate and schedule
through Airflow; here they are rendered to /work/workflows and executed with
the `metadata` CLI from the official ingestion image (scripts/run_poc.sh).

Data-quality tests are declared here "as code" and mapped to PIPEDA principles.
"""

from __future__ import annotations

import yaml

from poc import config
from poc.om_client import OpenMetadata

# Maps each OpenMetadata service name to the database name inside Postgres.
SERVICES = {
    config.OLTP_SERVICE: "core_banking",
    config.OLAP_SERVICE: "bank_dw",
}

# Regex for a valid Canadian postal code (A1A 1A1). The letter sets exclude D, F, I, O, Q, U, and W/Z in the first position.
PII_REGEX_CA_POSTAL = r"^[ABCEGHJ-NPRSTVXY][0-9][ABCEGHJ-NPRSTV-Z] [0-9][ABCEGHJ-NPRSTV-Z][0-9]$"
# Simple e-mail shape check: something@something.tld. It does not prove the address exists.
EMAIL_REGEX = r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"

# table FQN (without service) -> list of test cases. Each test name starts with the PIPEDA principle.
# Each test is a dict that becomes one data-quality test in OpenMetadata. dict(...) is shorthand for a dict literal.
DATA_QUALITY = {
    "core_banking.core.customer": [
        dict(
            name="p4_6_accuracy_postal_code_format",
            columnName="postal_code",
            testDefinitionName="columnValuesToMatchRegex",  # built-in test type: every value must match the regex
            parameterValues=[{"name": "regex", "value": PII_REGEX_CA_POSTAL}],
        ),
        dict(
            name="p4_6_accuracy_email_format",
            columnName="email",
            testDefinitionName="columnValuesToMatchRegex",
            parameterValues=[{"name": "regex", "value": EMAIL_REGEX}],
        ),
        dict(
            name="p4_6_accuracy_sin_unique",
            columnName="sin",
            testDefinitionName="columnValuesToBeUnique",  # no two customers may share a SIN
            parameterValues=[],
        ),
        dict(
            # Custom SQL test. The test passes when the query returns zero rows (threshold 0, strategy ROWS).
            name="p4_5_retention_closed_customers_purged",
            testDefinitionName="tableCustomSQLQuery",
            parameterValues=[
                {
                    "name": "sqlExpression",
                    # Rows returned here are customers closed more than 7 years ago, which should have been purged.
                    "value": "SELECT customer_id FROM core.customer WHERE customer_status = 'CLOSED' "
                    "AND closed_at < now() - interval '7 years'",
                },
                {"name": "strategy", "value": "ROWS"},  # count returned rows, not an aggregate
                {"name": "threshold", "value": "0"},  # fail if more than 0 rows come back
            ],
        ),
    ],
    "core_banking.core.card": [
        dict(
            # PIPEDA 4.4: the CVV must not be stored at all. Any row with a CVV is a failure.
            name="p4_4_limiting_collection_no_cvv_stored",
            testDefinitionName="tableCustomSQLQuery",
            parameterValues=[
                {
                    "name": "sqlExpression",
                    "value": "SELECT card_id FROM core.card WHERE cvv IS NOT NULL",
                },
                {"name": "strategy", "value": "ROWS"},
                {"name": "threshold", "value": "0"},
            ],
        ),
    ],
    "core_banking.core.customer_consent": [
        dict(
            # Consent cannot be withdrawn before it was given. Rows where withdrawal is earlier than capture are errors.
            name="p4_3_consent_withdrawal_after_capture",
            testDefinitionName="tableCustomSQLQuery",
            parameterValues=[
                {
                    "name": "sqlExpression",
                    "value": "SELECT consent_id FROM core.customer_consent WHERE withdrawn_at < captured_at",
                },
                {"name": "strategy", "value": "ROWS"},
                {"name": "threshold", "value": "0"},
            ],
        ),
        dict(
            name="p4_3_consent_purpose_not_null",
            columnName="purpose",
            testDefinitionName="columnValuesToBeNotNull",  # every consent record must name its purpose
            parameterValues=[],
        ),
    ],
    "bank_dw.mart.marketing_campaign_audience": [
        dict(
            # Every row in the audience must have consent_marketing = True.
            name="p4_3_consent_marketing_flag_true",
            columnName="consent_marketing",
            testDefinitionName="columnValuesToBeInSet",
            parameterValues=[{"name": "allowedValues", "value": "['True']"}],
        ),
        dict(
            # Cross-table check: flags audience members whose MARKETING_EMAIL consent was withdrawn. This is the planted defect from etl_to_dw.py.
            name="p4_3_consent_not_withdrawn",
            testDefinitionName="tableCustomSQLQuery",
            parameterValues=[
                {
                    "name": "sqlExpression",
                    "value": "SELECT a.customer_key FROM mart.marketing_campaign_audience a "
                    "JOIN dw.dim_consent c ON c.customer_key = a.customer_key AND c.purpose = 'MARKETING_EMAIL' "
                    "WHERE NOT c.granted OR c.withdrawn_on IS NOT NULL",
                },
                {"name": "strategy", "value": "ROWS"},
                {"name": "threshold", "value": "0"},
            ],
        ),
    ],
    "bank_dw.dw.dim_customer": [
        dict(
            # PIPEDA 4.4 minimisation: the warehouse keeps only the 3-character postal FSA, so every value must be exactly 3 characters.
            name="p4_4_minimisation_no_full_postal_code",
            columnName="postal_fsa",
            testDefinitionName="columnValueLengthsToBeBetween",
            parameterValues=[
                {"name": "minLength", "value": "3"},
                {"name": "maxLength", "value": "3"},
            ],
        ),
        dict(
            name="p4_5_retention_closed_customers_purged",
            testDefinitionName="tableCustomSQLQuery",
            parameterValues=[
                {
                    "name": "sqlExpression",
                    "value": "SELECT customer_key FROM dw.dim_customer WHERE closed_on < current_date - interval '7 years'",
                },
                {"name": "strategy", "value": "ROWS"},
                {"name": "threshold", "value": "0"},
            ],
        ),
    ],
    "bank_dw.mart.aml_large_cash_txn": [
        dict(
            # FINTRAC rule: large cash transaction reports only cover cash of CAD 10,000 or more. Smaller rows are errors.
            name="fintrac_lctr_min_amount",
            testDefinitionName="tableCustomSQLQuery",
            parameterValues=[
                {
                    "name": "sqlExpression",
                    "value": "SELECT transaction_key FROM mart.aml_large_cash_txn WHERE amount_cad < 10000",
                },
                {"name": "strategy", "value": "ROWS"},
                {"name": "threshold", "value": "0"},
            ],
        ),
    ],
}


def _server_config(token: str) -> dict:
    # Block the ingestion YAML uses to reach the OpenMetadata API. The JWT token authenticates the run.
    return {
        "openMetadataServerConfig": {
            "hostPort": config.OM_API,
            "authProvider": "openmetadata",
            "securityConfig": {"jwtToken": token},
        },
        "loggerLevel": "INFO",
    }


def _connection(database: str) -> dict:
    # Database connection block. Ingestion connects as the read-only om_reader account, not as admin.
    return {
        "config": {
            "type": "Postgres",
            "username": "om_reader",
            "authType": {"password": config.OM_READER_PASSWORD},
            "hostPort": f"{config.BANK_DB_HOST}:{config.BANK_DB_PORT}",
            "database": database,
            "ingestAllDatabases": False,  # only the one database named here
        }
    }


# Schemas that are skipped during ingestion (system and Postgres internals).
SCHEMA_FILTER = {"excludes": ["^information_schema$", "^pg_catalog$", "^public$", "^pg_toast$"]}


def render(token: str) -> list[str]:
    # Write one YAML file per workflow into /work/workflows and return the list of file paths.
    out_dir = config.WORK_DIR / "workflows"
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []

    def dump(name: str, cfg: dict):
        # Serialise the config dict as YAML. sort_keys=False keeps the keys in the order written here, which makes the files easier to read.
        p = out_dir / f"{name}.yaml"
        p.write_text(yaml.safe_dump(cfg, sort_keys=False))
        written.append(str(p))

    for svc, db in SERVICES.items():
        # Settings shared by all three workflows for this service.
        base = {"type": "postgres", "serviceName": svc, "serviceConnection": _connection(db)}
        # 1. Metadata workflow: reads table and column structure into the catalogue.
        dump(
            f"{svc}__metadata",
            {
                "source": {
                    **base,
                    "sourceConfig": {
                        "config": {
                            "type": "DatabaseMetadata",
                            "schemaFilterPattern": SCHEMA_FILTER,
                            "includeViews": True,
                            "markDeletedTables": True,  # mark tables removed from the database as deleted
                            "includeTags": True,
                        }
                    },
                },
                "sink": {
                    "type": "metadata-rest",
                    "config": {},
                },  # send results to OpenMetadata's REST API
                "workflowConfig": _server_config(token),
            },
        )
        # 2. Auto-classification workflow: samples column values and applies PII / PIPEDA tags.
        dump(
            f"{svc}__autoclassification",
            {
                "source": {
                    **base,
                    "sourceConfig": {
                        "config": {
                            "type": "AutoClassification",
                            "schemaFilterPattern": SCHEMA_FILTER,
                            "storeSampleData": True,  # keep sample rows so the UI can show them
                            "enableAutoClassification": True,
                            "confidence": 60,  # minimum confidence (percent) to apply a tag
                            "sampleDataCount": 50,  # rows sampled per table
                            "classificationLanguage": "en",
                        }
                    },
                },
                "processor": {
                    "type": "tag-pii-processor",
                    "config": {},
                },  # the processor that runs the recognizers
                "sink": {"type": "metadata-rest", "config": {}},
                "workflowConfig": _server_config(token),
            },
        )
        # 3. Profiler workflow: computes table and column statistics (row counts, nulls, distinct values).
        dump(
            f"{svc}__profiler",
            {
                "source": {
                    **base,
                    "sourceConfig": {
                        "config": {
                            "type": "Profiler",
                            "schemaFilterPattern": SCHEMA_FILTER,
                            "computeTableMetrics": True,
                            "computeColumnMetrics": True,
                        }
                    },
                },
                "processor": {"type": "orm-profiler", "config": {}},
                "sink": {"type": "metadata-rest", "config": {}},
                "workflowConfig": _server_config(token),
            },
        )

    # One data-quality workflow per table that has tests. Each runs its tests against the live database.
    for table, tests in DATA_QUALITY.items():
        db = table.split(".")[0]
        # Find the service that owns this database by reversing the SERVICES map.
        svc = next(s for s, d in SERVICES.items() if d == db)
        dump(
            f"dq__{table.replace('.', '_')}",  # file name, e.g. dq__core_banking.core.customer -> dq__core_banking_core_customer
            {
                "source": {
                    "type": "postgres",
                    "serviceName": svc,
                    "serviceConnection": _connection(db),
                    "sourceConfig": {
                        "config": {
                            "type": "TestSuite",
                            "entityFullyQualifiedName": f"{svc}.{table}",  # the table the tests belong to
                        }
                    },
                },
                "processor": {
                    "type": "orm-test-runner",
                    "config": {
                        "forceUpdate": True,
                        "testCases": tests,
                    },  # forceUpdate overwrites existing test definitions
                },
                "sink": {"type": "metadata-rest", "config": {}},
                "workflowConfig": _server_config(token),
            },
        )
    return written


def main() -> None:
    # Wait for the server to start, log in, get the ingestion bot's token, then write the YAML files.
    OpenMetadata.wait_until_ready()
    token = OpenMetadata.login().bot_token("ingestion-bot")
    for p in render(token):
        print("  rendered", p)


if __name__ == "__main__":
    main()
