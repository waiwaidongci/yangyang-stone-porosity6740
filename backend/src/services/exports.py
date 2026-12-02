import csv
import io

from src.database import pool
from src.domain.contract import PRIMARY_OUTPUT, RESOURCE
from src.enums import Verdict
from src.errors import Problem
from src.models import reviews, runs
from src.services import withdrawals as withdrawal_service


def publication(run_id):
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        review = reviews.retrieve(conn, run_id)
        if review is None or review["verdict"] != Verdict.APPROVE:
            raise Problem(409, "release_not_approved", "Publication requires reviewer approval.")
        # Converge the withdrawal disposition on read as well, so a release can
        # never be served from a stale state after a concurrent withdrawal.
        state, _changed = withdrawal_service.adjudicate_run_conn(conn, run_id)
        withdrawn_ids = withdrawal_service.withdrawn_ids_for_dataset(conn, run["dataset_id"])

    disposition = withdrawal_service._state_payload(state)
    if disposition["release_status"] == "halted":
        raise Problem(
            409, "release_halted_by_withdrawal",
            "Issuance is stopped because withdrawn slices affected this model.",
        )

    artifact = dict(run["report"]["artifact"])
    artifact["records"] = [
        row for row in artifact["records"]
        if str(row.get("id")) not in withdrawn_ids
    ]
    release = {
        "release_id": run_id,
        "resource": RESOURCE,
        "dataset_id": run["dataset_id"],
        "dataset_sha256": run["report"]["dataset_sha256"],
        # The signed original handoff (original error + conclusion) is preserved
        # verbatim; withdrawal reassessment is reported separately below.
        "handoff": run["report"]["handoff"],
        "diagnostics": run["report"]["diagnostics"],
        "artifact": artifact,
        "review": review,
        "release_status": disposition["release_status"],
        "withdrawal": (
            None if disposition["scope"] == "unaffected" else {
                "scope": disposition["scope"],
                "continues": disposition["release_status"] == "continued",
                "reason_code": disposition["reason_code"],
                "original_holdout_mae": disposition["original_mae"],
                "recomputed_holdout_mae": disposition["recomputed_mae"],
                "remaining_holdout": disposition["remaining_holdout"],
                "threshold": disposition["threshold"],
                "eligible": disposition["eligible"],
                "removed_slice_ids": disposition["removed_ids"],
            }
        ),
    }
    return release


def render_csv(release):
    artifact = release["artifact"]
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=artifact["columns"])
    writer.writeheader()
    for row in artifact["records"]:
        # Untrusted sample IDs and categories must not become spreadsheet formulas.
        safe = {
            key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
            for key, value in row.items()
        }
        writer.writerow(safe)
    return buffer.getvalue()


def artifact_slice(run_id, mode, limit, offset):
    """Read a release's lineage and matching rows in their published order."""
    release = publication(run_id)
    artifact = release["artifact"]
    rows = artifact["records"]
    if mode == "review":
        rows = [row for row in rows if row["review"]]
    elif mode == "routine":
        rows = [row for row in rows if not row["review"]]
    return release, artifact["columns"], rows, rows[offset:offset + limit]


def view_metadata(release, total, offset):
    return {"run_id": release["release_id"], "dataset_sha256": release["dataset_sha256"],
            "action": release["handoff"]["action"], "total": total, "offset": offset,
            "release_status": release.get("release_status", "active")}


def workflow_view(run_id, mode, limit, offset, selecting):
    """Expose an approved prediction as a bounded worklist for the receiving shift."""
    release, _, rows, page = artifact_slice(run_id, mode, limit, offset)
    all_records = release["artifact"]["records"]
    if selecting and selecting != PRIMARY_OUTPUT:
        raise Problem(422, "invalid_work_plan_field", "Use this workflow's primary result for work planning.")
    def work(row):
        return {"id": row["id"], "estimate": row[PRIMARY_OUTPUT],
                "disposition": "inspect" if row["review"] else "routine"}
    inspect = sum(bool(row["review"]) for row in all_records)
    return {**view_metadata(release, len(rows), offset), "estimate_field": PRIMARY_OUTPUT,
            "inspect_total": inspect, "routine_total": len(all_records) - inspect,
            "withdrawal": release.get("withdrawal"),
            "items": [work(row) for row in page]}
