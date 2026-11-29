"""Antigravity quota status and single-confirmation reset HTTP adapter."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Request, Response
from starlette.concurrency import run_in_threadpool

from src.async_owned import await_owned
from src.management_auth import Capability
from src.management_control import ManagementContext, ManagementErrorCode as Code
from src.management_control.oauth import OAuthControl

from ..dependencies import require_capability
from ..schemas.base import DataEnvelope
from ..schemas.oauth_antigravity import (
    AntigravityActionData, AntigravityExecuteRequest, AntigravityPlanData, AntigravityPlanRequest, AntigravityViewData,
)
from .oauth_support import StrictOAuthQueryRoute, get_oauth_control_dependency, meta, responses

_BASE = "/oauth/accounts/{accountId}/antigravity"
_VIEW = {"accountId": "antigravity:fixture@example.invalid:project", "queryStatus": "notQueried", "actions": []}
router = APIRouter(route_class=StrictOAuthQueryRoute)
ReadContext = Annotated[ManagementContext, Depends(require_capability(Capability.READ))]
WriteContext = Annotated[ManagementContext, Depends(require_capability(Capability.WRITE))]
DestructiveContext = Annotated[ManagementContext, Depends(require_capability(Capability.DESTRUCTIVE))]
Control = Annotated[OAuthControl, Depends(get_oauth_control_dependency)]
AccountId = Annotated[str, Path(min_length=1, max_length=1000)]


@router.get(_BASE, operation_id="getOAuthAntigravityAccount", response_model=DataEnvelope[AntigravityViewData],
            responses=responses(200, _VIEW, Code.RESOURCE_NOT_FOUND, Code.UNSUPPORTED_VALUE, Code.REVISION_CONFLICT))
def view(accountId: AccountId, request: Request, context: ReadContext, control: Control) -> DataEnvelope[AntigravityViewData]:
    value = control.get_antigravity(context, accountId)
    return DataEnvelope(data=AntigravityViewData(**value), meta=meta(request))


@router.post(_BASE + "/actions/refresh-status", operation_id="refreshOAuthAntigravityStatus",
             response_model=DataEnvelope[AntigravityViewData],
             responses=responses(200, _VIEW, Code.RESOURCE_NOT_FOUND, Code.UNSUPPORTED_VALUE, Code.REVISION_CONFLICT))
async def refresh(accountId: AccountId, request: Request, context: WriteContext, control: Control) -> DataEnvelope[AntigravityViewData]:
    value = await run_in_threadpool(control.refresh_antigravity_status, context, accountId)
    return DataEnvelope(data=AntigravityViewData(**value), meta=meta(request))


@router.post(_BASE + "/reset/plans", operation_id="planOAuthAntigravityReset",
             response_model=DataEnvelope[AntigravityPlanData],
             responses=responses(200, {"accountId": _VIEW["accountId"], "available": False, "reason": "notSent"},
                                 Code.RESOURCE_NOT_FOUND, Code.UNSUPPORTED_VALUE, Code.REVISION_CONFLICT))
async def plan(accountId: AccountId, body: Annotated[AntigravityPlanRequest, Body()], request: Request, response: Response,
               context: DestructiveContext, control: Control) -> DataEnvelope[AntigravityPlanData]:
    value = await run_in_threadpool(control.plan_antigravity_reset, context, accountId, body.resetId)
    response.headers["Cache-Control"] = "no-store"
    return DataEnvelope(data=AntigravityPlanData(**value), meta=meta(request))


@router.post(_BASE + "/reset/execute", operation_id="executeOAuthAntigravityReset",
             response_model=DataEnvelope[AntigravityActionData],
             responses=responses(200, {"requestId": "example-request", "resetId": "example-reset", "status": "uncertain",
                                      "reason": "timeout", "startedAt": "2026-01-02T03:04:05Z", "quotaUpdate": "notAttempted",
                                      "catalogUpdate": "notAttempted", "recovery": "notAttempted"},
                                 Code.RESOURCE_NOT_FOUND, Code.UNSUPPORTED_VALUE, Code.REVISION_CONFLICT,
                                 Code.INVALID_OPERATION_STATE, Code.UPSTREAM_ERROR, Code.UPSTREAM_TIMEOUT))
async def execute(accountId: AccountId, body: Annotated[AntigravityExecuteRequest, Body()], request: Request,
                  context: DestructiveContext, control: Control) -> DataEnvelope[AntigravityActionData]:
    value = await await_owned(run_in_threadpool(control.execute_antigravity_reset, context, accountId,
                                                 body.planToken.get_secret_value()))
    return DataEnvelope(data=AntigravityActionData(**value), meta=meta(request))
