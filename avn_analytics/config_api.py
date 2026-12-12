"""Admin routes for Remote Config, under /v1/games/{game_id}/remote-config.

Anyone who can see a game may read these pages and save drafts (variables, overrides,
requests). Publishing, restoring a version, removing a variable, settings and deciding a
request need a lead or an admin; what the AI may do needs an admin. A game without the feature
answers 404 (features.py).
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from . import features, remote_config, usage
from .experiment_models import (
    GameSettingsIn,
    OverrideIn,
    OverrideOrder,
    Publish,
    RequestDecision,
    Rollback,
    VariableRequestIn,
    VariableSpec,
)
from .readcache import AdminRoute


def add_routes(api, storage, Current, Manager):  # noqa: N803 - FastAPI dependency types
    def gate(game_id: UUID):
        features.require(storage, str(game_id))

    # AdminRoute: a change to the config clears the game's cached reads, like any other write.
    router = APIRouter(
        prefix="/v1/games/{game_id}/remote-config",
        dependencies=[Depends(gate)],
        route_class=AdminRoute,
    )

    @router.get("")
    def config_overview(game_id: UUID, principal: Current):
        usage.mark("registry")
        return remote_config.overview(storage, str(game_id))

    @router.put("/variables/{key}")
    def config_variable(game_id: UUID, key: str, body: VariableSpec, principal: Current):
        if key != body.key:
            raise HTTPException(400, "The key in the address and the body differ")
        return remote_config.save_variable(storage, str(game_id), body, principal.email)

    @router.delete("/variables/{key}", status_code=204)
    def config_variable_archive(game_id: UUID, key: str, principal: Manager):
        remote_config.archive_variable(storage, str(game_id), key, principal.email)

    @router.post("/overrides", status_code=201)
    def config_override_add(game_id: UUID, body: OverrideIn, principal: Current):
        return remote_config.save_override(storage, str(game_id), body, principal.email)

    @router.put("/overrides/{override_id}")
    def config_override(game_id: UUID, override_id: UUID, body: OverrideIn, principal: Current):
        return remote_config.save_override(
            storage, str(game_id), body, principal.email, str(override_id)
        )

    @router.delete("/overrides/{override_id}", status_code=204)
    def config_override_delete(game_id: UUID, override_id: UUID, principal: Current):
        remote_config.delete_override(storage, str(game_id), str(override_id), principal.email)

    @router.put("/override-order")
    def config_override_order(game_id: UUID, body: OverrideOrder, principal: Current):
        return remote_config.order_overrides(storage, str(game_id), body.ids, principal.email)

    @router.post("/publish")
    def config_publish(game_id: UUID, body: Publish, principal: Manager):
        return remote_config.publish(
            storage, str(game_id), principal.email, body.note, body.expected_version
        )

    @router.get("/versions")
    def config_versions(game_id: UUID, principal: Current):
        usage.mark("registry")
        return remote_config.versions(storage, str(game_id))

    @router.post("/rollback")
    def config_rollback(game_id: UUID, body: Rollback, principal: Manager):
        return remote_config.rollback(
            storage, str(game_id), body.version, principal.email, body.note
        )

    @router.put("/settings")
    def config_settings(game_id: UUID, body: GameSettingsIn, principal: Manager):
        changes = body.model_dump(exclude_none=True)
        if {"ai_mode", "agent_runs_per_day"} & set(changes) and not principal.is_admin:
            raise HTTPException(403, "Only the admin can change what the AI may do")
        return remote_config.save_settings(storage, str(game_id), changes, principal.email)

    @router.get("/audit")
    def config_audit(game_id: UUID, principal: Current, target: str | None = None):
        usage.mark("registry")
        return remote_config.audit_log(storage, str(game_id), target=target)

    @router.get("/health")
    def config_health(game_id: UUID, principal: Current, days: int = Query(7, ge=1, le=30)):
        usage.mark("raw")
        return remote_config.health(storage, str(game_id), days)

    @router.post("/requests", status_code=201)
    def config_request(game_id: UUID, body: VariableRequestIn, principal: Current):
        return remote_config.request_variable(storage, str(game_id), body, principal.email)

    @router.post("/requests/{request_id}/decision")
    def config_request_decision(
        game_id: UUID, request_id: UUID, body: RequestDecision, principal: Manager
    ):
        return remote_config.decide_request(
            storage, str(game_id), str(request_id), body, principal.email
        )

    api.include_router(router)
