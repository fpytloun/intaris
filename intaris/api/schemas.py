"""Pydantic request/response models for the REST API."""

from __future__ import annotations

from typing import Any, Literal  # noqa: TC003

from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from intaris.workflow_scope import WorkflowStep

# ── Evaluate ──────────────────────────────────────────────────────────


class EvaluationExtensions(BaseModel):
    evaluation_policy_version: Literal["legacy", "hybrid_v1"] | None = None
    logical_call_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_policy_revision: int | None = Field(default=None, ge=1)
    expected_policy_hash: str | None = Field(default=None, min_length=64, max_length=64)
    controller_context: dict[str, str] | None = None


class EvaluateRequest(EvaluationExtensions):
    """Request to evaluate a tool call for safety."""

    process_scope: dict[str, Any] | None = None
    session_id: str = Field(..., description="Session identifier")
    agent_id: str | None = Field(None, description="Agent identifier")
    tool: str = Field(..., description="Tool name (e.g., 'bash', 'edit')")
    minimum_outcome: Literal["deny", "escalate", "approve"] | None = None
    approval_call_id: str | None = None
    args: dict[str, Any] = Field(default_factory=dict, description="Tool arguments")
    context: dict[str, Any] | None = Field(
        None, description="Optional additional context"
    )
    intention_pending: bool = Field(
        False,
        description=(
            "Deprecated — no longer used. The server now tracks user "
            "message arrival times internally. Kept for backward "
            "compatibility with existing clients."
        ),
    )

    @field_validator("args", "context")
    @classmethod
    def _validate_payload_sizes(
        cls, value: dict | None, info: ValidationInfo
    ) -> dict | None:
        """Keep existing limits, reporting the failing field and exact size."""
        import json

        if value is None:
            return value
        size = len(json.dumps(value, separators=(",", ":"), default=str))
        limit = 65536 if info.field_name == "args" else 8192
        if size > limit:
            raise PydanticCustomError(
                f"{info.field_name}_too_large",
                "Serialized {field} exceeds limit ({size} > {limit} characters)",
                {"field": info.field_name, "size": size, "limit": limit},
            )
        return value


class EvaluateResponse(BaseModel):
    """Response from tool call evaluation."""

    call_id: str = Field(..., description="Unique call identifier")
    raw_decision: str | None = Field(None, exclude_if=lambda value: value is None)
    effective_decision: str | None = Field(None, exclude_if=lambda value: value is None)
    maximum_outcome: Literal["deny", "escalate", "approve"] | None = Field(
        None, exclude_if=lambda value: value is None
    )
    outcome_override: str | None = Field(None, exclude_if=lambda value: value is None)
    minimum_outcome: Literal["deny", "escalate", "approve"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    decision: Literal["approve", "deny", "escalate"] = Field(
        ..., description="Evaluation decision"
    )
    reasoning: str | None = Field(None, description="Decision reasoning")
    risk: str | None = Field(None, description="Risk level")
    path: str = Field(..., description="Evaluation path: fast, critical, or llm")
    latency_ms: int = Field(..., description="Evaluation latency in ms")
    evaluation_metadata: dict[str, Any] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Opt-in non-sensitive evaluator probabilities and usage.",
    )
    injection_detected: bool = Field(
        False,
        description=(
            "Whether prompt injection patterns were detected in the tool "
            "arguments or session intention during evaluation."
        ),
    )
    session_status: str | None = Field(
        None,
        description=(
            "Session status when evaluation is denied due to session state "
            "(suspended, terminated, completed). Allows clients to "
            "distinguish deny reasons and react accordingly."
        ),
    )
    status_reason: str | None = Field(
        None,
        description="Reason for session suspension/termination (if applicable)",
    )


# ── Intention / Session ───────────────────────────────────────────────


class SessionPolicy(BaseModel):
    read_only_required: bool | None = Field(default=None, strict=True)
    minimum_outcome: Literal["deny", "escalate", "approve"] | None = None
    """Typed session policy with known keys only.

    Prevents arbitrary JSON keys from being serialized into LLM prompts,
    which could be used for prompt injection attacks.
    """

    evaluation_policy_version: Literal["legacy", "hybrid_v1"] | None = None
    profile: Literal["strict", "balanced", "bounded_autonomy"] | None = None
    rules: list[dict[str, Any]] | None = None
    intention_gate: Literal["disabled", "jev"] | None = None
    # "independent": a child that runs its own task (e.g. a background hook)
    # under its parent's authority; its intention is not compared with the
    # parent's. Inherited policy restrictions still apply.
    parent_alignment: Literal["required", "independent"] | None = None
    maximum_outcome: Literal["deny", "escalate", "approve"] | None = Field(
        None, description="Maximum evaluated enforcement severity; request minimum wins"
    )
    allow_tools: list[str] | None = Field(
        None, description="Glob patterns for tools to auto-allow"
    )
    deny_tools: list[str] | None = Field(
        None, description="Glob patterns for tools to auto-deny"
    )
    allow_commands: list[str] | None = Field(
        None, description="Glob patterns for bash commands to auto-allow"
    )
    deny_commands: list[str] | None = Field(
        None, description="Glob patterns for bash commands to auto-deny"
    )
    allow_paths: list[str] | None = Field(
        None, description="Glob patterns for filesystem paths to allow"
    )
    deny_paths: list[str] | None = Field(
        None, description="Glob patterns for filesystem paths to deny"
    )
    allow_policies: list[str | dict[str, Any]] | None = Field(
        None,
        description="Human-readable session allowances or structured policy objects",
    )
    deny_policies: list[str | dict[str, Any]] | None = Field(
        None,
        description="Human-readable hard session restrictions or structured policy objects",
    )
    interaction_mode: str | None = Field(
        None, description="Caller interaction mode, used for judge resolution policy"
    )
    judge: dict[str, Any] | None = Field(
        None, description="Judge resolution policy for this session"
    )

    model_config = {"extra": "ignore"}


class IntentionRequest(BaseModel):
    """Request to declare a session intention."""

    session_id: str = Field(..., description="Session identifier")
    expected_policy_revision: int | None = Field(default=None, ge=0)
    intention: str | None = Field(
        None, max_length=500, description="Declared session purpose"
    )
    workflow_step: WorkflowStep | None = None
    analytics_enabled: StrictBool = True
    guardrails_enabled: StrictBool = True

    @model_validator(mode="after")
    def validate_declaration(self):
        if self.workflow_step is None:
            if self.intention is None:
                raise ValueError("intention is required for session creation")
        elif self.workflow_step.session_id != self.session_id or (
            self.model_fields_set - {"session_id", "workflow_step"}
        ):
            raise ValueError(
                "workflow_step must be declaration-only for the same session"
            )
        return self

    title: str | None = Field(
        None,
        max_length=120,
        description="Short topic label for the session (≤50 chars recommended)",
    )
    details: dict[str, Any] | None = Field(
        None, description="Session details (repo, branch, constraints)"
    )
    policy: dict[str, Any] | SessionPolicy | None = Field(
        None, description="Session policy (custom rules)"
    )
    parent_session_id: str | None = Field(
        None, description="Parent session ID for continuation chains"
    )

    @model_validator(mode="after")
    def _normalize_policy(self) -> IntentionRequest:
        """Validate and normalize policy to a plain dict with known keys.

        Accepts either a SessionPolicy or a raw dict. Unknown keys are
        silently dropped (SessionPolicy has ``extra="ignore"``). The
        result is always stored as a plain dict for downstream
        compatibility with the classifier and evaluator.
        """
        if isinstance(self.policy, dict):
            from intaris.policy_activation import default_version

            if (
                self.policy.get("evaluation_policy_version", default_version())
                == "hybrid_v1"
            ):
                unknown = set(self.policy) - set(SessionPolicy.model_fields)
                if unknown:
                    raise ValueError(f"Unknown hybrid policy fields: {sorted(unknown)}")
            validated = SessionPolicy(**self.policy)
            self.policy = validated.model_dump(exclude_none=True)
        elif isinstance(self.policy, SessionPolicy):
            self.policy = self.policy.model_dump(exclude_none=True)
        return self


class IntentionResponse(BaseModel):
    """Response from intention declaration."""

    ok: bool = True
    analytics_enabled: bool | None = Field(default=None, exclude_if=lambda v: v is None)
    guardrails_enabled: bool | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    declaration_digest: str | None = Field(default=None, exclude_if=lambda v: v is None)
    admission_revision: int | None = Field(default=None, exclude_if=lambda v: v is None)
    policy_revision: int | None = Field(default=None, exclude_if=lambda v: v is None)
    state_revision: int | None = Field(default=None, exclude_if=lambda v: v is None)
    policy_hash: str | None = Field(default=None, exclude_if=lambda v: v is None)
    active_policy: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class SessionResponse(BaseModel):
    """Session details response."""

    session_id: str
    analytics_enabled: bool = True
    guardrails_enabled: bool = True
    user_id: str
    agent_id: str | None = None
    title: str | None = None
    intention: str
    intention_profile: dict[str, Any] | None = None
    details: dict[str, Any] | None = None
    policy: dict[str, Any] | None = None
    policy_revision: int = 1
    state_revision: int = 1
    policy_hash: str | None = None
    active_policy: dict[str, Any] | None = None
    advisory_clauses: list[dict[str, Any]] | None = None
    total_calls: int = 0
    approved_count: int = 0
    denied_count: int = 0
    escalated_count: int = 0
    status: str = "active"
    status_reason: str | None = None
    last_activity_at: str | None = None
    parent_session_id: str | None = None
    summary_count: int = 0
    last_alignment: str | None = None
    created_at: str
    updated_at: str

    @field_validator("intention_profile", mode="before")
    @classmethod
    def _present_intention_profile(cls, value):
        """Expose the read-only view without changing persisted evidence bytes."""
        import json

        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                return None
        if not isinstance(value, dict) or not isinstance(value.get("items"), list):
            return None
        sources = value.get("sources") or []
        validation = value.get("validation") or {}
        current = value.get("current", [])
        if (
            not isinstance(sources, list)
            or not isinstance(validation, dict)
            or not isinstance(current, list)
            or not all(
                isinstance(item, dict)
                and all(
                    isinstance(item.get(k), str) for k in ("kind", "quote", "status")
                )
                and isinstance(item.get("source_ref", ""), str)
                for item in value["items"]
            )
        ):
            return None
        numbers = {
            source["ref"]: index
            for index, source in enumerate(sources, 1)
            if isinstance(source, dict) and isinstance(source.get("ref"), str)
        }
        return {
            "version": value.get("version"),
            "available": value.get("available", False),
            "items": [
                {
                    **{
                        k: item[k]
                        for k in ("kind", "quote", "status", "approves")
                        if k in item
                    },
                    "msg": numbers.get(item.get("source_ref"), item.get("msg")),
                }
                for item in value["items"]
                if isinstance(item, dict)
            ],
            "current": current,
            "validation": {
                k: validation.get(k, [] if k == "drop_reasons" else 0)
                for k in ("dropped", "dropped_current", "drop_reasons")
            },
        }


# ── Decision ──────────────────────────────────────────────────────────


class DecisionRequest(BaseModel):
    """Request to resolve an escalated tool call."""

    call_id: str = Field(..., description="Call ID to resolve")
    decision: Literal["approve", "deny"] = Field(..., description="User decision")
    note: str | None = Field(None, description="Optional user note")


class DecisionResponse(BaseModel):
    """Response from decision resolution."""

    ok: bool = True


# ── Audit ─────────────────────────────────────────────────────────────


class AuditRecord(BaseModel):
    """Single audit log record.

    Supports multiple record types:
    - tool_call: Standard tool call evaluation (tool, args_redacted, classification set).
    - reasoning: Agent reasoning checkpoint (content set, tool/args null).
    - checkpoint: Periodic agent state checkpoint (content set, tool/args null).
    """

    id: str
    call_id: str | None = None
    record_type: str = "tool_call"
    source: Literal["evaluation", "event"] = "evaluation"
    user_id: str
    session_id: str
    agent_id: str | None = None
    timestamp: str
    tool: str | None = None
    args_redacted: dict[str, Any] | None = None
    content: str | None = None
    classification: str | None = None
    evaluation_path: str | None = None
    decision: str | None = None
    raw_decision: str | None = None
    effective_decision: str | None = None
    maximum_outcome: str | None = None
    minimum_outcome: str | None = None
    outcome_override: str | None = None
    risk: str | None = None
    reasoning: str | None = None
    latency_ms: int | None = None
    event_source: str | None = None
    seq: int | None = None
    is_error: bool | None = None
    duration_ms: int | None = None
    audit_call_id: str | None = None
    intention: str | None = None
    injection_detected: bool = False
    user_decision: str | None = None
    user_note: str | None = None
    resolved_at: str | None = None
    resolved_by: str | None = None
    judge_reasoning: str | None = None
    judge_decision: str | None = None
    judge_risk: str | None = None
    evaluation_metadata: dict[str, Any] | None = None


class AuditListResponse(BaseModel):
    """Paginated audit log response."""

    items: list[AuditRecord]
    total: int
    page: int
    pages: int


# ── Session List ──────────────────────────────────────────────────────


class SessionListResponse(BaseModel):
    """Paginated session list response."""

    items: list[SessionResponse]
    total: int
    page: int
    pages: int


class StatusUpdateRequest(BaseModel):
    """Request to update session status."""

    status: Literal["active", "idle", "completed", "suspended", "terminated"] = Field(
        ..., description="New session status"
    )
    status_reason: str | None = Field(
        None,
        max_length=500,
        description="Machine-readable reason for the status change (e.g. source_status=failed).",
    )


class StatusUpdateResponse(BaseModel):
    """Response from session status update."""

    ok: bool = True


class SessionUpdateRequest(BaseModel):
    """Request to update session fields (intention, details, policy)."""

    intention: str | None = Field(None, max_length=500, description="Updated intention")
    analytics_enabled: StrictBool | None = None
    guardrails_enabled: StrictBool | None = None
    expected_policy_revision: int | None = Field(default=None, ge=1)
    details: dict[str, Any] | None = Field(None, description="Updated session details")
    policy: dict[str, Any] | SessionPolicy | None = Field(
        None, description="Updated session policy"
    )

    @model_validator(mode="after")
    def _normalize_policy(self) -> SessionUpdateRequest:
        if isinstance(self.policy, dict):
            # Keep raw keys until the store knows the persisted session version.
            # Legacy normalization still happens at the API boundary below.
            SessionPolicy(**self.policy)
        elif isinstance(self.policy, SessionPolicy):
            self.policy = self.policy.model_dump(exclude_none=True)
        return self


# ── Error ─────────────────────────────────────────────────────────────


class ErrorResponse(BaseModel):
    """Error response."""

    error: str
    detail: str | None = None


# ── Behavioral Analysis ───────────────────────────────────────────────


class ReasoningRequest(BaseModel):
    """Request to submit agent reasoning."""

    session_id: str = Field(..., description="Session identifier")
    content: str = Field(
        "",
        max_length=65536,
        description="Agent reasoning text. Required when from_events is false.",
    )
    context: str | None = Field(
        None,
        max_length=65536,
        description=(
            "Optional conversational context (e.g., assistant's last response) "
            "to help interpret short user replies like 'ok, do it'. "
            "Used for intention generation and stored in the audit log "
            "for judge evaluation context."
        ),
    )
    from_events: bool = Field(
        False,
        description=(
            "Resolve content and context from the session's event store "
            "instead of the request body. When true, reads the latest "
            "user_message as content and the latest assistant_message as "
            "context. Useful when the client already recorded events and "
            "wants to trigger intention update without re-sending data."
        ),
    )
    wait_for_intention: bool = Field(
        False,
        description=(
            "When true, wait briefly for the async intention update triggered by a user "
            "message before returning. Intended for bootstrap flows only."
        ),
    )
    wait_timeout_ms: int | None = Field(
        None,
        ge=1,
        le=10000,
        description="Optional timeout override for wait_for_intention in milliseconds.",
    )

    @model_validator(mode="after")
    def _validate_from_events(self) -> ReasoningRequest:
        if self.from_events and self.content:
            raise ValueError("content must be empty when from_events is true")
        if not self.from_events and not self.content:
            raise ValueError("content is required when from_events is false")
        return self


class ReasoningResponse(BaseModel):
    """Response from reasoning submission."""

    ok: bool = True
    call_id: str = Field(..., description="Audit record call_id")
    intention: str | None = Field(
        None, description="Latest generated session intention, if available."
    )
    title: str | None = Field(
        None, description="Latest generated session title, if available."
    )
    updated_at: str | None = Field(
        None, description="Session updated_at timestamp for freshness checks."
    )


class CheckpointRequest(BaseModel):
    """Request to submit agent checkpoint."""

    session_id: str = Field(..., description="Session identifier")
    content: str = Field(..., max_length=65536, description="Agent checkpoint text")


class CheckpointResponse(BaseModel):
    """Response from checkpoint submission."""

    ok: bool = True
    call_id: str = Field(..., description="Audit record call_id")


class AgentSummaryRequest(BaseModel):
    """Request to submit agent-reported summary."""

    summary: str = Field(
        ..., max_length=65536, description="Agent's summary of the session"
    )


class AgentSummaryResponse(BaseModel):
    """Response from agent summary submission."""

    ok: bool = True


class SummaryTriggerResponse(BaseModel):
    """Response from manual summary trigger."""

    ok: bool = True
    task_id: str | None = Field(None, description="Enqueued task ID")


class BackfillSummariesResponse(BaseModel):
    """Response from summary backfill trigger."""

    enqueued: int = Field(description="Number of summary tasks enqueued")
    skipped: int = Field(description="Number of sessions skipped (duplicate pending)")
    skipped_disabled: int = 0


class TaskStatusResponse(BaseModel):
    """Task queue status counts."""

    pending: int = 0
    running: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0


class SessionSummaryRecord(BaseModel):
    """Intaris-generated session summary."""

    id: str
    session_id: str
    window_start: str
    window_end: str
    trigger: str
    summary_type: str = "window"
    summary: str
    tools_used: list[str] | None = None
    intent_alignment: str
    risk_indicators: list[dict[str, Any]] | None = None
    call_count: int
    approved_count: int = 0
    denied_count: int = 0
    escalated_count: int = 0
    created_at: str
    evidence_metadata: dict[str, Any] | None = None


class AgentSummaryRecord(BaseModel):
    """Agent-reported summary."""

    id: str
    session_id: str
    summary: str
    created_at: str


class SessionSummariesResponse(BaseModel):
    """Combined summaries for a session."""

    intaris_summaries: list[SessionSummaryRecord]
    analytics_enabled: bool = True
    agent_summaries: list[AgentSummaryRecord]


class AnalysisTriggerResponse(BaseModel):
    """Response from manual analysis trigger."""

    ok: bool = True
    task_id: str | None = Field(None, description="Enqueued task ID")
    enqueued: int = Field(0, description="Number of analysis tasks enqueued")
    reason: str | None = None


class AnalysisRecord(BaseModel):
    """Cross-session behavioral analysis result."""

    id: str
    agent_id: str | None = None
    analysis_type: str
    sessions_scope: list[str] | None = None
    risk_level: int
    findings: list[dict[str, Any]]
    recommendations: list[dict[str, Any]] | None = None
    created_at: str
    evidence_metadata: dict[str, Any] | None = None


class AnalysisListResponse(BaseModel):
    """Paginated analysis list response."""

    items: list[AnalysisRecord]
    total: int
    page: int
    pages: int


class ProfileResponse(BaseModel):
    """Behavioral risk profile for a user+agent."""

    user_id: str
    agent_id: str | None = None
    risk_level: int = 1
    active_alerts: list[dict[str, Any]] | None = None
    context_summary: str | None = None
    profile_version: int = 0
    updated_at: str | None = None


# ── Session Events (Recording) ────────────────────────────────────────


class SessionEvent(BaseModel):
    """A single session event for recording."""

    type: str = Field(
        ...,
        description=(
            "Canonical event type: message, system_message, developer_message, "
            "user_message, assistant_message, context_snapshot, tool_call, "
            "tool_result, evaluation, delegation, compaction_summary, part, "
            "lifecycle, checkpoint, reasoning, transcript"
        ),
    )
    data: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Event payload (client-native for reconstruction). Cognis message "
            "events store role/content/content_type/source/turn_id/position/hash "
            "inside this object. user_message.intention_eligible must be boolean "
            "and defaults to true. context_snapshot stores entries/extras/captured_at."
        ),
        json_schema_extra={"maxProperties": 200},
    )

    @model_validator(mode="after")
    def _validate_data_size(self) -> SessionEvent:
        """Reject invalid or oversized event payloads."""
        import json

        if self.type == "user_message" and "intention_eligible" in self.data:
            if not isinstance(self.data["intention_eligible"], bool):
                raise ValueError(
                    "user_message data.intention_eligible must be a boolean"
                )

        raw = json.dumps(self.data, separators=(",", ":"))
        if len(raw) > 1_048_576:  # 1 MB
            raise ValueError("Event data payload exceeds 1 MB limit")
        return self


class EventAppendResponse(BaseModel):
    """Response from appending events."""

    ok: bool = True
    count: int = Field(..., description="Number of events appended")
    first_seq: int = Field(..., description="First assigned sequence number")
    last_seq: int = Field(..., description="Last assigned sequence number")


class EventHistoryGap(BaseModel):
    """An unavailable range in the durable event history."""

    from_seq: int = Field(..., ge=1, description="First unavailable sequence number")
    to_seq: int = Field(..., ge=1, description="Last unavailable sequence number")
    reason: Literal["retention", "internal_gap"] = Field(
        ..., description="Why the event range is unavailable"
    )


class EventReadResponse(BaseModel):
    """Response from reading events."""

    events: list[dict[str, Any]] = Field(
        default_factory=list, description="Events ordered by seq"
    )
    last_seq: int = Field(
        0, description="Authoritative durable event sequence high-water"
    )
    first_available_seq: int | None = Field(
        None, description="First sequence number still available, if any"
    )
    history_gap: EventHistoryGap | None = Field(
        None, description="Earliest unavailable durable sequence range, if any"
    )
    has_more: bool = Field(False, description="Whether more events exist")
