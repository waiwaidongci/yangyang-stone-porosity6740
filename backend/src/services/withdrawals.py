"""Parent-stone withdrawal workflow: confirmation, identity resolution, re-adjudication.

Concurrency model
-----------------
* Withdrawal confirmation runs in one transaction holding a per-parent-stone
  advisory lock and row-locking every affected run (ordered by id).
* Run finalization (worker) and release reads converge on the same pure
  ``classify_run`` rule and upsert ``run_withdrawal_states`` idempotently.
* A withdrawal committed before a late result is finalized is therefore always
  observed by the finish hook / publication path; late results can never resurrect
  withdrawn readings through any read API.
"""
from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from src.database import pool
from src.domain import withdrawal as wd_domain
from src.errors import Problem
from src.models import audit, datasets, runs, withdrawals as wmodel


def json_safe(value):
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(v) for v in value]
    if isinstance(value, (UUID, datetime)):
        return str(value) if isinstance(value, UUID) else value.isoformat()
    if hasattr(value, "isoformat") and not isinstance(value, (str, bytes)):
        return value.isoformat()
    return value


def state_payload(state) -> dict:
    if state is None:
        return {
            "scope": "unaffected", "release_status": "active",
            "reason_code": "no_withdrawal_record", "threshold": wd_domain.THRESHOLD,
            "original_mae": None, "remaining_holdout": None, "recomputed_mae": None,
            "eligible": None, "removed_ids": [],
        }
    return json_safe({
        "run_id": state.get("run_id"),
        "withdrawal_id": str(state["withdrawal_id"]) if state.get("withdrawal_id") else None,
        "scope": state["scope"],
        "release_status": state["release_status"],
        "reason_code": state["reason_code"],
        "threshold": float(state["threshold"]),
        "original_mae": float(state["original_mae"]) if state.get("original_mae") is not None else None,
        "remaining_holdout": state["remaining_holdout"],
        "recomputed_mae": float(state["recomputed_mae"]) if state.get("recomputed_mae") is not None else None,
        "eligible": state["eligible"],
        "removed_ids": state.get("removed_ids") or [],
        "adjudicated_at": state.get("adjudicated_at"),
        "updated_at": state.get("updated_at"),
    })


# Backwards-compatible private alias used by the read services.
_state_payload = state_payload


def adjudicate_run_conn(conn, run_id, trigger_withdrawal_id=None) -> tuple[dict, bool]:
    """Recompute a run's withdrawal disposition from the current overlay.

    Must be called inside the caller's transaction. Safe to call repeatedly:
    the persisted state is an idempotent convergence of the same rule.
    Returns the persisted state row and whether the disposition changed.
    """
    run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    dataset = datasets.retrieve(conn, run["dataset_id"])
    if dataset is None:
        raise Problem(404, "dataset_missing", "Observation batch was not found.")
    withdrawn_ids = wmodel.withdrawn_ids_for_dataset(conn, run["dataset_id"])
    disposition = wd_domain.classify_run(dataset["rows"], run.get("report"), withdrawn_ids)
    state, changed = wmodel.upsert_run_state(
        conn, run_id, trigger_withdrawal_id, disposition,
    )
    return state, changed


def run_disposition(run_id) -> dict:
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        state, _changed = adjudicate_run_conn(conn, run_id)
        withdrawn = wmodel.withdrawn_ids_for_dataset(conn, run["dataset_id"])
    payload = _state_payload(state)
    payload["run_id"] = str(run_id)
    payload["withdrawn_observation_ids"] = sorted(withdrawn)
    return json_safe(payload)


def withdrawn_ids_for_dataset(conn, dataset_id) -> set[str]:
    return wmodel.withdrawn_ids_for_dataset(conn, dataset_id)


def _resolve_identifiers(conn, request: wd_domain.WithdrawalRequest, withdrawal_id, actor_id) -> dict:
    """Resolve every identity group to concrete ``(dataset, observation)`` rows."""
    all_datasets = conn.execute("SELECT id, rows FROM datasets").fetchall()
    row_index: dict[str, list[tuple[UUID, str]]] = {}
    for dataset in all_datasets:
        for row in dataset["rows"]:
            row_index.setdefault(str(row["id"]), []).append((dataset["id"], str(row["id"])))

    registry_by_id: dict[str, dict] = {}
    for group_row in wmodel.list_registry_groups(conn, request.parent_stone):
        ids = []
        if group_row["current_id"]:
            ids.append(str(group_row["current_id"]))
        ids.extend(str(item) for item in (group_row["former_ids"] or []))
        for identifier in ids:
            registry_by_id[identifier] = group_row

    id_role: dict[str, str] = {}
    id_slice: dict[str, str] = {}
    for group in request.groups:
        for identifier, role in group.ids.items():
            id_role.setdefault(identifier, role)
            id_slice.setdefault(identifier, group.slice_key)

    matched = 0
    affected: set[UUID] = set()
    resolved_identifiers: set[str] = set()

    def match_identifier(identifier: str, slice_key: str, via: str):
        nonlocal matched
        occurrences = row_index.get(identifier, [])
        for dataset_id, observation_id in occurrences:
            wmodel.add_withdrawn_observation(
                conn, withdrawal_id=withdrawal_id, dataset_id=dataset_id,
                observation_id=observation_id, parent_stone=request.parent_stone,
                slice_key=slice_key, matched_via=via,
            )
            affected.add(dataset_id)
            matched += 1
            resolved_identifiers.add(identifier)
        return len(occurrences) > 0

    for identifier in request.identity_ids():
        role = id_role.get(identifier, "former")
        via = "current" if role == "current" else "former"
        slice_key = id_slice.get(identifier, identifier)
        found = match_identifier(identifier, slice_key, via)
        # Renumber lineage registered earlier for this mother stone expands the
        # identity group: an old number must also pull in the current number.
        registry_group = registry_by_id.get(identifier)
        if registry_group is not None:
            reg_key = registry_group["slice_key"]
            reg_ids = []
            if registry_group["current_id"]:
                reg_ids.append(str(registry_group["current_id"]))
            reg_ids.extend(str(item) for item in (registry_group["former_ids"] or []))
            for reg_id in reg_ids:
                if reg_id == identifier:
                    continue
                match_identifier(reg_id, reg_key, "registry")
                resolved_identifiers.add(reg_id)
        if not found and identifier not in registry_by_id:
            wmodel.add_unresolved_member(
                conn, withdrawal_id=withdrawal_id, observation_id=identifier,
                parent_stone=request.parent_stone, slice_key=slice_key, matched_via=via,
            )

    # Persist the declared identity groups into the lineage registry so future
    # withdrawals by the same mother stone resolve renumbered slices.
    for group in request.groups:
        current = group.current_ids[0] if group.current_ids else (
            group.all_ids()[0] if group.all_ids() else group.slice_key
        )
        former = [identifier for identifier in group.former_ids if identifier != current]
        wmodel.upsert_slice_registry(
            conn, request.parent_stone, group.slice_key, current, former, actor_id,
        )

    return {"matched": matched, "affected": affected, "resolved": resolved_identifiers}


def _build_detail(conn, row, *, replayed: bool, impacts: list[dict] | None = None) -> dict:
    members = wmodel.members_for_withdrawal(conn, row["id"])
    registry = wmodel.list_registry_groups(conn, row["parent_stone"])
    member_payload = json_safe([dict(m) for m in members])

    if impacts is None:
        # Current dispositions of runs linked through this withdrawal's members.
        state_rows = conn.execute(
            """SELECT DISTINCT rws.*
               FROM withdrawal_members wm
               JOIN runs r ON r.dataset_id = wm.dataset_id
               JOIN run_withdrawal_states rws ON rws.run_id = r.id
               WHERE wm.withdrawal_id=%s AND wm.dataset_id IS NOT NULL
               ORDER BY rws.run_id""",
            (row["id"],),
        ).fetchall()
        impacts = [_state_payload(s) for s in state_rows]

    affected_datasets = sorted({
        str(m["dataset_id"]) for m in members if m["dataset_id"] is not None
    })
    resolved_count = sum(1 for m in members if m["resolved"])
    summary = {
        "id": str(row["id"]),
        "withdrawal_id": str(row["id"]),
        "parent_stone": row["parent_stone"],
        "mother_stone": row["parent_stone"],
        "reason": row["reason"],
        "status": row["status"],
        "state": row["status"],
        "confirmed": True,
        "replayed": replayed,
        "created_at": row["created_at"],
        "confirmed_at": row["confirmed_at"],
    }
    return json_safe({
        **summary,
        # Nested self-reference for clients that address the resource as
        # response["withdrawal"]["id"]; the flat keys above remain canonical.
        "withdrawal": summary,
        "idempotency_key": row["idempotency_key"],
        "request_hash": row["request_hash"],
        "requested_by": row["requested_by_name"] if "requested_by_name" in row.keys() else None,
        "resolved_observation_count": resolved_count,
        "unresolved_identifier_count": sum(1 for m in members if not m["resolved"]),
        "affected_dataset_ids": affected_datasets,
        "registry": [
            {
                "slice_key": g["slice_key"],
                "current_id": g["current_id"],
                "former_ids": g["former_ids"] or [],
            }
            for g in registry
        ],
        "members": member_payload,
        "slices": [
            {
                "slice_key": g["slice_key"],
                "current_id": g["current_id"],
                "former_ids": g["former_ids"] or [],
                "identifiers": [g["current_id"]] + list(g["former_ids"] or []) if g["current_id"] else list(g["former_ids"] or []),
            }
            for g in registry
        ],
        "impacts": impacts,
    })


def create_withdrawal(raw: dict, actor_id, key: str | None) -> dict:
    try:
        request = wd_domain.normalize_payload(raw or {})
    except ValueError as error:
        raise Problem(422, "invalid_withdrawal", str(error)) from None

    with pool.connection() as conn:
        # Serialize confirmations for the same mother stone so replay and
        # concurrent retries converge on one adjudication sequence.
        conn.execute("SELECT pg_advisory_xact_lock(9017, hashtext(%s))", (request.parent_stone,))

        if key:
            existing = wmodel.get_withdrawal_by_key(conn, actor_id, key)
            if existing is not None:
                return _build_detail(conn, existing, replayed=True)
        same_hash = wmodel.get_withdrawal_by_hash(conn, actor_id, request.request_hash)
        if same_hash is not None:
            return _build_detail(conn, same_hash, replayed=True)

        withdrawal_id = uuid4()
        row = wmodel.insert_withdrawal(
            conn,
            withdrawal_id=withdrawal_id,
            parent_stone=request.parent_stone,
            reason=request.reason,
            key=key,
            request_hash=request.request_hash,
            payload={"request": raw or {}, "normalized_hash": request.request_hash},
            actor_id=actor_id,
        )
        if row is None:
            # Concurrent identical key won the insert race; replay it.
            existing = (
                wmodel.get_withdrawal_by_key(conn, actor_id, key)
                if key else None
            ) or wmodel.get_withdrawal_by_hash(conn, actor_id, request.request_hash)
            return _build_detail(conn, existing, replayed=True)

        resolution = _resolve_identifiers(conn, request, withdrawal_id, actor_id)
        audit.record(
            conn, actor_id, "withdrawal.confirmed", withdrawal_id,
            {
                "parent_stone": request.parent_stone,
                "identity_groups": len(request.groups),
                "resolved_matches": resolution["matched"],
                "affected_datasets": len(resolution["affected"]),
                "idempotency_key": key,
            },
        )

        impacts: list[dict] = []
        for run_id in wmodel.affected_run_ids(conn, sorted(resolution["affected"])):
            state, changed = adjudicate_run_conn(conn, run_id, withdrawal_id)
            impact = _state_payload(state)
            impact["run_id"] = str(run_id)
            impacts.append(impact)
            # Retries / overlapping withdrawals converge to the same verdict and
            # must not emit repeated re-adjudication records.
            if changed:
                audit.record(
                    conn, actor_id, "withdrawal.adjudicated", run_id,
                    {
                        "withdrawal_id": str(withdrawal_id),
                        "scope": state["scope"],
                        "release_status": state["release_status"],
                        "reason_code": state["reason_code"],
                        "remaining_holdout": state["remaining_holdout"],
                        "recomputed_mae": float(state["recomputed_mae"])
                        if state.get("recomputed_mae") is not None else None,
                    },
                )

        row = wmodel.get_withdrawal(conn, withdrawal_id)
        return _build_detail(conn, row, replayed=False, impacts=impacts)


def list_withdrawals(parent_stone: str | None, limit: int, offset: int) -> list[dict]:
    with pool.connection() as conn:
        rows = wmodel.list_withdrawals(conn, parent_stone, limit, offset)
        items = []
        for row in rows:
            member_count = conn.execute(
                "SELECT count(*) AS n, count(*) FILTER (WHERE resolved) AS resolved "
                "FROM withdrawal_members WHERE withdrawal_id=%s", (row["id"],),
            ).fetchone()
            impact_rows = conn.execute(
                """SELECT rws.release_status, count(*) AS n FROM run_withdrawal_states rws
                   JOIN runs r ON r.id=rws.run_id
                   JOIN withdrawal_members wm ON wm.dataset_id=r.dataset_id
                   WHERE wm.withdrawal_id=%s GROUP BY rws.release_status""",
                (row["id"],),
            ).fetchall()
            items.append(json_safe({
                "id": str(row["id"]),
                "withdrawal_id": str(row["id"]),
                "parent_stone": row["parent_stone"],
                "mother_stone": row["parent_stone"],
                "reason": row["reason"],
                "status": row["status"],
                "state": row["status"],
                "replayed": False,
                "idempotency_key": row["idempotency_key"],
                "requested_by": row["requested_by_name"],
                "created_at": row["created_at"],
                "confirmed_at": row["confirmed_at"],
                "member_count": member_count["n"],
                "resolved_observation_count": member_count["resolved"],
                "impact_summary": {item["release_status"]: item["n"] for item in impact_rows},
            }))
    return items


def get_withdrawal_detail(withdrawal_id) -> dict:
    with pool.connection() as conn:
        row = wmodel.get_withdrawal(conn, withdrawal_id)
        if row is None:
            raise Problem(404, "withdrawal_missing", "Withdrawal was not found.")
        if "requested_by_name" not in row.keys():
            row = dict(row)
            user = conn.execute("SELECT username FROM users WHERE id=%s", (row["requested_by"],)).fetchone()
            row["requested_by_name"] = user["username"] if user else None
        return _build_detail(conn, row, replayed=False)


def register_slices(parent_stone: str, payload, actor_id) -> dict:
    """Register/extend the renumber lineage for a mother stone without withdrawing."""
    registered = []
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(9017, hashtext(%s))", (parent_stone,))
        for item in payload.slices:
            identifiers = []
            current = item.current_id or item.id
            if current:
                identifiers.append(str(current).strip())
            for collection in (item.former_ids, item.previous_ids, item.aliases):
                identifiers.extend(str(value).strip() for value in collection if str(value).strip())
            # De-duplicate preserving order.
            seen: set[str] = set()
            identifiers = [value for value in identifiers if not (value in seen or seen.add(value))]
            if not identifiers:
                raise Problem(422, "invalid_slice_lineage", "Each slice needs at least one identifier.")
            current_id = str(current).strip() if current else identifiers[0]
            former = [value for value in identifiers if value != current_id]
            slice_key = (item.slice_key or current_id)[:48]
            wmodel.upsert_slice_registry(
                conn, parent_stone, slice_key, current_id, former, actor_id,
            )
            registered.append({"slice_key": slice_key, "current_id": current_id, "former_ids": former})
        audit.record(
            conn, actor_id, "withdrawal.lineage_registered", parent_stone,
            {"parent_stone": parent_stone, "slices": len(registered)},
        )
        groups = wmodel.list_registry_groups(conn, parent_stone)
    return json_safe({
        "parent_stone": parent_stone,
        "mother_stone": parent_stone,
        "registered": registered,
        "slices": [
            {"slice_key": g["slice_key"], "current_id": g["current_id"], "former_ids": g["former_ids"] or []}
            for g in groups
        ],
    })


def list_parent_stones() -> dict:
    with pool.connection() as conn:
        rows = wmodel.list_parent_stones(conn)
    return {"items": json_safe([dict(row) for row in rows])}


def withdrawals_for_dataset(dataset_id) -> dict:
    with pool.connection() as conn:
        dataset = datasets.retrieve(conn, dataset_id)
        if dataset is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        rows = conn.execute(
            """SELECT DISTINCT w.* FROM withdrawals w
               JOIN withdrawal_members wm ON wm.withdrawal_id=w.id
               WHERE wm.dataset_id=%s ORDER BY w.created_at DESC, w.id DESC""",
            (dataset_id,),
        ).fetchall()
        blocked = wmodel.withdrawn_ids_for_dataset(conn, dataset_id)
    return json_safe({
        "dataset_id": str(dataset_id),
        "withdrawn_observation_ids": sorted(blocked),
        "withdrawals": [
            {"id": str(w["id"]), "withdrawal_id": str(w["id"]),
             "parent_stone": w["parent_stone"], "status": w["status"],
             "confirmed_at": w["confirmed_at"], "reason": w["reason"]}
            for w in rows
        ],
    })
