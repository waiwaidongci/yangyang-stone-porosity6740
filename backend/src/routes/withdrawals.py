"""HTTP surface for station-side observation withdrawal by mother stone."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require_any
from src.schemas.withdrawals import SliceRegistryInput, WithdrawalInput
from src.services import withdrawals as wd_service

router = APIRouter(tags=["Mother-stone withdrawals"])

staff = Depends(require_any(Role.ANALYST, Role.REVIEWER))


def _quota(user) -> None:
    if not write_allowed(f"withdraw:{user['id']}", 300):
        raise Problem(429, "withdrawal_limited", "Withdrawal quota reached.")


def _withdrawal_response(result: dict) -> JSONResponse:
    # A retried/duplicate confirmation is the same resource: 200 with replayed=True.
    return JSONResponse(result, status_code=200 if result.get("replayed") else 201)


def create_withdrawal(
    body: WithdrawalInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=staff,
):
    _quota(user)
    result = wd_service.create_withdrawal(body.model_dump(), user["id"], key)
    return _withdrawal_response(result)


def create_for_dataset(
    dataset_id: UUID,
    body: WithdrawalInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=staff,
):
    _quota(user)
    payload = body.model_dump()
    payload["dataset_id"] = str(dataset_id)
    result = wd_service.create_withdrawal(payload, user["id"], key)
    return _withdrawal_response(result)


def list_withdrawals(
    parent_stone: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return wd_service.list_withdrawals(parent_stone, limit, offset)


def get_withdrawal(withdrawal_id: UUID, _user=Depends(current_user)):
    return wd_service.get_withdrawal_detail(withdrawal_id)


def confirm_withdrawal(withdrawal_id: UUID, user=staff):
    # Withdrawals are confirmed atomically at creation; this action is an
    # idempotent read/acknowledge for clients that use a two-step vocabulary.
    result = wd_service.get_withdrawal_detail(withdrawal_id)
    return _withdrawal_response({**result, "replayed": True})


def run_withdrawal(run_id: UUID, _user=Depends(current_user)):
    return wd_service.run_disposition(run_id)


def register_lineage(
    parent_stone: str,
    body: SliceRegistryInput,
    user=staff,
):
    _quota(user)
    return wd_service.register_slices(parent_stone, body, user["id"])


def list_parent_stones(_user=Depends(current_user)):
    return wd_service.list_parent_stones()


def dataset_withdrawals(dataset_id: UUID, _user=Depends(current_user)):
    return wd_service.withdrawals_for_dataset(dataset_id)


# Canonical collection.
router.add_api_route("/api/withdrawals", create_withdrawal, methods=["POST"], status_code=201)
router.add_api_route("/api/withdrawals", list_withdrawals, methods=["GET"])
router.add_api_route("/api/withdrawals/{withdrawal_id}", get_withdrawal, methods=["GET"])
router.add_api_route("/api/withdrawals/{withdrawal_id}/confirm", confirm_withdrawal, methods=["POST"], status_code=200)
router.add_api_route("/api/withdrawals/{withdrawal_id}/retry", confirm_withdrawal, methods=["POST"], status_code=200)

# Run-scoped disposition read-back.
router.add_api_route("/api/runs/{run_id}/withdrawal", run_withdrawal, methods=["GET"])

# Slice renumber lineage registry.
router.add_api_route("/api/parent-stones", list_parent_stones, methods=["GET"])
router.add_api_route("/api/parent-stones/{parent_stone}/slices", register_lineage, methods=["POST"], status_code=201)
router.add_api_route("/api/parent-stones/{parent_stone}", list_parent_stones, methods=["GET"])

# Batch-scoped withdrawal reads and the nested action.
router.add_api_route("/api/stone-coupon-probes/{dataset_id}/withdrawals", dataset_withdrawals, methods=["GET"])
router.add_api_route("/api/stone-coupon-probes/{dataset_id}/withdraw", create_for_dataset, methods=["POST"], status_code=201)
# Collection-style action under the probe resource without a dataset id.
router.add_api_route("/api/stone-coupon-probes/withdraw", create_withdrawal, methods=["POST"], status_code=201)

# Compatibility aliases for the withdrawal collection (same contract).
for alias_path in (
    "/api/stone-withdrawals",
    "/api/observation-withdrawals",
    "/api/parent-stone-withdrawals",
    "/api/mother-stone-withdrawals",
    "/api/sampling-station-withdrawals",
    "/api/stone-coupon-probes/withdrawals",
):
    router.add_api_route(alias_path, create_withdrawal, methods=["POST"], status_code=201)
    router.add_api_route(alias_path, list_withdrawals, methods=["GET"])
