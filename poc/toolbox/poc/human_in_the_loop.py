"""Exercise OpenMetadata's governance workflows as the POC personas.

    python -m poc.human_in_the_loop glossary   # CPO approves PIPEDA glossary terms (GlossaryTermApprovalWorkflow)
    python -m poc.human_in_the_loop feedback   # steward reports false positives -> CPO approves (RecognizerFeedbackReviewWorkflow)
    python -m poc.human_in_the_loop access     # policy tests: what can Marketing / AML / CPO actually see?

These calls stand in for clicks in the UI. They are scripted so the POC is
reproducible; in production each decision is a person's judgement, and the
task history in OpenMetadata is the audit trail (PIPEDA 4.1, 4.10).
"""

from __future__ import annotations

import json
import sys
import time

from poc import config
from poc import governance_model as gm
from poc.bootstrap_governance import PERSONA_PASSWORD  # local test accounts
from poc.om_client import OMError, OpenMetadata

# Path of the JSON file that records every decision and test result, used as audit evidence.
AUDIT = config.RESULTS_DIR / "workflow_audit.json"


def as_user(name: str) -> OpenMetadata:
    # Log in as a persona (e.g. "priya.cpo") so the actions run with that user's permissions.
    return OpenMetadata.login(f"{name}@borealis.example", PERSONA_PASSWORD)


def _audit(section: str, rows: list) -> None:
    # Load the existing audit file (if any), replace one section, and write it back.
    # Other sections are preserved, so each step can be run on its own.
    data = json.loads(AUDIT.read_text()) if AUDIT.exists() else {}
    data[section] = rows
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT.write_text(json.dumps(data, indent=2))


def _open_tasks(om: OpenMetadata, task_type: str, wait: int = 60) -> list[dict]:
    # Poll the user's assigned tasks until one of the given type appears or `wait` seconds pass.
    # Workflows create their tasks asynchronously, so the task may not exist yet on the first check.
    deadline = time.time() + wait
    while True:
        tasks = [
            t
            for t in om.get("/v1/tasks/assigned", {"limit": 100, "status": "Open"}).get("data", [])
            if t.get("type") == task_type and t.get("status") == "Open"
        ]
        # Return when tasks are found, or when time is up (even if the list is empty).
        if tasks or time.time() > deadline:
            return tasks
        time.sleep(3)


def glossary() -> None:
    # Act as the Chief Privacy Officer: approve each pending glossary-term approval task.
    cpo = as_user("priya.cpo")
    rows = []
    for t in _open_tasks(cpo, "RequestApproval"):
        # The fully qualified name of the glossary term the task is about.
        term = t["about"]["fullyQualifiedName"]
        # Resolve the task as "Approved" with a comment; the comment is kept as the audit record.
        r = cpo.post(
            f"/v1/tasks/{t['id']}/resolve",
            {
                "resolutionType": "Approved",
                "comment": "Reviewed against PIPEDA Schedule 1 - approved by CPO.",
            },
        )
        rows.append(
            {
                "task": t.get("name"),
                "term": term,
                "resolution": "Approved",
                "status": r.get("status"),
            }
        )
    # Pause briefly so the approvals can propagate before the status is read back.
    time.sleep(5)
    admin = OpenMetadata.login()
    # Dict comprehension: map each term's FQN to its entity status (e.g. Approved, In Review).
    statuses = {
        g["fullyQualifiedName"]: g.get("entityStatus")
        for g in admin.list_all(
            "glossaryTerms", {"glossary": admin.by_name("glossaries", gm.GLOSSARY["name"])["id"]}
        )
    }
    # sorted(set(...)) gives the distinct statuses, e.g. ['Approved'] when every term passed.
    print(
        f"  CPO resolved {len(rows)} approval tasks; term status: {sorted(set(statuses.values()))}"
    )
    _audit("glossary_approval", {"tasks": rows, "term_status": statuses})


# Scripted false-positive reports from the data steward. Each tuple is the feedback to submit.
FALSE_POSITIVES = [
    # (table FQN, column, tag, feedback type, reason, comment, suggested tag)
    (
        f"{config.OLTP_SERVICE}.core_banking.core.branch",
        "city",
        "PIPEDA.DirectIdentifier",
        "FALSE_POSITIVE",
        "PUBLIC_INFORMATION",
        "Branch cities are public business addresses, not customer PI.",
        "PIPEDA.NonPersonal",
    ),
    (
        f"{config.OLAP_SERVICE}.bank_dw.dw.dim_branch",
        "city",
        "PIPEDA.DirectIdentifier",
        "FALSE_POSITIVE",
        "PUBLIC_INFORMATION",
        "Branch dimension: public branch locations.",
        "PIPEDA.NonPersonal",
    ),
    (
        f"{config.OLTP_SERVICE}.core_banking.core.customer",
        "city",
        "PIPEDA.DirectIdentifier",
        "INCORRECT_CLASSIFICATION",
        "OTHER",
        "Customer city alone is a quasi-identifier, not a direct identifier.",
        "PIPEDA.QuasiIdentifier",
    ),
]


def feedback() -> None:
    # Step 1: the steward submits feedback that a tag is wrong, for each scripted case.
    steward = as_user("dan.steward")
    submitted = []
    for table, col, tag, ftype, reason, comment, suggested in FALSE_POSITIVES:
        body = {
            # entityLink selects a single column of a table, e.g. <#E::table::FQN::columns::city>.
            "entityLink": f"<#E::table::{table}::columns::{col}>",
            "tagFQN": tag,
            "feedbackType": ftype,
            "userReason": reason,
            "userComments": comment,
            "suggestedTag": suggested,
        }
        try:
            fb = steward.post(f"/v1/tags/name/{steward.q(tag)}/feedback", body)
            submitted.append(
                {"column": f"{table}.{col}", "feedbackId": fb.get("id"), "status": fb.get("status")}
            )
            # table.split('.', 1)[1] drops the service prefix so the printed name is short.
            print(f"  steward feedback on {table.split('.', 1)[1]}.{col}: {ftype}")
        except OMError as e:
            # One bad submission should not stop the others, so report it and continue.
            print(f"  ! feedback {table}.{col}: {str(e)[:200]}")

    # Step 2: the CPO approves the recognizer-feedback tasks the steward's submissions created.
    cpo = as_user("priya.cpo")
    resolved = []
    for t in _open_tasks(cpo, "RecognizerFeedbackApproval"):
        r = cpo.post(
            f"/v1/tasks/{t['id']}/resolve",
            {
                "resolutionType": "Approved",
                "comment": "Agree - add recognizer exception for this column.",
            },
        )
        resolved.append(
            {
                "task": t.get("name"),
                # (x or {}) guards against a missing "about" field, so .get does not fail on None.
                "about": (t.get("about") or {}).get("fullyQualifiedName"),
                "status": r.get("status"),
            }
        )
    print(f"  CPO approved {len(resolved)} recognizer-feedback tasks")
    time.sleep(5)
    # Step 3: read the results back as admin to confirm the change took effect.
    admin = OpenMetadata.login()
    after = []
    for table, col, tag, *_ in FALSE_POSITIVES:
        t = admin.table(table, fields="columns,tags")
        # next(...) returns the first column whose name matches; StopIteration if none does.
        c = next(c for c in t["columns"] if c["name"] == col)
        tags = [x["tagFQN"] for x in c.get("tags", [])]
        tagent = admin.by_name("tags", tag, "recognizers")
        # Count the exception entries (columns the recognizer has been told to ignore) across all recognizers on this tag.
        exceptions = sum(len(r.get("exceptionList") or []) for r in tagent.get("recognizers") or [])
        after.append(
            {
                "column": f"{table}.{col}",
                "tags_after": tags,
                "recognizer_exceptions_on_tag": exceptions,
            }
        )
        print(
            f"  {table.split('.', 1)[1]}.{col}: tags now {tags}; exceptions on {tag}: {exceptions}"
        )
    _audit("recognizer_feedback", {"submitted": submitted, "resolved": resolved, "after": after})


# Read-access checks: which persona can see sample data on which table.
ACCESS_TESTS = [
    ("maya.marketing", "core_banking.core.customer", "sampleData"),
    ("maya.marketing", "bank_dw.mart.marketing_campaign_audience", "sampleData"),
    ("maya.marketing", "bank_dw.mart.monthly_branch_activity", "sampleData"),
    ("femi.aml", "core_banking.core.customer", "sampleData"),
    ("priya.cpo", "core_banking.core.customer", "sampleData"),
]


def access() -> None:
    # Imported here rather than at the top of the file, to avoid a circular import between the two modules.
    from poc.post_ingestion import fqn

    admin = OpenMetadata.login()
    rows = []
    # Part 1: sample-data read access for each persona. Record the HTTP status and how many values came back masked.
    for user, table, what in ACCESS_TESTS:
        om = as_user(user)
        t = admin.table(fqn(table), fields="")
        # Call the endpoint directly with the persona's session so the server applies that user's policy.
        r = om.s.get(f"{om.api}/v1/tables/{t['id']}/{what}")
        masked = None
        if r.status_code == 200:
            sd = r.json().get("sampleData") or {}
            rows_ = sd.get("rows") or []
            # Count "********" mask markers across the first five rows. None when there are no rows to check.
            masked = sum(1 for row in rows_[:5] for v in row if v == "********") if rows_ else None
        rows.append(
            {
                "user": user,
                "table": table,
                "operation": f"View {what}",
                "http": r.status_code,
                "masked_values_in_first_5_rows": masked,
            }
        )
        print(
            f"  {user:<15} {what:<10} {table:<42} -> HTTP {r.status_code}"
            # Only append the mask count to the line when it was measured.
            + (f" (masked cells in first 5 rows: {masked})" if masked is not None else "")
        )

    # Tag integrity (PIPEDAClassificationIntegrity). Two edits by the marketing analyst on core.customer:
    #   (a) add a purpose tag while keeping PIPEDA.HighRisk  -> expected 403
    #   (b) remove PIPEDA.HighRisk itself                     -> observed 200: the deny rule's matchAnyTag()
    #       is evaluated on the entity AFTER the change, so a tag-conditioned rule cannot protect its own tag.
    # Part 2: try to change tags as the marketing analyst and see whether the server blocks the change.
    om = as_user("maya.marketing")
    t = admin.table(fqn("core_banking.core.customer"), fields="tags")
    original = t["tags"]  # saved so the tags can be restored at the end
    # Content type for a JSON Patch body (RFC 6902).
    hdr = {"Content-Type": "application/json-patch+json"}
    edits = [
        (
            "Add tag, keep PIPEDA.HighRisk",
            # Keep every existing tag and append one purpose tag.
            original
            + [
                {
                    "tagFQN": "PIPEDAPurpose.Marketing",
                    "source": "Classification",
                    "labelType": "Manual",
                    "state": "Confirmed",
                }
            ],
        ),
        (
            "Remove PIPEDA.HighRisk tag",
            # Keep every tag except the PIPEDA ones, which removes PIPEDA.HighRisk.
            [x for x in original if not x["tagFQN"].startswith("PIPEDA.")],
        ),
    ]
    for label, value in edits:
        # Send the change as the marketing analyst and record the HTTP response.
        r = om.s.patch(
            f"{om.api}/v1/tables/{t['id']}",
            json=[{"op": "add", "path": "/tags", "value": value}],
            headers=hdr,
        )
        # Read the tags back as admin, to see the real state after the attempt.
        after = [
            x["tagFQN"]
            for x in admin.table(fqn("core_banking.core.customer"), fields="tags")["tags"]
        ]
        rows.append(
            {
                "user": "maya.marketing",
                "table": "core_banking.core.customer",
                "operation": label,
                "http": r.status_code,
                "PIPEDA.HighRisk_present_after": "PIPEDA.HighRisk" in after,
            }
        )
        print(
            f"  maya.marketing  {label:<34} on core.customer -> HTTP {r.status_code}; "
            f"HighRisk still present: {'PIPEDA.HighRisk' in after}"
        )
    # Restore the original tags as admin, so the test leaves the catalogue unchanged.
    admin.patch(
        f"/v1/tables/{t['id']}", [{"op": "add", "path": "/tags", "value": original}]
    )  # restore
    _audit("access_control_tests", rows)


def main() -> None:
    # Choose which scripted step to run; "glossary" is the default.
    step = sys.argv[1] if len(sys.argv) > 1 else "glossary"
    {"glossary": glossary, "feedback": feedback, "access": access}[step]()


if __name__ == "__main__":
    main()
