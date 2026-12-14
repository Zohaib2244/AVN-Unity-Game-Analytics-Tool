"""Admin routes for Remote Config, under /v1/games/{game_id}/remote-config.

Anyone who can see a game may read these pages and save drafts (variables, overrides,
requests). Publishing, restoring a version, removing a variable, settings and deciding a
request need a lead or an admin; what the AI may do needs an admin. A game without the feature
answers 404 (features.py).
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from . import audiences, experiments, features, remote_config, usage
from .experiment_models import (
    AudienceIn,
    AudiencePreview,
    ExperimentAction,
    ExperimentIn,
    GameSettingsIn,
    OverrideIn,
    OverrideOrder,
    PlanQuery,
    Publish,
    RequestDecision,
    Rollback,
    ShipDecision,
    VariableRequestIn,
    VariableSpec,
)
from .readcache import AdminRoute


def add_routes(api, storage, accounts, Current, Manager):  # noqa: N803 - FastAPI dependency types
    base = "/v1/games/{game_id}"
    config = base + "/remote-config"

    def gate(game_id: UUID):
        features.require(storage, str(game_id))

    # AdminRoute: a change to the config clears the game's cached reads, like any other write.
    router = APIRouter(
        dependencies=[Depends(gate)],
        route_class=AdminRoute,
    )

    @router.get(config)
    def config_overview(game_id: UUID, principal: Current):
        usage.mark("registry")
        return remote_config.overview(storage, str(game_id))

    @router.put(config + "/variables/{key}")
    def config_variable(game_id: UUID, key: str, body: VariableSpec, principal: Current):
        if key != body.key:
            raise HTTPException(400, "The key in the address and the body differ")
        return remote_config.save_variable(storage, str(game_id), body, principal.email)

    @router.delete(config + "/variables/{key}", status_code=204)
    def config_variable_archive(game_id: UUID, key: str, principal: Manager):
        remote_config.archive_variable(storage, str(game_id), key, principal.email)

    @router.post(config + "/overrides", status_code=201)
    def config_override_add(game_id: UUID, body: OverrideIn, principal: Current):
        return remote_config.save_override(storage, str(game_id), body, principal.email)

    @router.put(config + "/overrides/{override_id}")
    def config_override(game_id: UUID, override_id: UUID, body: OverrideIn, principal: Current):
        return remote_config.save_override(
            storage, str(game_id), body, principal.email, str(override_id)
        )

    @router.delete(config + "/overrides/{override_id}", status_code=204)
    def config_override_delete(game_id: UUID, override_id: UUID, principal: Current):
        remote_config.delete_override(storage, str(game_id), str(override_id), principal.email)

    @router.put(config + "/override-order")
    def config_override_order(game_id: UUID, body: OverrideOrder, principal: Current):
        return remote_config.order_overrides(storage, str(game_id), body.ids, principal.email)

    @router.post(config + "/publish")
    def config_publish(game_id: UUID, body: Publish, principal: Manager):
        return remote_config.publish(
            storage, str(game_id), principal.email, body.note, body.expected_version
        )

    @router.get(config + "/versions")
    def config_versions(game_id: UUID, principal: Current):
        usage.mark("registry")
        return remote_config.versions(storage, str(game_id))

    @router.post(config + "/rollback")
    def config_rollback(game_id: UUID, body: Rollback, principal: Manager):
        return remote_config.rollback(
            storage, str(game_id), body.version, principal.email, body.note
        )

    @router.put(config + "/settings")
    def config_settings(game_id: UUID, body: GameSettingsIn, principal: Manager):
        changes = body.model_dump(exclude_none=True)
        if {"ai_mode", "agent_runs_per_day"} & set(changes) and not principal.is_admin:
            raise HTTPException(403, "Only the admin can change what the AI may do")
        return remote_config.save_settings(storage, str(game_id), changes, principal.email)

    @router.get(config + "/audit")
    def config_audit(game_id: UUID, principal: Current, target: str | None = None):
        usage.mark("registry")
        return remote_config.audit_log(storage, str(game_id), target=target)

    @router.get(config + "/health")
    def config_health(game_id: UUID, principal: Current, days: int = Query(7, ge=1, le=30)):
        usage.mark("raw")
        return remote_config.health(storage, str(game_id), days)

    @router.post(config + "/requests", status_code=201)
    def config_request(game_id: UUID, body: VariableRequestIn, principal: Current):
        return remote_config.request_variable(storage, str(game_id), body, principal.email)

    @router.post(config + "/requests/{request_id}/decision")
    def config_request_decision(
        game_id: UUID, request_id: UUID, body: RequestDecision, principal: Manager
    ):
        return remote_config.decide_request(
            storage, str(game_id), str(request_id), body, principal.email
        )

    def manages(principal, game_id):
        workspace_id = accounts.workspace_of_game(str(game_id))
        return bool(workspace_id and principal.manages_games_in(workspace_id))

    # ---- audiences

    @router.get(base + "/audiences")
    def audience_list(game_id: UUID, principal: Current):
        protected = audiences.protected_summary(storage, str(game_id))
        return {
            "audiences": audiences.list_audiences(storage, str(game_id)),
            "protected": protected,
        }

    @router.post(base + "/audiences", status_code=201)
    def audience_add(game_id: UUID, body: AudienceIn, principal: Current):
        return audiences.save(
            storage, str(game_id), body, principal.email, manages=manages(principal, game_id)
        )

    @router.put(base + "/audiences/{audience_id}")
    def audience_update(game_id: UUID, audience_id: UUID, body: AudienceIn, principal: Current):
        return audiences.save(
            storage,
            str(game_id),
            body,
            principal.email,
            manages=manages(principal, game_id),
            audience_id=str(audience_id),
        )

    @router.delete(base + "/audiences/{audience_id}", status_code=204)
    def audience_delete(game_id: UUID, audience_id: UUID, principal: Manager):
        audiences.delete(storage, str(game_id), str(audience_id), principal.email)

    @router.post(base + "/audiences/preview")
    def audience_preview(game_id: UUID, body: AudiencePreview, principal: Current):
        return audiences.preview(storage, str(game_id), body.rules)

    # ---- tests

    @router.get(base + "/experiments")
    def experiment_list(game_id: UUID, principal: Current):
        return experiments.list_experiments(storage, str(game_id))

    @router.post(base + "/experiments", status_code=201)
    def experiment_add(game_id: UUID, body: ExperimentIn, principal: Current):
        return experiments.save(storage, str(game_id), body, principal.email)

    @router.post(base + "/experiments/plan")
    def experiment_plan(game_id: UUID, body: PlanQuery, principal: Current):
        return experiments.plan(storage, str(game_id), body)

    @router.post(base + "/experiments/alerts/seen", status_code=204)
    def experiment_alerts_seen(game_id: UUID, principal: Current):
        experiments.mark_alerts_seen(storage, str(game_id))

    @router.get(base + "/experiments/{experiment_id}")
    def experiment_read(game_id: UUID, experiment_id: str, principal: Current):
        return experiments.read(storage, str(game_id), experiment_id)

    @router.put(base + "/experiments/{experiment_id}")
    def experiment_update(
        game_id: UUID, experiment_id: str, body: ExperimentIn, principal: Current
    ):
        return experiments.save(
            storage, str(game_id), body, principal.email, experiment_id=experiment_id
        )

    @router.delete(base + "/experiments/{experiment_id}", status_code=204)
    def experiment_delete(game_id: UUID, experiment_id: str, principal: Current):
        experiments.delete_draft(storage, str(game_id), experiment_id, principal.email)

    @router.post(base + "/experiments/{experiment_id}/start")
    def experiment_start(
        game_id: UUID, experiment_id: str, body: ExperimentAction, principal: Manager
    ):
        return experiments.start(
            storage, str(game_id), experiment_id, principal.email, note=body.note
        )

    @router.post(base + "/experiments/{experiment_id}/pause")
    def experiment_pause(
        game_id: UUID, experiment_id: str, body: ExperimentAction, principal: Manager
    ):
        return experiments.pause(storage, str(game_id), experiment_id, principal.email, body.note)

    @router.post(base + "/experiments/{experiment_id}/stop")
    def experiment_stop(
        game_id: UUID, experiment_id: str, body: ExperimentAction, principal: Manager
    ):
        return experiments.stop(storage, str(game_id), experiment_id, principal.email, body.note)

    @router.post(base + "/experiments/{experiment_id}/decide")
    def experiment_decide(
        game_id: UUID, experiment_id: str, body: ShipDecision, principal: Manager
    ):
        return experiments.decide(storage, str(game_id), experiment_id, body, principal.email)

    @router.post(base + "/experiments/{experiment_id}/refresh")
    def experiment_refresh(game_id: UUID, experiment_id: str, principal: Manager):
        """Work out this test's results now instead of at the worker's next pass."""
        experiments.refresh_results(storage, str(game_id), experiment_id)
        return experiments.read(storage, str(game_id), experiment_id)

    api.include_router(router)
