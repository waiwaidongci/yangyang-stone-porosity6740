"""SQL access for parent-stone withdrawals and run disposition states."""
from uuid import uuid4

from psycopg.types.json import Jsonb


def insert_withdrawal(conn, *, withdrawal_id, parent_stone, reason, key, request_hash, payload, actor_id):
    return conn.execute(
        """INSERT INTO withdrawals
               (id, parent_stone, reason, idempotency_key, request_hash, payload, requested_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (requested_by, idempotency_key) DO NOTHING
           RETURNING *""",
        (withdrawal_id, parent_stone, reason, key, request_hash, Jsonb(payload), actor_id),
    ).fetchone()


def get_withdrawal_by_key(conn, actor_id, key):
    return conn.execute(
        "SELECT * FROM withdrawals WHERE requested_by=%s AND idempotency_key=%s",
        (actor_id, key),
    ).fetchone()


def get_withdrawal_by_hash(conn, actor_id, request_hash):
    return conn.execute(
        """SELECT * FROM withdrawals WHERE requested_by=%s AND request_hash=%s
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (actor_id, request_hash),
    ).fetchone()


def get_withdrawal(conn, withdrawal_id):
    return conn.execute("SELECT * FROM withdrawals WHERE id=%s", (withdrawal_id,)).fetchone()


def list_withdrawals(conn, parent_stone, limit, offset):
    if parent_stone:
        return conn.execute(
            """SELECT w.*, u.username AS requested_by_name
               FROM withdrawals w LEFT JOIN users u ON u.id=w.requested_by
               WHERE w.parent_stone=%s
               ORDER BY w.created_at DESC, w.id DESC LIMIT %s OFFSET %s""",
            (parent_stone, limit, offset),
        ).fetchall()
    return conn.execute(
        """SELECT w.*, u.username AS requested_by_name
           FROM withdrawals w LEFT JOIN users u ON u.id=w.requested_by
           ORDER BY w.created_at DESC, w.id DESC LIMIT %s OFFSET %s""",
        (limit, offset),
    ).fetchall()


def list_parent_stones(conn):
    return conn.execute(
        """SELECT parent_stone, count(*) AS slice_groups,
                  count(*) FILTER (WHERE EXISTS (
                      SELECT 1 FROM withdrawals w WHERE w.parent_stone=p.parent_stone)) AS withdrawals
           FROM parent_stone_slices p
           GROUP BY parent_stone ORDER BY parent_stone"""
    ).fetchall()


def upsert_slice_registry(conn, parent_stone, slice_key, current_id, former_ids, actor_id):
    conn.execute(
        """INSERT INTO parent_stone_slices
               (parent_stone, slice_key, current_id, former_ids, registered_by, updated_at)
           VALUES (%s, %s, %s, %s, %s, now())
           ON CONFLICT (parent_stone, slice_key) DO UPDATE SET
               current_id = COALESCE(EXCLUDED.current_id, parent_stone_slices.current_id),
               former_ids = COALESCE((
                   SELECT jsonb_agg(DISTINCT value)
                   FROM jsonb_array_elements(parent_stone_slices.former_ids || EXCLUDED.former_ids) AS value
               ), '[]'::jsonb),
               updated_at = now()""",
        (parent_stone, slice_key, current_id, Jsonb(former_ids), actor_id),
    )


def list_registry_groups(conn, parent_stone):
    return conn.execute(
        "SELECT * FROM parent_stone_slices WHERE parent_stone=%s ORDER BY slice_key",
        (parent_stone,),
    ).fetchall()


def add_withdrawn_observation(conn, *, withdrawal_id, dataset_id, observation_id,
                             parent_stone, slice_key, matched_via):
    conn.execute(
        """INSERT INTO withdrawn_observations
               (dataset_id, observation_id, parent_stone, slice_key, matched_via, first_withdrawal_id)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (dataset_id, observation_id) DO NOTHING""",
        (dataset_id, observation_id, parent_stone, slice_key, matched_via, withdrawal_id),
    )
    conn.execute(
        """INSERT INTO withdrawal_members
               (withdrawal_id, dataset_id, observation_id, parent_stone, slice_key, matched_via, resolved)
           VALUES (%s, %s, %s, %s, %s, %s, true)
           ON CONFLICT (withdrawal_id, dataset_id, observation_id) DO NOTHING""",
        (withdrawal_id, dataset_id, observation_id, parent_stone, slice_key, matched_via),
    )


def add_unresolved_member(conn, *, withdrawal_id, observation_id, parent_stone, slice_key, matched_via):
    conn.execute(
        """INSERT INTO withdrawal_members
               (withdrawal_id, dataset_id, observation_id, parent_stone, slice_key, matched_via, resolved)
           VALUES (%s, NULL, %s, %s, %s, %s, false)
           ON CONFLICT (withdrawal_id, dataset_id, observation_id) DO NOTHING""",
        (withdrawal_id, observation_id, parent_stone, slice_key, matched_via),
    )


def withdrawn_ids_for_dataset(conn, dataset_id) -> set[str]:
    rows = conn.execute(
        "SELECT observation_id FROM withdrawn_observations WHERE dataset_id=%s", (dataset_id,),
    ).fetchall()
    return {row["observation_id"] for row in rows}


def withdrawn_rows_for_datasets(conn, dataset_ids):
    if not dataset_ids:
        return []
    return conn.execute(
        "SELECT dataset_id, observation_id, parent_stone, slice_key, matched_via, first_withdrawal_id "
        "FROM withdrawn_observations WHERE dataset_id = ANY(%s) ORDER BY withdrawn_at, observation_id",
        (list(dataset_ids),),
    ).fetchall()


def affected_run_ids(conn, dataset_ids):
    if not dataset_ids:
        return []
    rows = conn.execute(
        "SELECT id FROM runs WHERE dataset_id = ANY(%s) ORDER BY id FOR UPDATE",
        (list(dataset_ids),),
    ).fetchall()
    return [row["id"] for row in rows]


def get_run_state(conn, run_id):
    return conn.execute("SELECT * FROM run_withdrawal_states WHERE run_id=%s", (run_id,)).fetchone()


def upsert_run_state(conn, run_id, withdrawal_id, disposition):
    previous = get_run_state(conn, run_id)
    conn.execute(
        """INSERT INTO run_withdrawal_states
               (run_id, withdrawal_id, scope, release_status, reason_code, threshold,
                original_mae, remaining_holdout, recomputed_mae, eligible, removed_ids, detail,
                adjudicated_at, updated_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), now())
           ON CONFLICT (run_id) DO UPDATE SET
               withdrawal_id=EXCLUDED.withdrawal_id,
               scope=EXCLUDED.scope,
               release_status=EXCLUDED.release_status,
               reason_code=EXCLUDED.reason_code,
               threshold=EXCLUDED.threshold,
               original_mae=EXCLUDED.original_mae,
               remaining_holdout=EXCLUDED.remaining_holdout,
               recomputed_mae=EXCLUDED.recomputed_mae,
               eligible=EXCLUDED.eligible,
               removed_ids=EXCLUDED.removed_ids,
               detail=EXCLUDED.detail,
               adjudicated_at=now(),
               updated_at=now()""",
        (
            run_id, withdrawal_id, disposition["scope"], disposition["release_status"],
            disposition["reason_code"], disposition["threshold"], disposition["original_mae"],
            disposition["remaining_holdout"], disposition["recomputed_mae"], disposition["eligible"],
            Jsonb(disposition.get("removed_ids", [])),
            Jsonb({k: v for k, v in disposition.items() if k not in (
                "scope", "release_status", "reason_code", "threshold", "original_mae",
                "remaining_holdout", "recomputed_mae", "eligible", "removed_ids")}),
        ),
    )
    current = get_run_state(conn, run_id)
    changed = previous is None or any(
        previous[key] != current[key]
        for key in ("scope", "release_status", "reason_code", "remaining_holdout",
                    "recomputed_mae", "eligible")
    )
    return current, changed


def states_for_withdrawal(conn, withdrawal_id):
    return conn.execute(
        "SELECT * FROM run_withdrawal_states WHERE withdrawal_id=%s ORDER BY run_id",
        (withdrawal_id,),
    ).fetchall()


def members_for_withdrawal(conn, withdrawal_id):
    return conn.execute(
        "SELECT * FROM withdrawal_members WHERE withdrawal_id=%s ORDER BY observation_id",
        (withdrawal_id,),
    ).fetchall()
