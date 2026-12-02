import copy

from src.cache import wake_worker
from src.database import pool
from src.errors import Problem
from src.models import audit, datasets, runs, withdrawals as withdrawal_model
from src.services import withdrawals as withdrawal_service


def submit(data, actor_id, key):
    with pool.connection() as conn:
        if datasets.retrieve(conn, data.dataset_id) is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        run, created = runs.enqueue(conn, data, actor_id, key)
        if run["dataset_id"] != data.dataset_id or run["parameters"] != data.parameters.model_dump():
            raise Problem(409, "request_key_conflict", "Use a different idempotency key for this run.")
        if created:
            audit.record(conn, actor_id, "run.queued", run["id"], {"dataset_id": str(data.dataset_id)})
    if created:
        wake_worker()
    return run


def detail(run_id):
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        withdrawn_ids = withdrawal_service.withdrawn_ids_for_dataset(conn, run["dataset_id"])
        disposition = withdrawal_model.get_run_state(conn, run_id)

    result = dict(run)
    # Original metrics and handoff conclusion stay untouched (signed orders must
    # still read them back); only observation-level readings are suppressed.
    if result.get("report") is not None and withdrawn_ids:
        report = copy.deepcopy(result["report"])
        artifact = report.get("artifact") or {}
        artifact["records"] = [
            record for record in artifact.get("records", [])
            if str(record.get("id")) not in withdrawn_ids
        ]
        report["artifact"] = artifact
        result["report"] = report
    result["withdrawal"] = (
        withdrawal_service._state_payload(disposition) if disposition is not None else None
    )
    return result


def list_runs(state, limit, offset):
    with pool.connection() as conn:
        return runs.latest(conn, state.value if state else None, limit, offset)
