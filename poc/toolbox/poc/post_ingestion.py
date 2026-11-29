"""Governance steps that need ingested tables.

python -m poc.post_ingestion metadata   # owners, domains, purposes, retention, tier, sensitivity roll-up
python -m poc.post_ingestion lineage    # ETL pipeline entity + column-level lineage OLTP -> OLAP
python -m poc.post_ingestion products   # data products, glossary links, data contract
"""

from __future__ import annotations

import sys

from poc import config
from poc import governance_model as gm
from poc.etl_to_dw import DW_LINEAGE, LINEAGE
from poc.om_client import OMError, OpenMetadata

# Map the short database name used in the code (e.g. "core_banking") to the OpenMetadata service that owns it.
DB_SERVICE = {"core_banking": config.OLTP_SERVICE, "bank_dw": config.OLAP_SERVICE}
# Sensitivity classes from most to least sensitive. rollup() uses this order to pick the table's overall level.
SENSITIVITY_ORDER = ["HighRisk", "DirectIdentifier", "QuasiIdentifier", "Financial"]


def fqn(db_table: str) -> str:
    """'bank_dw.dw.dim_customer' -> 'borealis_enterprise_dw_olap.bank_dw.dw.dim_customer'"""
    # Split off the database name, look up its OpenMetadata service, and prepend it to form the full name.
    return f"{DB_SERVICE[db_table.split('.')[0]]}.{db_table}"


def tag_label(tag_fqn: str, label_type: str = "Manual", state: str = "Confirmed") -> dict:
    # Build a tag object in the shape OpenMetadata expects when attaching a tag to an entity.
    # labelType says how it was applied (Manual, Automated); state says whether it is final (Confirmed) or pending.
    return {"tagFQN": tag_fqn, "source": "Classification", "labelType": label_type, "state": state}


def ref(e: dict, t: str) -> dict:
    # Build a lightweight reference (id + entity type) to another OpenMetadata entity, as used in owner and domain fields.
    return {"id": e["id"], "type": t}


# ---------------------------------------------------------------- metadata
def table_metadata(om: OpenMetadata) -> None:
    # Look up every team named in TABLE_METADATA once, up front, so each lookup is not repeated per table.
    # The set comprehension {v[1] ...} gathers the unique owner names.
    teams = {t: om.by_name("teams", t) for t in {v[1] for v in gm.TABLE_METADATA.values()}}
    # Unpack each table's governance settings from the governance_model definition.
    for key, (domain, owner, purposes, retention, tier) in gm.TABLE_METADATA.items():
        t = om.table(fqn(key))
        if not t:
            print(f"  ! {key} not found")
            continue
        # Keep existing tags, but drop any of the PIPEDA purpose, tier, or classification tags so they can be rewritten
        # below. Glossary tags are always kept.
        tags = [
            x
            for x in t.get("tags", [])
            if x.get("source") == "Glossary"
            or not x["tagFQN"].startswith(("PIPEDAPurpose.", "Tier.", "PIPEDA."))
        ]
        # Append the purpose tags, the tier tag, and the computed sensitivity roll-up tag.
        tags += [tag_label(f"PIPEDAPurpose.{p}") for p in purposes] + [tag_label(f"Tier.{tier}")]
        tags += rollup(t)
        dom = om.by_name("domains", domain)
        # PATCH the table with a JSON Patch list. "add" on a field replaces its value.
        om.patch(
            f"/v1/tables/{t['id']}",
            [
                {"op": "add", "path": "/tags", "value": tags},
                {"op": "add", "path": "/owners", "value": [ref(teams[owner], "team")]},
                {"op": "add", "path": "/domains", "value": [ref(dom, "domain")]},
                {"op": "add", "path": "/retentionPeriod", "value": retention},
            ],
        )
        # Print a one-line summary. The :<44 style pads the text to a fixed width so the columns line up.
        print(
            f"  {key:<44} domain={domain:<14} owner={owner:<16} retention={retention:<5} "
            f"purposes={','.join(purposes) or '-'}  sensitivity={', '.join(x['tagFQN'] for x in rollup(t)) or '-'}"
        )


def rollup(table: dict) -> list[dict]:
    """Table inherits its most sensitive column-level PIPEDA tag (needed for table-level policies)."""
    # Set of PIPEDA classes present on any column (e.g. {"HighRisk", "Financial"}).
    col_tags = {
        x["tagFQN"].split(".", 1)[1]
        for c in table["columns"]
        for x in c.get("tags", [])
        if x["tagFQN"].startswith("PIPEDA.")
    }
    # Return the first (most sensitive) level found, in the order given by SENSITIVITY_ORDER.
    for level in SENSITIVITY_ORDER:
        if level in col_tags:
            # Automated label type: the tag was derived by script, not chosen by a person.
            return [tag_label(f"PIPEDA.{level}", label_type="Automated")]
    return []


# ---------------------------------------------------------------- lineage
def lineage(om: OpenMetadata) -> None:
    # Register the ETL tool as a "pipeline service" in OpenMetadata. put() creates it or updates it if it already exists.
    svc = om.put(
        "/v1/services/pipelineServices",
        {
            "name": "borealis_batch_etl",
            "serviceType": "CustomPipeline",
            "description": "Borealis Bank nightly batch ETL (poc/toolbox/poc/etl_to_dw.py)",
            "connection": {"config": {"type": "CustomPipeline"}},
        },
    )
    # Register the pipeline itself. One task per target table lets lineage point at a specific load step.
    pipe = om.put(
        "/v1/pipelines",
        {
            "name": "nightly_oltp_to_dw",
            "displayName": "Nightly OLTP -> warehouse load",
            "service": svc["fullyQualifiedName"],
            "description": "Extracts core_banking (OLTP) into the bank_dw star schema and marts. Known defect: the "
            "marketing audience extract ignores consent withdrawal (see data-quality results).",
            "tasks": [
                # Task names cannot contain dots, so each "." becomes "_".
                {"name": t.replace(".", "_"), "displayName": f"load {t}"}
                for t in list(LINEAGE) + list(DW_LINEAGE)
            ],
        },
    )
    edges = 0
    # Walk both lineage maps: OLTP->warehouse (LINEAGE) and warehouse->warehouse (DW_LINEAGE).
    # Each pair is (target table, column mapping, source database).
    for target, mapping, src_db in [(t, m, "core_banking") for t, m in LINEAGE.items()] + [
        (t, m, "bank_dw") for t, m in DW_LINEAGE.items()
    ]:
        tgt = om.table(fqn(f"bank_dw.{target}"), fields="columns")
        # Group the column mappings by the source table they read from, so one lineage edge is made per source table.
        by_source: dict[str, list] = {}
        for tcol, sources in mapping.items():
            for s in sources:
                # "core.customer.email" -> source table "core.customer".
                st = s.rsplit(".", 1)[0]
                by_source.setdefault(st, []).append((s, tcol))
        for src_table, pairs in by_source.items():
            src = om.table(fqn(f"{src_db}.{src_table}"), fields="columns")
            # cols maps each target column to the list of source columns that feed it (e.g. full_name <- first_name + last_name).
            cols: dict[str, list] = {}
            for s, tcol in pairs:
                cols.setdefault(f"{tgt['fullyQualifiedName']}.{tcol}", []).append(
                    f"{src['fullyQualifiedName']}.{s.rsplit('.', 1)[1]}"
                )
            # PUT one lineage edge: from the source table to the target table, with the pipeline that connects them and per-column detail.
            om.put(
                "/v1/lineage",
                {
                    "edge": {
                        "fromEntity": ref(src, "table"),
                        "toEntity": ref(tgt, "table"),
                        "lineageDetails": {
                            "pipeline": ref(pipe, "pipeline"),
                            "source": "PipelineLineage",
                            "description": f"etl_to_dw.py loads {target}",
                            # One entry per target column: which source columns feed it.
                            "columnsLineage": [
                                {"fromColumns": f, "toColumn": t} for t, f in cols.items()
                            ],
                        },
                    }
                },
            )
            edges += 1
    print(
        f"  pipeline {pipe['fullyQualifiedName']} + {edges} table-level edges with column lineage"
    )


# ---------------------------------------------------------------- products, glossary, contract
# Links from tables to glossary terms (PIPEDA principles), keyed by "database.schema.table".
GLOSSARY_LINKS = {
    "core_banking.core.customer_consent": ["PIPEDAGlossary.Consent"],
    "bank_dw.dw.dim_consent": ["PIPEDAGlossary.Consent"],
    "bank_dw.mart.marketing_campaign_audience": [
        "PIPEDAGlossary.Consent",
        "PIPEDAGlossary.LimitingUseDisclosureRetention",
    ],
    "core_banking.core.customer": ["PIPEDAGlossary.PersonalInformation"],
    "core_banking.core.card": ["PIPEDAGlossary.Safeguards"],
    "core_banking.kyc.identity_document": ["PIPEDAGlossary.Safeguards"],
}


def products(om: OpenMetadata) -> None:
    # Create each data product (a named, owned bundle of assets) and attach its tables.
    for name, display, domain, assets in gm.DATA_PRODUCTS:
        # Convert each asset name to a table reference.
        refs = [ref(om.table(fqn(a), fields=""), "table") for a in assets]
        dp = om.put(
            "/v1/dataProducts",
            {
                "name": name,
                "displayName": display,
                "domains": [domain],
                "description": f"{display} data product ({domain}).",
                "owners": [
                    ref(
                        # Find the owning team: the domain's entry in gm.DOMAINS, field index 3.
                        om.by_name(
                            "teams", gm.DOMAINS[[d[0] for d in gm.DOMAINS].index(domain)][3]
                        ),
                        "team",
                    )
                ],
            },
        )
        try:
            # Attach the asset references to the data product.
            om.put(
                f"/v1/dataProducts/{om.q(dp['fullyQualifiedName'])}/assets/add", {"assets": refs}
            )
        except OMError as e:
            # Report the failure and keep going with the other products.
            print(f"  ! assets for {name}: {e}")
        print(f"  data product {name}: {len(refs)} assets")

    # Attach glossary terms to each table. Existing tags are kept and the new glossary tags are appended.
    for key, terms in GLOSSARY_LINKS.items():
        t = om.table(fqn(key), fields="tags")
        tags = t.get("tags", []) + [
            {"tagFQN": term, "source": "Glossary", "labelType": "Manual", "state": "Confirmed"}
            for term in terms
        ]
        try:
            om.patch(f"/v1/tables/{t['id']}", [{"op": "add", "path": "/tags", "value": tags}])
            print(f"  glossary {key}: {', '.join(terms)}")
        except OMError as e:
            # The server rejects glossary terms that are not yet Approved. Log it and move on.
            print(f"  ! glossary link {key} (terms must be Approved first): {str(e)[:160]}")

    contract(om)


def contract(om: OpenMetadata) -> None:
    # Build a data contract for the marketing audience table: an agreed set of owners, rules, quality checks and terms of use.
    t = om.table(fqn("bank_dw.mart.marketing_campaign_audience"), fields="columns")
    cpo = om.by_name("users", "priya.cpo")
    # Fetch the existing data-quality test cases on this table, to attach them to the contract as quality expectations.
    tests = om.get(
        "/v1/dataQuality/testCases",
        {
            # entityLink is OpenMetadata's selector syntax for "tests on this table".
            "entityLink": f"<#E::table::{t['fullyQualifiedName']}>",
            "limit": 50,
            "includeAllTests": "true",
        },
    ).get("data", [])
    # The contract body. Each "rule" is a JSON Logic expression, a small JSON language for boolean checks evaluated by the server.
    body = {
        "name": "marketing_campaign_audience_pipeda_contract",
        "displayName": "Marketing audience - PIPEDA contract",
        "entity": ref(t, "table"),
        "entityStatus": "Approved",
        "description": "Producer: Data Engineering. Consumer: Retail Marketing. The audience may only contain "
        "customers with current, express MARKETING_EMAIL consent (PIPEDA 4.3) and is retained 90 days (4.5).",
        "owners": [ref(om.by_name("teams", "DataEngineering"), "team")],
        "reviewers": [ref(cpo, "user")],
        "termsOfUse": "Use only for e-mail campaigns covered by the customer's express consent. Do not join with "
        "transaction data or disclose outside Borealis Bank. Honour withdrawals within 10 business days.",
        # The schema is a snapshot of the table's columns (name and data type) for the contract.
        "schema": [{"name": c["name"], "dataType": c["dataType"]} for c in t["columns"]],
        "semantics": [
            {
                # Rule 1: the asset must have an owner (PIPEDA 4.1 accountability).
                "name": "Has an owner",
                "description": "Accountability (4.1): the mart must have an owner.",
                "rule": '{"and":[{"some":[{"var":"owners"},{"!=":[{"var":"fullyQualifiedName"},null]}]}]}',
                "enabled": True,
            },
            {
                # Rule 2: the table must carry the Marketing purpose tag (PIPEDA 4.2 identifying purposes).
                "name": "Purpose identified",
                "description": "Identifying purposes (4.2): tagged PIPEDAPurpose.Marketing.",
                "rule": '{"some":[{"var":"tags"},{"==":[{"var":"tagFQN"},"PIPEDAPurpose.Marketing"]}]}',
                "enabled": True,
            },
            {
                # Rule 3: at least one column must carry a PIPEDA sensitivity tag (PIPEDA 4.7 safeguards).
                "name": "Sensitivity classified",
                "description": "Safeguards (4.7): a PIPEDA sensitivity tag is present.",
                "rule": '{"some":[{"var":"tags"},{"in":["PIPEDA.",{"var":"tagFQN"}]}]}',
                "enabled": True,
            },
        ],
        # Link the existing data-quality tests as the contract's quality expectations.
        "qualityExpectations": [ref(tc, "testCase") for tc in tests],
        "security": {
            "dataClassification": "PIPEDA.DirectIdentifier, Confidential",
            "policies": [
                {"accessPolicy": "PIPEDASafeguardsNeedToKnow", "identities": ["RetailMarketing"]}
            ],
        },
        "sla": {
            # Refresh daily and keep for 90 days.
            "refreshFrequency": {"interval": 1, "unit": "day"},
            "retention": {"period": 90, "unit": "day"},
        },
    }
    # Create the contract the first time; update it on later runs. The contract's FQN is the table FQN plus the contract name.
    existing = om.by_name("dataContracts", f"{t['fullyQualifiedName']}.dataContract_{body['name']}")
    c = om.put("/v1/dataContracts", body) if existing else om.post("/v1/dataContracts", body)
    print(f"  data contract {c['name']} with {len(tests)} quality expectations, 3 semantics rules")


def main() -> None:
    # The first command-line argument picks the step. Default is "metadata".
    step = sys.argv[1] if len(sys.argv) > 1 else "metadata"
    om = OpenMetadata.login()
    # Dispatch table: look up the function for this step name and call it with the client.
    # An unknown step name raises KeyError.
    {"metadata": table_metadata, "lineage": lineage, "products": products, "contract": contract}[
        step
    ](om)


if __name__ == "__main__":
    main()
