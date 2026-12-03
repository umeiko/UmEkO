"""Administrator controls for temporary machine workspaces."""

from typing import Literal

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from umeko.host.task_cleanup import POLICY_KEYS, logger, reclaim_workspaces


class WorkspaceCleanupPolicy(BaseModel):
    auto_cleanup: bool
    machine_idle_seconds: int
    tmp_idle_seconds: int


class WorkspaceCleanupPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_cleanup: StrictBool | None = None
    machine_idle_seconds: int | None = Field(default=None, ge=60, le=2_592_000, strict=True)
    tmp_idle_seconds: int | None = Field(default=None, ge=60, le=2_592_000, strict=True)


class WorkspaceCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["expired", "idle"] = "expired"


class WorkspaceCleanupResult(BaseModel):
    cleaned: int
    skipped: int
    failed: int


def mount_workspace_controls(app, service):
    @app.get("/admin/v1/resources/workspace-cleanup", response_model=WorkspaceCleanupPolicy, tags=["monitoring"])
    def workspace_cleanup_policy():
        return service.task_service.cleanup_policy()

    @app.patch("/admin/v1/resources/workspace-cleanup", response_model=WorkspaceCleanupPolicy, tags=["monitoring"])
    def set_workspace_cleanup_policy(payload: WorkspaceCleanupPatch):
        changes = payload.model_dump(exclude_none=True)
        service.store.set_config({POLICY_KEYS[key]: str(value).lower() for key, value in changes.items()})
        return service.task_service.cleanup_policy()

    @app.post("/admin/v1/resources/workspace-cleanup", response_model=WorkspaceCleanupResult, tags=["monitoring"])
    def clean_machine_workspaces(payload: WorkspaceCleanupRequest, request: Request):
        counts = reclaim_workspaces(service.task_service, payload.scope)
        logger.info("Machine workspace cleanup by %s, scope=%s: %s", request.state.admin["id"], payload.scope, counts)
        return counts
