import hashlib
import json

from src.database import pool
from src.domain.contract import MIN_ROWS, normalize
from src.errors import Problem
from src.models import audit, datasets
from src.services import withdrawals as withdrawal_service


def prepare(data):
    try:
        rows = normalize([row.model_dump() for row in data.rows])
    except ValueError as error:
        raise Problem(422, "invalid_observations", str(error)) from None
    if len(rows) < MIN_ROWS:
        raise Problem(422, "insufficient_rows", f"This project requires at least {MIN_ROWS} observations.")
    checksum = hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(),
    ).hexdigest()
    return rows, checksum


def ingest(data, actor_id):
    rows, checksum = prepare(data)
    with pool.connection() as conn:
        item, created = datasets.insert(conn, data.name, checksum, rows, actor_id)
        if item["checksum"] != checksum:
            raise Problem(409, "dataset_name_conflict", "That name already identifies different observations.")
        if created:
            audit.record(conn, actor_id, "dataset.ingested", item["id"], {"rows": len(rows), "checksum": checksum})
    return item


def _visible_rows(conn, record):
    blocked = withdrawal_service.withdrawn_ids_for_dataset(conn, record["id"])
    rows = record["rows"]
    visible = [row for row in rows if str(row.get("id")) not in blocked]
    return visible, blocked


def detail(dataset_id):
    with pool.connection() as conn:
        record = datasets.retrieve(conn, dataset_id)
        if record is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        visible, blocked = _visible_rows(conn, record)
    return {
        **record,
        "preview": visible[:5],
        "visible_row_count": len(visible),
        "withdrawn_row_count": len(blocked & {str(row["id"]) for row in record["rows"]}),
    }


def observations_page(dataset_id, limit, offset):
    with pool.connection() as conn:
        record = datasets.retrieve(conn, dataset_id)
        if record is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        visible, blocked = _visible_rows(conn, record)
    return {
        "dataset_id": str(dataset_id),
        "total": len(visible),
        "withdrawn_total": len(blocked & {str(row["id"]) for row in record["rows"]}),
        "limit": limit,
        "offset": offset,
        "items": visible[offset:offset + limit],
    }


def list_batches(limit, offset):
    with pool.connection() as conn:
        return datasets.latest(conn, limit, offset)
