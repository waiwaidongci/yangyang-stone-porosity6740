"""Pure rules for withdrawing probe observations by parent stone (母石).

The withdrawal workflow is deliberately identity based: a slice may have been
renumbered (换过号), so every identifier that denotes the same physical slice
(current id plus all former/alias ids) is resolved together.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from src.domain.algorithm import split_partition
from src.domain.decision import RULE as GATE_RULE
from src.domain.numeric import number

THRESHOLD = float(GATE_RULE["threshold"])

PARENT_KEYS = (
    "parent_stone", "parent_stone_code", "parent_stone_id", "parent_code",
    "mother_stone", "mother_stone_code", "mother_rock", "parent", "stone_code",
)
REASON_KEYS = ("reason", "note", "comment", "description", "remark", "withdraw_reason")
DATASET_KEYS = ("dataset_id", "batch_id", "dataset")
SLICE_LIST_KEYS = ("slices", "slice_refs", "slice_references", "slice_targets", "items", "targets", "observations")
SLICE_ID_KEYS = (
    "id", "slice_id", "observation_id", "probe_id", "current_id", "new_id", "slice", "coupon_id", "code",
)
FORMER_KEYS = (
    "former_ids", "previous_ids", "old_ids", "prior_ids", "former", "aliases",
    "renamed_from", "old_numbers",
)
TOP_ID_KEYS = ("slice_ids", "ids", "observation_ids", "probe_ids", "slice_codes")
RENAME_KEYS = ("renames", "rename_map", "renumberings", "renumber", "id_aliases")
OLD_KEYS = ("old_id", "old", "from", "former_id", "previous_id", "old_number")
NEW_KEYS = ("new_id", "new", "to", "current_id", "slice_id", "id", "new_number")

DEFAULT_REASON = "取样站按母石撤回观测"


@dataclass
class SliceGroup:
    """One physical slice: a canonical key and every identifier it has used."""

    slice_key: str
    ids: dict[str, str] = field(default_factory=dict)  # identifier -> role ('current'|'former')

    def add(self, identifier: str, role: str = "former") -> None:
        identifier = str(identifier).strip()
        if not identifier:
            return
        # A current designation wins over a former designation.
        if identifier not in self.ids or role == "current":
            self.ids[identifier] = role

    @property
    def current_ids(self) -> list[str]:
        return [value for value, role in self.ids.items() if role == "current"]

    @property
    def former_ids(self) -> list[str]:
        return [value for value, role in self.ids.items() if role == "former"]

    def all_ids(self) -> list[str]:
        return list(self.ids)


@dataclass
class WithdrawalRequest:
    parent_stone: str
    reason: str
    dataset_id: str | None
    groups: list[SliceGroup]
    request_hash: str

    def identity_ids(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for group in self.groups:
            for identifier in group.all_ids():
                if identifier not in seen:
                    seen.add(identifier)
                    result.append(identifier)
        return result


def _first(mapping: dict, keys: tuple[str, ...], default=None):
    for key in keys:
        if key in mapping and mapping[key] not in (None, "", [], {}):
            return mapping[key]
    return default


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()]


def _merge_groups(groups: list[SliceGroup]) -> list[SliceGroup]:
    """Union groups that share an identifier (renumber maps connect old/new)."""
    merged: list[SliceGroup] = []
    index: dict[str, int] = {}
    for group in groups:
        target: int | None = None
        for identifier in group.all_ids():
            if identifier in index:
                target = index[identifier]
                break
        if target is None:
            idx = len(merged)
            merged.append(group)
            for identifier in group.all_ids():
                index.setdefault(identifier, idx)
            continue
        existing = merged[target]
        for identifier, role in group.ids.items():
            existing.add(identifier, role)
        for identifier in existing.all_ids():
            index[identifier] = target
    return merged


def normalize_payload(raw: dict) -> WithdrawalRequest:
    """Accept the canonical contract and the common naming variants used by clients."""
    if not isinstance(raw, dict):
        raise ValueError("Withdrawal payload must be a JSON object.")

    parent = _first(raw, PARENT_KEYS)
    if parent is None or not str(parent).strip():
        raise ValueError("parent_stone is required: the station withdraws by mother stone.")
    parent_stone = str(parent).strip()[:64]

    reason_value = _first(raw, REASON_KEYS, DEFAULT_REASON)
    reason = str(reason_value or DEFAULT_REASON).strip()[:600] or DEFAULT_REASON

    dataset_value = _first(raw, DATASET_KEYS)
    dataset_id = str(dataset_value).strip() if dataset_value else None

    groups: list[SliceGroup] = []

    def add_identifier(identifier, role="former", key=None):
        identifier = str(identifier).strip()
        if not identifier:
            return
        group = SliceGroup(slice_key=(key or identifier)[:48])
        group.add(identifier, role)
        groups.append(group)

    # Structured slice references: ["ID"] or [{"id": "NEW", "former_ids": ["OLD"]}, ...].
    slice_entries = _first(raw, SLICE_LIST_KEYS, []) or []
    if isinstance(slice_entries, dict):
        slice_entries = [slice_entries]
    for entry in slice_entries:
        if isinstance(entry, str):
            add_identifier(entry, "current", entry)
            continue
        if not isinstance(entry, dict):
            add_identifier(entry, "current")
            continue
        primary = _first(entry, SLICE_ID_KEYS)
        key = entry.get("slice_key") or entry.get("code") or primary
        group = SliceGroup(slice_key=str(key or primary or "slice")[:48])
        if primary is not None and str(primary).strip():
            group.add(str(primary).strip(), "current")
        for former_key in FORMER_KEYS:
            for former in _as_list(entry.get(former_key)):
                group.add(former, "former")
        # Nested alias map inside a slice reference: {"OLD": "NEW"}.
        nested_aliases = entry.get("alias_map") or entry.get("renames")
        if isinstance(nested_aliases, dict):
            for old, new in nested_aliases.items():
                group.add(str(new), "current")
                group.add(str(old), "former")
        if group.all_ids():
            groups.append(group)

    # Top-level shorthand id lists.
    for key in TOP_ID_KEYS:
        for identifier in _as_list(raw.get(key)):
            add_identifier(identifier, "current", identifier)

    # Explicit renumber maps: {"OLD": "NEW"} or [{"old_id": "OLD", "new_id": "NEW"}].
    alias_map = raw.get("aliases")
    if isinstance(alias_map, dict):
        for old, new in alias_map.items():
            group = SliceGroup(slice_key=str(new)[:48])
            group.add(str(new), "current")
            group.add(str(old), "former")
            groups.append(group)
    for key in RENAME_KEYS:
        entries = raw.get(key)
        if isinstance(entries, dict) and key == "aliases":
            continue
        for entry in _as_list(entries) if not isinstance(entries, (list, tuple)) else entries:
            if isinstance(entry, dict):
                old = _first(entry, OLD_KEYS)
                new = _first(entry, NEW_KEYS)
                if old is not None or new is not None:
                    group = SliceGroup(slice_key=str(new or old)[:48])
                    if new is not None:
                        group.add(str(new).strip(), "current")
                    if old is not None:
                        group.add(str(old).strip(), "former")
                    groups.append(group)
            elif isinstance(entry, str):
                add_identifier(entry, "former", entry)

    groups = _merge_groups(groups)

    canonical = {
        "parent_stone": parent_stone,
        "reason": reason,
        "dataset_id": dataset_id,
        "groups": [
            {"slice_key": g.slice_key, "ids": [{"id": i, "role": r} for i, r in g.ids.items()]}
            for g in groups
        ],
    }
    request_hash = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return WithdrawalRequest(
        parent_stone=parent_stone, reason=reason, dataset_id=dataset_id,
        groups=groups, request_hash=request_hash,
    )


def recompute_holdout_mae(records: list[dict], kept_ids: set[str]) -> tuple[int, float | None]:
    """Recompute holdout MAE from the remaining published holdout records."""
    kept = [row for row in records if row.get("id") in kept_ids]
    if not kept:
        return 0, None
    mae = sum(
        abs(float(row["measured_porosity_pct"]) - float(row["estimated_porosity_pct"]))
        for row in kept
    ) / len(kept)
    return len(kept), number(mae)


def classify_run(dataset_rows: list[dict], report: dict | None, withdrawn_ids: set[str]) -> dict:
    """Apply the withdrawal policy to one run.

    Returns a JSON-safe disposition dict used to persist ``run_withdrawal_states``
    and to gate publication.
    """
    row_ids = [str(row["id"]) for row in dataset_rows]
    train_idx, holdout_idx = split_partition(len(row_ids))
    train_ids = {row_ids[i] for i in train_idx}
    holdout_ids = [row_ids[i] for i in holdout_idx]
    holdout_set = set(holdout_ids)
    withdrawn = {str(value) for value in withdrawn_ids}

    train_hits = sorted(withdrawn & train_ids)
    holdout_hits = sorted(withdrawn & holdout_set)
    removed = sorted(withdrawn & set(row_ids))
    original_mae = None
    if report and isinstance(report.get("metrics"), dict):
        original_mae = report["metrics"].get("holdout_mae")

    base = {
        "threshold": THRESHOLD,
        "original_mae": original_mae,
        "removed_ids": removed,
        "train_hits": train_hits,
        "holdout_hits": holdout_hits,
    }

    if train_hits:
        # 训练用过被撤切片：堆叠模型被污染，直接停发，不做余样重算。
        return {
            **base,
            "scope": "training_used",
            "release_status": "halted",
            "reason_code": "withdrawn_slice_used_in_training",
            "remaining_holdout": None,
            "recomputed_mae": None,
            "eligible": False,
        }

    if holdout_hits:
        # 被撤切片只进过留出：用余样重算误差，有余样且过原门槛才续发。
        if not report:
            return {
                **base,
                "scope": "holdout_only",
                "release_status": "pending",
                "reason_code": "awaiting_completed_result",
                "remaining_holdout": None,
                "recomputed_mae": None,
                "eligible": None,
            }
        records = report.get("artifact", {}).get("records", [])
        remaining_ids = {row["id"] for row in records} - withdrawn
        remaining, recomputed = recompute_holdout_mae(records, remaining_ids)
        if remaining == 0 or recomputed is None:
            return {
                **base,
                "scope": "holdout_only",
                "release_status": "halted",
                "reason_code": "no_remaining_holdout_samples",
                "remaining_holdout": 0,
                "recomputed_mae": None,
                "eligible": False,
            }
        eligible = recomputed <= THRESHOLD
        return {
            **base,
            "scope": "holdout_only",
            "release_status": "continued" if eligible else "halted",
            "reason_code": (
                "holdout_recomputed_within_original_gate" if eligible
                else "holdout_recomputed_gate_not_met"
            ),
            "remaining_holdout": remaining,
            "recomputed_mae": recomputed,
            "eligible": eligible,
        }

    return {
        **base,
        "scope": "unaffected",
        "release_status": "active",
        "reason_code": "no_withdrawn_slice_in_run",
        "remaining_holdout": None,
        "recomputed_mae": None,
        "eligible": None,
    }


def filter_records(records: list[dict], withdrawn_ids: set[str]) -> list[dict]:
    """Observation-level delivery must never carry withdrawn slice readings."""
    blocked = {str(value) for value in withdrawn_ids}
    return [row for row in records if str(row.get("id")) not in blocked]
