import uuid

from sqlalchemy import Float, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.mixins import TimestampMixin, UUIDPkMixin

# Internal, operator-facing telemetry rows (one per call -- see
# app/voice/audio_input_observer.py) that share this table and its write
# path but are NOT guard/validator firings. Excluded from the host-facing
# quality-event analytics so a per-call telemetry row can't dominate a
# host's "most frequent" breakdown or inflate its trend counts.
AUDIO_INPUT_TELEMETRY_RULE = "audio_input_telemetry"
# Per-call usage/performance summary (app/voice/call_metrics.py).
CALL_METRICS_RULE = "call_metrics"
# Per-call scorecard (app/services/call_scorecard.py): what went wrong on this call, if anything.
CALL_SCORECARD_RULE = "call_scorecard"
# Tenant-isolation events (app/services/property_scope.py): a tool was handed another host's property, or the
# agent's spoken reply named one. Operator-only: the payload names a property the host does not own, so it
# must never reach a host-facing analytics query.
# An escalation ticket that could not be raised (app/services/escalation_failure.py).
ESCALATION_FAILURE_RULE = "escalation_failure"
# A WhatsApp Mira tried to send during a call that still failed after retries (platform health, admin side).
WHATSAPP_FAILURE_RULE = "whatsapp_failure"
PROPERTY_ACCESS_DENIED_RULE = "property_access_denied"
PROPERTY_SCOPE_LEAK_RULE = "property_scope_leak"
INTERNAL_TELEMETRY_RULES = frozenset(
    {
        AUDIO_INPUT_TELEMETRY_RULE,
        CALL_METRICS_RULE,
        CALL_SCORECARD_RULE,
        ESCALATION_FAILURE_RULE,
        WHATSAPP_FAILURE_RULE,
        PROPERTY_ACCESS_DENIED_RULE,
        PROPERTY_SCOPE_LEAK_RULE,
    }
)


class CallQualityEvent(UUIDPkMixin, TimestampMixin, Base):
    """Persisted copy of one ValidationResult (app/voice/conversation_quality.py)
    recorded during a call. Written once, after the call ends, from
    on_pipeline_finished (app/voice/pipeline.py) -- never read back into a
    live call. Purely for cross-call aggregation/analytics (see
    call_service.record_quality_events and the docs/tasks/
    building-intelligence.md task list this belongs to); does not change
    ConversationQuality's own in-memory, per-call, non-persisted behavior.
    """

    __tablename__ = "call_quality_events"
    __table_args__ = (
        Index("ix_call_quality_events_call_session_id", "call_session_id"),
        Index("ix_call_quality_events_rule_severity", "rule", "severity"),
    )

    call_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("call_sessions.id", ondelete="CASCADE")
    )

    rule: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)
    processing_time_ms: Mapped[float] = mapped_column(Float, nullable=False)
    # Mirrors ValidationResult.metadata -- not named `metadata`, which is a
    # reserved attribute name on SQLAlchemy declarative models.
    metadata_json: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
