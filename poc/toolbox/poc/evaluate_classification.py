"""Measure OpenMetadata auto-classification against the synthetic ground truth.

Usage:  python -m poc.evaluate_classification <run-label>

Writes results/classification_<label>.json (per-column detail) and prints
precision / recall / F1 for:
  * the out-of-the-box PII classification (PII.Sensitive / PII.NonSensitive)
  * the Canada-tuned PIPEDA classification (HighRisk + DirectIdentifier)
"""

from __future__ import annotations

import json
import sys
from collections import Counter

from poc import config, ground_truth
from poc.om_client import OpenMetadata

# Only these two database services are evaluated. Map each service name to its schema name.
SERVICES = {config.OLTP_SERVICE: "core_banking", config.OLAP_SERVICE: "bank_dw"}
# The ground-truth labels are single letters. This maps each one to the PIPEDA tag name it should carry.
# None means "non-personal, should have no PIPEDA tag".
LABEL_TO_PIPEDA = {
    "H": "HighRisk",
    "D": "DirectIdentifier",
    "Q": "QuasiIdentifier",
    "F": "Financial",
    "N": None,
}


def snapshot(om: OpenMetadata) -> list[dict]:
    # Load the ground-truth label for every column, keyed by (database, schema, table, column).
    truth = ground_truth.labels()
    rows = []
    # Pull every table with its columns and tags in one paged call.
    for t in om.list_all("tables", {"fields": "columns,tags"}):
        # FQN format is service.database.schema.table. maxsplit=3 keeps any dots left in the table name together.
        svc, db, schema, table = t["fullyQualifiedName"].split(".", 3)
        # Skip tables from services outside this POC.
        if svc not in SERVICES:
            continue
        for c in t["columns"]:
            tags = c.get("tags", [])
            # One row per column: where it lives, its true label ("?" if unknown), and the tags OpenMetadata assigned.
            rows.append(
                {
                    "database": db,
                    "schema": schema,
                    "table": table,
                    "column": c["name"],
                    "truth": truth.get((db, schema, table, c["name"]), "?"),
                    "tags": [
                        {
                            "tagFQN": x["tagFQN"],
                            "labelType": x.get(
                                "labelType"
                            ),  # how the tag was applied (automated, manual, ...)
                            "state": x.get("state"),  # Suggested or Confirmed
                            "reason": (x.get("reason") or "")[
                                :300
                            ],  # trimmed so the output file stays small
                        }
                        for x in tags
                    ],
                }
            )
    return rows


def _metrics(rows: list[dict], predicted) -> dict:
    # Confusion-matrix counts. `predicted` is a function: it takes a row and returns True if the tool flagged it.
    tp = fp = fn = tn = 0
    errors = {"false_positives": [], "false_negatives": []}
    for r in rows:
        # Skip columns with no ground-truth label.
        if r["truth"] == "?":
            continue
        actual, pred = ground_truth.is_positive(r["truth"]), predicted(r)
        name = f"{r['database']}.{r['schema']}.{r['table']}.{r['column']}"
        # Sort each column into true positive / false positive / false negative / true negative.
        if actual and pred:
            tp += 1
        elif pred:
            fp += 1
            errors["false_positives"].append(name)
        elif actual:
            fn += 1
            errors["false_negatives"].append(name)
        else:
            tn += 1
    # Precision = share of flagged columns that are truly sensitive. Recall = share of sensitive columns that were flagged.
    # The `if ... else 0.0` guards avoid dividing by zero.
    p = tp / (tp + fp) if tp + fp else 0.0
    rcl = tp / (tp + fn) if tp + fn else 0.0
    # F1 is the harmonic mean of precision and recall, one number that balances the two.
    f1 = 2 * p * rcl / (p + rcl) if p + rcl else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(p, 3),
        "recall": round(rcl, 3),
        "f1": round(f1, 3),
        **errors,  # merge the error lists into the result dict
    }


def _has(r: dict, prefix: str) -> bool:
    # True if any tag on this column starts with the prefix, e.g. "PII.Sensitive" or "PIPEDA.HighRisk".
    return any(t["tagFQN"].startswith(prefix) for t in r["tags"])


def _exact_class_match(r: dict) -> bool:
    expected = LABEL_TO_PIPEDA[r["truth"]]
    # Non-personal column: correct if it has no PIPEDA tag, or only the explicit NonPersonal tag.
    if expected is None:
        return not _has(r, "PIPEDA.") or _has(r, "PIPEDA.NonPersonal")
    # Otherwise the column must carry the exact expected PIPEDA class.
    return _has(r, f"PIPEDA.{expected}")


def evaluate(rows: list[dict]) -> dict:
    res = {
        "columns_total": len(rows),
        "truth_distribution": dict(Counter(r["truth"] for r in rows)),  # how many columns per label
        # Metrics for the built-in PII tag: a column counts as flagged if it has PII.Sensitive.
        "ootb_pii_sensitive": _metrics(rows, lambda r: _has(r, "PII.Sensitive")),
        # Metrics for the Canada-specific tags: flagged if HighRisk or DirectIdentifier.
        "pipeda_tuned_highrisk_or_direct": _metrics(
            rows, lambda r: _has(r, "PIPEDA.HighRisk") or _has(r, "PIPEDA.DirectIdentifier")
        ),
    }
    # exact-class agreement for the 5-level PIPEDA scheme
    # Share of labelled columns whose PIPEDA tag exactly matches the truth. max(1, ...) prevents division by zero.
    agree = sum(1 for r in rows if r["truth"] != "?" and _exact_class_match(r))
    res["pipeda_exact_class_accuracy"] = round(
        agree / max(1, sum(1 for r in rows if r["truth"] != "?")), 3
    )
    # Recall on the most sensitive class (H), shown as "caught/total" for each tool.
    res["high_risk_recall"] = {
        "ootb_pii_sensitive": _recall_of(rows, "H", lambda r: _has(r, "PII.Sensitive")),
        "pipeda_highrisk": _recall_of(rows, "H", lambda r: _has(r, "PIPEDA.HighRisk")),
    }
    return res


def _recall_of(rows, label, pred) -> str:
    # Keep only the columns with this label, then count how many the predicate flagged.
    subset = [r for r in rows if r["truth"] == label]
    return f"{sum(1 for r in subset if pred(r))}/{len(subset)}"


def main() -> None:
    # Optional run label from the command line (e.g. "baseline"), used in the output file name. Defaults to "run".
    label = sys.argv[1] if len(sys.argv) > 1 else "run"
    om = OpenMetadata.login()
    rows = snapshot(om)
    res = evaluate(rows)
    # Write the summary and per-column detail to results/classification_<label>.json.
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (config.RESULTS_DIR / f"classification_{label}.json").write_text(
        json.dumps({"summary": res, "columns": rows}, indent=2)
    )
    # Print precision, recall and F1 for the two tag schemes. :<34 left-aligns the name in 34 characters; .3f means 3 decimals.
    for k in ("ootb_pii_sensitive", "pipeda_tuned_highrisk_or_direct"):
        m = res[k]
        print(
            f"[{label}] {k:<34} P={m['precision']:.3f} R={m['recall']:.3f} F1={m['f1']:.3f} "
            f"(tp={m['tp']} fp={m['fp']} fn={m['fn']})"
        )
    print(
        f"[{label}] high-risk recall: {res['high_risk_recall']}  PIPEDA exact-class acc: "
        f"{res['pipeda_exact_class_accuracy']}"
    )


if __name__ == "__main__":
    main()
