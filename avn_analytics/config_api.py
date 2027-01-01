"""Admin routes for Remote Config, under /v1/games/{game_id}/remote-config.

Anyone who can see a game may read these pages and save drafts (variables, overrides,
requests). Publishing, restoring a version, removing a variable, settings and deciding a
request need a lead or an admin; what the AI may do needs an admin. A game without the feature
answers 404 (features.py).
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from . import (
    audiences,
    experiment_ai,
    experiment_queue,
    experiments,
    features,
    remote_config,
    remote_config_stats,
    usage,
)
from .experiment_models import (
    AudienceIn,
    AudiencePreview,
    ExperimentAction,
    ExperimentExtend,
    ExperimentIn,
    ExperimentStart,
    GameProfileIn,
    GameSettingsIn,
    GoalIn,
    LearningIn,
    MetricName,
    OverrideIn,
    OverrideOrder,
    PlanQuery,
    ProposalDecision,
    Publish,
    QueueOrder,
    RequestDecision,
    Rollback,
    ShipDecision,
    VariableRequestIn,
    VariableSpec,
)
from .readcache import AdminRoute


class EstimateQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    variable: Annotated[str, Field(min_length=1, max_length=64)]
    metric: MetricName
    change: Annotated[str, Field(max_length=200)] = ""
    audience_id: str | None = None


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: Annotated[str, Field(max_length=1000)] = "Review the goals and the running tests."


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

    @router.get(config + "/stats")
    def config_stats(game_id: UUID, principal: Current, days: int = Query(7, ge=1, le=90)):
        usage.mark("raw")
        return remote_config_stats.read(storage, str(game_id), days)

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

    # Before /experiments/{experiment_id}: "queue" is never a test's id (they start with e + hex).
    @router.put(base + "/experiments/queue")
    def experiment_queue_order(game_id: UUID, body: QueueOrder, principal: Manager):
        return experiment_queue.reorder(storage, str(game_id), body.ids, principal.email)

    @router.get(base + "/experiments/queue/plan")
    def experiment_queue_plan(game_id: UUID, principal: Current):
        return experiment_queue.plan(storage, str(game_id))

    @router.post(base + "/experiments/{experiment_id}/queue")
    def experiment_queue_add(game_id: UUID, experiment_id: str, principal: Manager):
        return experiment_queue.add(storage, str(game_id), experiment_id, principal.email)

    @router.delete(base + "/experiments/{experiment_id}/queue")
    def experiment_queue_remove(game_id: UUID, experiment_id: str, principal: Manager):
        return experiment_queue.remove(storage, str(game_id), experiment_id, principal.email)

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
            storage,
            str(game_id),
            body,
            principal.email,
            experiment_id=experiment_id,
            manages=manages(principal, game_id),
        )

    @router.delete(base + "/experiments/{experiment_id}", status_code=204)
    def experiment_delete(game_id: UUID, experiment_id: str, principal: Current):
        experiments.delete_draft(
            storage,
            str(game_id),
            experiment_id,
            principal.email,
            manages=manages(principal, game_id),
        )

    @router.post(base + "/experiments/{experiment_id}/start")
    def experiment_start(
        game_id: UUID, experiment_id: str, body: ExperimentStart, principal: Manager
    ):
        return experiments.start(
            storage,
            str(game_id),
            experiment_id,
            principal.email,
            note=body.note,
            split=body.split,
        )

    @router.post(base + "/experiments/{experiment_id}/extend")
    def experiment_extend(
        game_id: UUID, experiment_id: str, body: ExperimentExtend, principal: Manager
    ):
        return experiments.extend(
            storage, str(game_id), experiment_id, body.max_days, principal.email, body.why
        )

    @router.get(base + "/experiments/{experiment_id}/room")
    def experiment_room(game_id: UUID, experiment_id: str, principal: Current):
        """Whether a draft can start beside the running tests, or the split that would let it."""
        return experiments.room(storage, str(game_id), experiment_id)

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

    def can_see(principal):
        return lambda game_id: accounts.can_see_game(principal, str(game_id))

    # ---- goals, inbox, learnings, profile, estimates, planner runs

    @router.get(base + "/experiment-goals")
    def goal_list(game_id: UUID, principal: Current, progress: bool = False):
        return experiment_ai.goals(storage, str(game_id), progress=progress)

    @router.post(base + "/experiment-goals", status_code=201)
    def goal_add(game_id: UUID, body: GoalIn, principal: Manager):
        return experiment_ai.save_goal(storage, str(game_id), body, principal.email)

    @router.put(base + "/experiment-goals/{goal_id}")
    def goal_update(game_id: UUID, goal_id: UUID, body: GoalIn, principal: Manager):
        return experiment_ai.save_goal(storage, str(game_id), body, principal.email, str(goal_id))

    @router.delete(base + "/experiment-goals/{goal_id}", status_code=204)
    def goal_delete(game_id: UUID, goal_id: UUID, principal: Manager):
        experiment_ai.delete_goal(storage, str(game_id), str(goal_id), principal.email)

    @router.get(base + "/experiment-inbox")
    def inbox(game_id: UUID, principal: Current, all: bool = False):  # noqa: A002
        return experiment_ai.inbox(storage, str(game_id), include_decided=all)

    @router.post(base + "/experiment-inbox/{proposal_id}/decision")
    def inbox_decide(game_id: UUID, proposal_id: UUID, body: ProposalDecision, principal: Manager):
        return experiment_ai.decide_proposal(
            storage, str(game_id), str(proposal_id), body, principal.email
        )

    @router.delete(base + "/experiment-inbox/{proposal_id}", status_code=204)
    def inbox_withdraw(game_id: UUID, proposal_id: UUID, principal: Manager):
        experiment_ai.withdraw(storage, str(game_id), str(proposal_id), principal.email)

    @router.get(base + "/game-profile")
    def profile_read(game_id: UUID, principal: Current):
        return experiment_ai.profile(storage, str(game_id))

    @router.put(base + "/game-profile")
    def profile_save(game_id: UUID, body: GameProfileIn, principal: Manager):
        return experiment_ai.save_profile(storage, str(game_id), body, principal.email)

    @router.get(base + "/learnings")
    def learning_list(
        game_id: UUID,
        principal: Current,
        variable: str | None = None,
        search: Annotated[str | None, Query(max_length=200)] = None,
        min_similarity: float = Query(0.3, ge=0, le=1),
    ):
        return experiment_ai.learnings(
            storage,
            str(game_id),
            can_see(principal),
            variable=variable,
            search=search,
            min_similarity=min_similarity,
        )

    @router.post(base + "/learnings", status_code=201)
    def learning_add(game_id: UUID, body: LearningIn, principal: Current):
        return experiment_ai.add_learning(storage, str(game_id), body, principal.email)

    @router.delete(base + "/learnings/{learning_id}", status_code=204)
    def learning_delete(game_id: UUID, learning_id: UUID, principal: Manager):
        experiment_ai.delete_learning(
            storage, str(learning_id), principal.email, can_see(principal), game_id=str(game_id)
        )

    @router.post(base + "/learnings/estimate")
    def learning_estimate(game_id: UUID, body: EstimateQuery, principal: Current):
        return experiment_ai.estimate(
            storage,
            str(game_id),
            can_see(principal),
            variable=body.variable,
            metric=body.metric,
            change=body.change,
            audience_id=body.audience_id,
        )

    @router.get(base + "/planner-runs")
    def planner_runs(game_id: UUID, principal: Current):
        return {
            "enabled": True,  # the planner runs for any game with the feature on
            "runs": experiment_ai.tasks(storage, str(game_id)),
        }

    @router.post(base + "/planner-runs", status_code=202)
    def planner_run(game_id: UUID, body: RunRequest, principal: Manager) -> dict[str, Any]:
        task_id = experiment_ai.trigger(storage, str(game_id), "manual", body.message)
        if task_id is None:
            raise HTTPException(
                409, "Set this game's AI to “propose” first, or wait for the queued run"
            )
        return {"id": task_id}

    api.include_router(router)
