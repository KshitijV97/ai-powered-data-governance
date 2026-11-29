"""Policy-as-code: generate warehouse access controls FROM OpenMetadata metadata.

OpenMetadata policies protect the *catalogue* (who can see sample data,
who can edit tags); they do not stop a SQL user from reading the warehouse.
This step closes that gap for the POC: it reads each warehouse table's
column-level PIPEDA tags and table-level PIPEDAPurpose tags from the
OpenMetadata API and generates masked views + grants in Postgres.

Rules (PIPEDA 4.5 limiting use, 4.7 safeguards):
  HighRisk          -> column dropped from the view
  DirectIdentifier  -> pseudonymised (md5) unless the table's purpose matches the role's purpose
  QuasiIdentifier   -> visible (aggregation use)        Financial -> visible
  untagged          -> visible
Roles: marketing_analyst (purpose Marketing), fraud_analyst (purposes FraudPrevention, RegulatoryReporting)
"""

from __future__ import annotations

import json

import psycopg

from poc import config
from poc.om_client import OpenMetadata

# Which purposes each analyst role is allowed to use data for (PIPEDA 4.5: limit use to the stated purpose).
ROLE_PURPOSES = {
    "marketing_analyst": {"Marketing"},
    "fraud_analyst": {"FraudPrevention", "RegulatoryReporting"},
}
# Prefix for the per-role schemas that hold the generated views (e.g. governed_marketing_analyst).
GOVERNED_SCHEMA = "governed"


def column_sensitivity(col: dict) -> str | None:
    # Return the column's PIPEDA sensitivity class (e.g. "HighRisk"), or None if untagged.
    for x in col.get("tags", []):
        # Use only tags from the PIPEDA classification, not glossary terms that happen to share the prefix.
        if x["tagFQN"].startswith("PIPEDA.") and x.get("source") != "Glossary":
            # Split "PIPEDA.HighRisk" on the first dot and keep the part after it.
            return x["tagFQN"].split(".", 1)[1]
    return None


def build(om: OpenMetadata) -> tuple[list[str], list[dict]]:
    # sql collects the statements to run in Postgres; decisions records why each column was kept, masked or dropped (for the evidence file).
    sql: list[str] = []
    decisions: list[dict] = []
    # Keep only warehouse tables (dw and mart schemas in the OLAP service) and fetch their columns and tags.
    tables = [
        t
        for t in om.list_all("tables", {"fields": "columns,tags"})
        if t["fullyQualifiedName"].startswith(f"{config.OLAP_SERVICE}.bank_dw.")
        and t["databaseSchema"]["name"] in ("dw", "mart")
    ]
    # Build one set of statements per analyst role.
    for role, purposes in ROLE_PURPOSES.items():
        sql += [
            # Start from a clean slate: remove the role's existing access to the raw dw and mart schemas.
            f"REVOKE ALL ON ALL TABLES IN SCHEMA dw, mart FROM {role}",
            f"REVOKE USAGE ON SCHEMA dw, mart FROM {role}",
            f"GRANT CONNECT ON DATABASE bank_dw TO {role}",
            # Create the role's private schema for governed views and let it use that schema.
            f"CREATE SCHEMA IF NOT EXISTS {GOVERNED_SCHEMA}_{role}",
            f"GRANT USAGE ON SCHEMA {GOVERNED_SCHEMA}_{role} TO {role}",
        ]
        # sorted() makes the output order deterministic, so re-running produces the same SQL.
        for t in sorted(tables, key=lambda x: x["fullyQualifiedName"]):
            schema, name = t["databaseSchema"]["name"], t["name"]
            # Collect the purposes tagged on this table (e.g. {"Marketing"}).
            table_purposes = {
                x["tagFQN"].split(".", 1)[1]
                for x in t.get("tags", [])
                if x["tagFQN"].startswith("PIPEDAPurpose.")
            }
            # Set intersection: True if the role's purposes and the table's purposes overlap.
            purpose_match = bool(purposes & table_purposes)
            # exprs: SELECT list items for the view. dropped/masked: names of columns removed or pseudonymised.
            exprs, dropped, masked = [], [], []
            for c in t["columns"]:
                s = column_sensitivity(c)
                if s == "HighRisk":
                    # Highest-risk columns are left out of the view entirely.
                    dropped.append(c["name"])
                elif s == "DirectIdentifier" and not purpose_match:
                    # Replace the value with its md5 hash. The view still exposes the column, but not the raw value.
                    # The md5 is kept under the original name via AS.
                    exprs.append(f"md5({c['name']}::text) AS {c['name']}")
                    masked.append(c["name"])
                else:
                    # Everything else is passed through unchanged.
                    exprs.append(c["name"])
            view = f"{GOVERNED_SCHEMA}_{role}.{name}"
            where = ""
            # PIPEDA 4.3 consent check: the marketing role may only see marketing-tagged tables that have a customer_key.
            if (
                "Marketing" in purposes
                and "Marketing" in table_purposes
                and "customer_key" in [c["name"] for c in t["columns"]]
            ):
                # PIPEDA 4.3: marketing may only see customers whose MARKETING_EMAIL consent is current.
                # EXISTS keeps only rows that have a matching, granted, not-withdrawn consent record.
                where = (
                    f" WHERE EXISTS (SELECT 1 FROM dw.dim_consent dc WHERE dc.customer_key = {schema}.{name}.customer_key"
                    " AND dc.purpose = 'MARKETING_EMAIL' AND dc.granted AND dc.withdrawn_on IS NULL)"
                )
            sql += [
                # Recreate the view each run so it always reflects the current tags.
                f"DROP VIEW IF EXISTS {view}",
                f"CREATE VIEW {view} AS SELECT {', '.join(exprs)} FROM {schema}.{name}{where}",
                # Give the role read access to the view only, not to the underlying table.
                f"GRANT SELECT ON {view} TO {role}",
            ]
            # Record the decision for this table so the evidence file explains what was done and why.
            decisions.append(
                {
                    "role": role,
                    "view": view,
                    "source": f"{schema}.{name}",
                    "table_purposes": sorted(table_purposes),
                    "purpose_match": purpose_match,
                    "dropped": dropped,
                    "pseudonymised": masked,
                    "consent_row_filter": bool(where),  # True when a consent row filter was added
                }
            )
    return sql, decisions


def verify() -> list[dict]:
    # Test queries, each run as a real database user, to confirm the policy works.
    # Some should succeed and some should be denied.
    checks = []
    for role, q in [
        ("marketing_analyst", "SELECT email FROM governed_marketing_analyst.dim_customer LIMIT 1"),
        (
            "marketing_analyst",
            "SELECT email FROM governed_marketing_analyst.marketing_campaign_audience LIMIT 1",
        ),
        (
            "marketing_analyst",
            "SELECT count(*) FROM governed_marketing_analyst.marketing_campaign_audience",
        ),
        # Expected to fail: marketing_analyst should not be able to reach the raw dw schema.
        ("marketing_analyst", "SELECT email FROM dw.dim_customer LIMIT 1"),
        (
            "marketing_analyst",
            "SELECT full_name FROM governed_marketing_analyst.aml_large_cash_txn LIMIT 1",
        ),
        (
            "fraud_analyst",
            "SELECT full_name FROM governed_fraud_analyst.aml_large_cash_txn LIMIT 1",
        ),
        ("fraud_analyst", "SELECT account_number FROM governed_fraud_analyst.dim_account LIMIT 1"),
    ]:
        try:
            # Connect as the analyst role (not admin), so the test uses that role's permissions.
            with psycopg.connect(config.dsn("bank_dw", role, config.ANALYST_PASSWORD)) as c:
                v = c.execute(q).fetchone()
                # Show only the first 24 characters of the value; "no rows" when the result is empty.
                out = f"OK: {str(v[0])[:24]}..." if v else "OK: no rows"
        except psycopg.Error as e:
            # Permission denied or any SQL error. Keep only the first line of the message.
            out = "DENIED/ERROR: " + str(e).splitlines()[0][:90]
        checks.append({"role": role, "query": q, "result": out})
        print(f"  {role:<18} {q[:78]:<78} -> {out}")
    return checks


def main() -> None:
    # Read the catalogue, generate the SQL and decisions from its tags.
    om = OpenMetadata.login()
    sql, decisions = build(om)
    # autocommit=True runs each statement immediately (no wrapping transaction).
    with psycopg.connect(config.dsn("bank_dw"), autocommit=True) as conn:
        for stmt in sql:
            conn.execute(stmt)
    # Print a line for each view that changed something (dropped, masked or filtered).
    for d in decisions:
        if d["dropped"] or d["pseudonymised"] or d["consent_row_filter"]:
            print(
                f"  {d['view']:<52} drop={d['dropped']} pseudonymise={d['pseudonymised']}"
                + (" consent-row-filter" if d["consent_row_filter"] else "")
            )
    # Run the access checks and save the SQL, decisions and check results as evidence.
    checks = verify()
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (config.RESULTS_DIR / "enforcement.json").write_text(
        json.dumps({"decisions": decisions, "checks": checks, "sql": sql}, indent=2)
    )


if __name__ == "__main__":
    main()
