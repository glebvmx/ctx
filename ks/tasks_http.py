"""HTTP task board, with workspace ACLs independent of corpus/environment access."""

from typing import Any, Literal

from fastapi import APIRouter, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ks.http_auth import PrincipalStore, allow_workspace, require_scope
from ks.http_errors import request_id_of
from ks.plan_sync import PlanSync
from ks.store import Store
from ks.tasks import TaskBoard


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Edit(StrictBody):
    expected_version: StrictInt = Field(ge=1)
    fields: dict[str, Any]


class Claim(StrictBody):
    agent_id: str = Field(min_length=1, max_length=128)


class Transition(Claim):
    expected_version: StrictInt = Field(ge=1)
    action: Literal["ready", "backlog", "block", "submit", "reject", "complete", "release", "cancel"]
    note: str = Field(default="", max_length=8000)
    evidence: list[str] = Field(default_factory=list, max_length=32)
    checks: list[dict[str, Any]] | None = Field(default=None, max_length=32)


class Recover(StrictBody):
    expected_version: StrictInt = Field(ge=1)
    note: str = Field(min_length=1, max_length=8000)


class PlanApply(StrictBody):
    expected_revision: StrictInt = Field(ge=0)
    source_commit: str = Field(min_length=40, max_length=40)
    plan: dict[str, Any]


class PlanPreview(StrictBody):
    source_commit: str = Field(min_length=40, max_length=40)
    plan: dict[str, Any]


def task_router(store: Store, principals: PrincipalStore, work) -> APIRouter:
    router = APIRouter(prefix="/v1/workspaces/{workspace}")
    board = TaskBoard(store)
    plans = PlanSync(store)

    def auth(workspace, authorization, header, scope):
        principal = principals.authenticate(authorization)
        require_scope(principal, scope)
        allow_workspace(principal, path_workspace=workspace,
                        client_environ={"KS_WORKSPACE": header} if header else None)
        return principal.principal_id

    async def run(request, fn):
        out = await work(fn)
        out["request_id"] = request_id_of(request)
        return out

    @router.get("/tasks")
    async def tasks(request: Request, workspace: str, status: str | None = None,
                    limit: int = Query(default=100, ge=1, le=200),
                    offset: int = Query(default=0, ge=0, le=1000000),
                    authorization: str | None = Header(default=None),
                    x_ks_workspace: str | None = Header(default=None)):
        auth(workspace, authorization, x_ks_workspace, "tasks:read")
        return await run(request, lambda: board.list(workspace, status=status, limit=limit, offset=offset))

    @router.post("/tasks")
    async def create(request: Request, workspace: str, body: dict[str, Any],
                     authorization: str | None = Header(default=None),
                     x_ks_workspace: str | None = Header(default=None)):
        actor = auth(workspace, authorization, x_ks_workspace, "tasks:write")
        return await run(request, lambda: board.create(workspace, body, actor=actor))

    @router.post("/tasks/claim")
    async def claim(request: Request, workspace: str, body: Claim,
                    authorization: str | None = Header(default=None),
                    x_ks_workspace: str | None = Header(default=None)):
        actor = auth(workspace, authorization, x_ks_workspace, "tasks:write")
        return await run(request, lambda: board.claim(workspace, actor=actor, agent_id=body.agent_id))

    @router.get("/tasks/{task_id}")
    async def get(request: Request, workspace: str, task_id: str, history: bool = False,
                  authorization: str | None = Header(default=None),
                  x_ks_workspace: str | None = Header(default=None)):
        auth(workspace, authorization, x_ks_workspace, "tasks:read")
        return await run(request, lambda: board.get(workspace, task_id, history=history))

    @router.patch("/tasks/{task_id}")
    async def edit(request: Request, workspace: str, task_id: str, body: Edit,
                   authorization: str | None = Header(default=None),
                   x_ks_workspace: str | None = Header(default=None)):
        actor = auth(workspace, authorization, x_ks_workspace, "tasks:write")
        return await run(request, lambda: board.edit(workspace, task_id, body.fields,
                                                    expected=body.expected_version, actor=actor))

    @router.post("/tasks/{task_id}/transitions")
    async def transition(request: Request, workspace: str, task_id: str, body: Transition,
                         authorization: str | None = Header(default=None),
                         x_ks_workspace: str | None = Header(default=None)):
        scope = "tasks:review" if body.action in {"complete", "reject"} else "tasks:write"
        actor = auth(workspace, authorization, x_ks_workspace, scope)
        return await run(request, lambda: board.transition(
            workspace, task_id, expected=body.expected_version, actor=actor, agent_id=body.agent_id,
            action=body.action, note=body.note, evidence=body.evidence, checks=body.checks))

    @router.post("/tasks/{task_id}/recover")
    async def recover(request: Request, workspace: str, task_id: str, body: Recover,
                      authorization: str | None = Header(default=None),
                      x_ks_workspace: str | None = Header(default=None)):
        actor = auth(workspace, authorization, x_ks_workspace, "tasks:recover")
        return await run(request, lambda: board.recover(
            workspace, task_id, expected=body.expected_version, actor=actor, note=body.note))

    @router.get("/roadmap")
    async def roadmap(request: Request, workspace: str,
                      authorization: str | None = Header(default=None),
                      x_ks_workspace: str | None = Header(default=None)):
        auth(workspace, authorization, x_ks_workspace, "tasks:read")
        return await run(request, lambda: board.roadmap(workspace))

    @router.post("/roadmap")
    async def milestone(request: Request, workspace: str, body: dict[str, Any],
                        authorization: str | None = Header(default=None),
                        x_ks_workspace: str | None = Header(default=None)):
        auth(workspace, authorization, x_ks_workspace, "tasks:write")
        return await run(request, lambda: board.milestone(workspace, body))

    @router.put("/roadmap/{milestone_id}")
    async def edit_milestone(request: Request, workspace: str, milestone_id: str, body: Edit,
                             authorization: str | None = Header(default=None),
                             x_ks_workspace: str | None = Header(default=None)):
        auth(workspace, authorization, x_ks_workspace, "tasks:write")
        return await run(request, lambda: board.milestone(
            workspace, body.fields, milestone_id=milestone_id, expected=body.expected_version))

    @router.post("/plan/preview")
    async def preview_plan(request: Request, workspace: str, body: PlanPreview,
                           authorization: str | None = Header(default=None),
                           x_ks_workspace: str | None = Header(default=None)):
        auth(workspace, authorization, x_ks_workspace, "tasks:sync")
        return await run(request, lambda: plans.preview(
            workspace, body.plan, source_commit=body.source_commit))

    @router.post("/plan/apply")
    async def apply_plan(request: Request, workspace: str, body: PlanApply,
                         authorization: str | None = Header(default=None),
                         x_ks_workspace: str | None = Header(default=None)):
        actor = auth(workspace, authorization, x_ks_workspace, "tasks:sync")
        return await run(request, lambda: plans.apply(
            workspace, body.plan, expected_revision=body.expected_revision,
            source_commit=body.source_commit, actor=actor))

    @router.get("/plan/status")
    async def plan_status(request: Request, workspace: str,
                          authorization: str | None = Header(default=None),
                          x_ks_workspace: str | None = Header(default=None)):
        auth(workspace, authorization, x_ks_workspace, "tasks:read")
        return await run(request, lambda: plans.status(workspace))

    return router
