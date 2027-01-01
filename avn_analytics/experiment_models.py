"""Request and stored shapes for Remote Config, audiences, experiments, goals and proposals."""

import json
import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

KEY_PATTERN = r"^[A-Za-z][A-Za-z0-9_]{0,63}$"
Key = Annotated[str, Field(pattern=KEY_PATTERN)]
Text = Annotated[str, Field(max_length=2000)]
Short = Annotated[str, Field(min_length=1, max_length=120)]
VariableType = Literal["int", "float", "bool", "string", "json"]
MAX_STRING = 1024
MAX_JSON_BYTES = 4096
MAX_ALLOWED = 50


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def check_value(kind, value, *, minimum=None, maximum=None, allowed=None):
    """The value as stored for a variable of this type, or ValueError with a plain reason."""
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("must be a whole number")
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError("must be a whole number")
            value = int(value)
        if not -(2**53) <= value <= 2**53:
            raise ValueError("is too large")
    elif kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("must be a number")
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("must be a finite number")
    elif kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("must be true or false")
    elif kind == "string":
        if not isinstance(value, str):
            raise ValueError("must be text")
        if len(value) > MAX_STRING:
            raise ValueError(f"must be at most {MAX_STRING} characters")
    elif kind == "json":
        if not isinstance(value, (dict, list)):
            raise ValueError("must be a JSON object or list")
        if len(json.dumps(value, separators=(",", ":"))) > MAX_JSON_BYTES:
            raise ValueError(f"must be at most {MAX_JSON_BYTES} bytes of JSON")
    else:
        raise ValueError("has an unknown type")
    if kind in ("int", "float"):
        if minimum is not None and value < minimum:
            raise ValueError(f"is below the minimum {minimum:g}")
        if maximum is not None and value > maximum:
            raise ValueError(f"is above the maximum {maximum:g}")
    if allowed and kind in ("int", "float", "string") and value not in allowed:
        raise ValueError("is not one of the allowed values")
    return value


class VariableSpec(Strict):
    key: Key
    type: VariableType
    default: Any
    min: float | None = None
    max: float | None = None
    allowed: list[Any] | None = Field(default=None, max_length=MAX_ALLOWED)
    live: bool = False
    description: Text = ""

    @model_validator(mode="after")
    def valid(self):
        if self.type not in ("int", "float") and (self.min is not None or self.max is not None):
            raise ValueError("Only number variables have a minimum and maximum")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("The minimum is above the maximum")
        if self.allowed is not None:
            if self.type not in ("int", "float", "string"):
                raise ValueError("Allowed values are for numbers and text")
            self.allowed = [check_value(self.type, item) for item in self.allowed] or None
        try:
            self.default = check_value(
                self.type, self.default, minimum=self.min, maximum=self.max, allowed=self.allowed
            )
        except ValueError as error:
            raise ValueError(f"The default {error}") from None
        return self


class VariableRequestIn(VariableSpec):
    where_used: Text = ""
    why: Text = ""


class RequestDecision(Strict):
    status: Literal["accepted", "declined"]
    note: Text = ""


class Targeting(Strict):
    """Who an override is for: an audience and/or simple request facts. Empty lists mean any."""

    audience_id: str | None = None
    platforms: list[Annotated[str, Field(max_length=32)]] = Field(
        default_factory=list, max_length=8
    )
    countries: list[Annotated[str, Field(min_length=2, max_length=2)]] = Field(
        default_factory=list, max_length=250
    )
    min_version: Annotated[str, Field(max_length=32)] | None = None
    max_version: Annotated[str, Field(max_length=32)] | None = None


class OverrideIn(Targeting):
    key: Key
    value: Any
    note: Text = ""
    enabled: bool = True


class OverrideOrder(Strict):
    ids: list[str] = Field(max_length=500)


class Publish(Strict):
    note: Text = ""
    expected_version: int | None = None  # refuse when someone published in between


class Rollback(Strict):
    version: int = Field(ge=1)
    note: Text = ""


class GameSettingsIn(Strict):
    # The share of a new test's players let in during its first day; 100 turns the ramp off.
    ramp_percent: int | None = Field(default=None, ge=1, le=100)
    holdout_percent: float | None = Field(default=None, ge=0, le=20)
    kill: bool | None = None
    ai_mode: Literal["off", "advise", "propose"] | None = None
    agent_runs_per_day: int | None = Field(default=None, ge=0, le=24)
    refresh_seconds: int | None = Field(default=None, ge=60, le=86_400)
    # The test queue: how many tests may run side by side, and whether it starts new ones.
    tests_at_once: int | None = Field(default=None, ge=1, le=10)
    queue_on: bool | None = None
    protect_payers: bool | None = None
    protect_new_paid_days: int | None = Field(default=None, ge=0, le=60)
    protect_countries: list[Annotated[str, Field(min_length=2, max_length=2)]] | None = Field(
        default=None, max_length=250
    )


# ---- audiences

Compare = Literal["gte", "lte"]


class NumberRange(Strict):
    min: float | None = None
    max: float | None = None

    @model_validator(mode="after")
    def ordered(self):
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("The minimum is above the maximum")
        if self.min is None and self.max is None:
            raise ValueError("Give a minimum, a maximum or both")
        return self


class EventCondition(Strict):
    event: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,79}$")]
    param: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,79}$")] | None = None
    values: list[Annotated[str, Field(max_length=128)]] = Field(default_factory=list, max_length=50)
    missing: bool = False
    min_count: int = Field(default=1, ge=1, le=1_000_000)
    days: int = Field(default=30, ge=1, le=30)
    op: Literal["eq", "neq", "contains", "gt", "gte", "lt", "lte"] = "eq"
    value: Annotated[str, Field(max_length=128)] | None = None

    @model_validator(mode="after")
    def complete(self):
        if self.op in ("eq", "neq"):
            if bool(self.param) != bool(self.values):
                raise ValueError("An is/is not test needs a parameter and at least one value")
            if self.value is not None:
                raise ValueError("Use values for is/is not tests")
        elif self.param:
            if self.values:
                raise ValueError("This operator takes one value, not a list")
            if self.value is None or not self.value.strip():
                raise ValueError("This operator needs one value")
            if self.op in ("gt", "gte", "lt", "lte"):
                try:
                    number = float(self.value)
                except ValueError:
                    raise ValueError("Numeric comparisons need a number") from None
                if not math.isfinite(number):
                    raise ValueError("Numeric comparisons need a finite number")
        elif self.values or self.value is not None:
            raise ValueError("A value needs a parameter")
        return self


class AudienceRules(Strict):
    """Static rules are checked from what the game sends when it asks for config; behaviour rules
    are worked out by the worker from each player's history (audiences.py)."""

    # static
    platforms: list[Annotated[str, Field(max_length=32)]] = Field(
        default_factory=list, max_length=8
    )
    countries: list[Annotated[str, Field(min_length=2, max_length=2)]] = Field(
        default_factory=list, max_length=250
    )
    min_version: Annotated[str, Field(max_length=32)] | None = None
    max_version: Annotated[str, Field(max_length=32)] | None = None
    device_tiers: list[Literal["low", "mid", "high"]] = Field(default_factory=list, max_length=3)
    ram_mb: NumberRange | None = None
    days_since_install: NumberRange | None = None
    # behaviour
    payer: bool | None = None
    lifetime_revenue: NumberRange | None = None  # USD, ads + banners
    level_completed: NumberRange | None = None
    active_days: NumberRange | None = None
    days_since_seen: NumberRange | None = None
    media_sources: list[Annotated[str, Field(max_length=128)]] = Field(
        default_factory=list, max_length=50
    )
    campaigns: list[Annotated[str, Field(max_length=128)]] = Field(
        default_factory=list, max_length=50
    )
    organic: bool | None = None
    events: list[EventCondition] = Field(default_factory=list, max_length=6)
    random_percent: float | None = Field(default=None, gt=0, le=100)  # a stable random slice


STATIC_RULES = (
    "platforms",
    "countries",
    "min_version",
    "max_version",
    "device_tiers",
    "ram_mb",
    "days_since_install",
    "random_percent",
)


class AudienceIn(Strict):
    name: Short
    description: Text = ""
    rules: AudienceRules
    protected: bool = False

    @field_validator("name")
    @classmethod
    def trimmed(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Give the audience a name")
        return value


class AudiencePreview(Strict):
    rules: AudienceRules


# ---- experiments

MetricName = Literal[
    "retention_d1",
    "retention_d3",
    "retention_d7",
    "retention_d14",
    "revenue_d1",
    "revenue_d3",
    "revenue_d7",
    "revenue_d14",
    "payer_d7",
    "ads_per_day",
    "sessions_per_day",
    "active_days_d7",
    "level_reached",
    "bad_exit_rate",
    "config_failure_rate",
]


class Variant(Strict):
    id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_]{1,16}$")]
    name: Annotated[str, Field(min_length=1, max_length=80)]
    weight: float = Field(default=1.0, gt=0, le=100)
    values: dict[Key, Any] = Field(default_factory=dict, max_length=20)


class Guardrail(Strict):
    metric: MetricName
    # Stop automatically when the variant is worse than control by more than this relative
    # amount (0.1 = 10%) with at least 99% chance.
    max_drop: float = Field(default=0.1, gt=0, le=1)


class ExperimentIn(Strict):
    name: Short
    hypothesis: Text = ""
    audience_id: str | None = None
    share_percent: float = Field(default=100, gt=0, le=100)
    variants: list[Variant] = Field(min_length=2, max_length=5)
    goal: MetricName
    guardrails: list[Guardrail] = Field(default_factory=list, max_length=6)
    enrol: Literal["new", "all"] = "new"
    kind: Literal["ab", "bandit"] = "ab"
    min_days: int = Field(default=7, ge=1, le=90)
    max_days: int = Field(default=42, ge=1, le=180)
    loss_threshold: float = Field(default=0.002, gt=0)  # stop when expected loss is below this
    remove_when_protected: bool = True
    # Let in players who have bought something, whom the game otherwise keeps out of tests. A test
    # aimed at an audience of buyers lets them in either way.
    include_buyers: bool = False
    # Start from what similar games' tests found (a wide prior; see experiment_ai.prior_for).
    use_learnings: bool = False

    @model_validator(mode="after")
    def valid(self):
        ids = [variant.id for variant in self.variants]
        if len(set(ids)) != len(ids):
            raise ValueError("Each variant needs its own id")
        if self.max_days < self.min_days:
            raise ValueError("The longest length is shorter than the shortest")
        keys = {key for variant in self.variants for key in variant.values}
        if not keys:
            raise ValueError("A test needs at least one variable with different values")
        if self.goal in [guard.metric for guard in self.guardrails]:
            raise ValueError("The goal metric can't also be a safety check")
        return self


class ExperimentAction(Strict):
    note: Text = ""


class ExperimentStart(ExperimentAction):
    # The split the person saw and accepted ({test id: percent of players}), from /room.
    split: dict[str, float] | None = None


class ExperimentExtend(Strict):
    max_days: int = Field(ge=1, le=180)
    why: Text


class QueueOrder(Strict):
    ids: list[Annotated[str, Field(max_length=32)]] = Field(max_length=50)


class ShipDecision(Strict):
    variant: str
    audience_id: str | None = None  # ship only to this audience (an override), else new defaults
    note: Text = ""


class PlanQuery(Strict):
    goal: MetricName
    change_percent: float = Field(default=10, gt=0, le=500)
    audience_id: str | None = None
    share_percent: float = Field(default=100, gt=0, le=100)
    variants: int = Field(default=2, ge=2, le=5)
    enrol: Literal["new", "all"] = "new"
    include_buyers: bool = False
    max_days: int = Field(default=42, ge=1, le=180)  # the longest length the test would have


# ---- goals, proposals, learnings, profiles


class GoalIn(Strict):
    name: Short
    metric: MetricName
    target: float
    audience_id: str | None = None
    deadline: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None
    notes: Text = ""
    active: bool = True


ProposalKind = Literal["experiment", "decision", "config", "profile"]


class ProposalDecision(Strict):
    approve: bool
    note: Text = ""


class GameProfileIn(Strict):
    genre: Annotated[str, Field(max_length=80)] = ""
    core_loop: Annotated[str, Field(max_length=300)] = ""
    session_style: Annotated[str, Field(max_length=80)] = ""
    monetisation: Literal["ads", "purchases", "both", ""] = ""
    countries: list[Annotated[str, Field(min_length=2, max_length=2)]] = Field(
        default_factory=list, max_length=20
    )
    device_tier: Literal["low", "mid", "high", "mixed", ""] = ""
    notes: Text = ""
    similar: list[str] = Field(default_factory=list, max_length=50)  # game ids
    different: list[str] = Field(default_factory=list, max_length=50)


class LearningIn(Strict):
    summary: Annotated[str, Field(min_length=1, max_length=300)]
    variable: Key | None = None
    change: Annotated[str, Field(max_length=200)] = ""
    audience: Annotated[str, Field(max_length=200)] = ""
    effects: dict[str, float] = Field(default_factory=dict, max_length=20)  # metric -> relative
    evidence: Literal["weak", "medium", "strong"] = "weak"
    status: Literal["shipped", "rolled_back", "inconclusive", "rejected", "observation"] = (
        "observation"
    )
    experiment_id: str | None = None
    notes: Text = ""


class ConfigRequest(BaseModel):
    """What the game sends to POST /v1/config. Unknown fields are ignored (a newer SDK may add
    some), and a malformed optional part is dropped rather than failing the request."""

    model_config = ConfigDict(extra="ignore")

    user_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    device_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    session_id: Annotated[str, Field(max_length=128)] | None = None
    app_version: Annotated[str, Field(max_length=32)] | None = None
    build: Annotated[str, Field(max_length=32)] | None = None
    platform: Annotated[str, Field(max_length=32)] | None = None
    environment: Annotated[str, Field(max_length=32)] | None = None
    installed_at: Annotated[str, Field(max_length=40)] | None = None
    device: dict[str, Any] | None = None
    manifest: dict[str, Any] | None = None
    have: dict[str, Any] | None = None

    @field_validator("device", "manifest", "have", mode="before")
    @classmethod
    def optional_object(cls, value):
        return value if isinstance(value, dict) else None

    @model_validator(mode="after")
    def identity(self):
        if not self.user_id and not self.device_id:
            raise ValueError("user_id or device_id is required")
        if self.device:
            tier = self.device.get("tier")
            ram = self.device.get("ram_mb")
            self.device = {
                "tier": tier if tier in ("low", "mid", "high") else None,
                "ram_mb": ram
                if isinstance(ram, (int, float)) and not isinstance(ram, bool)
                else None,
            }
        return self


class FeatureSwitch(Strict):
    enabled: bool
