import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.common import DateRange, date_range_query, get_owned_property, owned_property_ids
from app.auth.dependencies import get_current_user
from app.database import get_db
from app.models.call_session import CallSession
from app.models.lead import Lead
from app.models.notification import Notification
from app.models.property import Property
from app.models.user import User
from app.schemas.objection_analytics import ObjectionConversionAnalyticsOut
from app.services import analytics_service, call_service, lead_service
from app.services.call_service import BROWSER_TEST_CALLER_NUMBER
from app.services.lead_temperature import WARM_OR_ABOVE
from app.utils.dates import today_ist

router = APIRouter(prefix="/analytics", tags=["analytics"])

TimeseriesMetric = Literal["total_calls", "completed_calls", "escalated_calls", "pipeline_value", "open_leads"]


@router.get("/recovery")
async def analytics_recovery(
    days: int = Query(default=30, ge=1, le=365),
    date_range: DateRange = Depends(date_range_query),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Busy Call Recovery funnel/KPIs (documentation/architecture: Phase 7).
    Read-only aggregate queries over rows Phase 3/6 already write during a
    live call/WhatsApp reply -- nothing here writes anything, subscribes to
    anything, or sits anywhere near the voice pipeline or webhook request
    path, so this can never add latency or behavior change to a real call or
    WhatsApp reply. Same query style as analytics_summary/analytics_timeseries
    above (inline ORM aggregates, no service layer -- this file has never had
    one, see its own module-level precedent).

    Every recovery row is scoped by Lead.user_id (a join through Lead), not
    property_id.in_(owned_property_ids) like escalated_calls/open_notifications
    above -- a busy_recovery_reply notification can have property_id=NULL
    when the guest's property couldn't be resolved (see
    whatsapp_reply_service._resolve_property), which would silently
    undercount under an IN-list filter the same way Notification.property_id
    IS NULL already does for Lead Agent escalations (analytics_summary's own
    comment flags this as a pre-existing gap). Lead.user_id has no such
    nullability gap -- every recovery Lead always belongs to exactly the host
    whose line was busy.
    """
    if date_range.since is not None:
        since = date_range.since
    else:
        since = datetime.now(timezone.utc) - timedelta(days=days)
    until = date_range.until

    metrics = await analytics_service.recovery_metrics(db, current_user.id, since, until)
    busy_calls = metrics["busy_calls"]
    recovered = metrics["recovered"]
    converted = metrics["converted"]
    lost = metrics["lost"]
    avg_recovery_seconds = metrics["avg_recovery_seconds"]
    avg_response_seconds = metrics["avg_response_seconds"]

    return {
        "window_days": days,
        "start_date": date_range.start_date.isoformat() if date_range.start_date else None,
        "end_date": date_range.end_date.isoformat() if date_range.end_date else None,
        "busy_calls": busy_calls,
        "recovered": recovered,
        "converted": converted,
        "lost": lost,
        # float(), not bare round() -- func.avg(func.extract(...)) comes
        # back as a Decimal, same as pipeline_value's func.sum() above; a
        # bare round(Decimal, 1) stays a Decimal, which this app's JSON
        # encoding renders as a string rather than a number.
        "avg_recovery_time_seconds": round(float(avg_recovery_seconds), 1) if avg_recovery_seconds is not None else None,
        "avg_host_response_seconds": round(float(avg_response_seconds), 1) if avg_response_seconds is not None else None,
        "recovery_rate": round(recovered / busy_calls, 3) if busy_calls else None,
        "conversion_rate": round(converted / busy_calls, 3) if busy_calls else None,
        "funnel": [
            {"stage": "busy_calls", "label": "Busy Calls", "value": busy_calls},
            {"stage": "recovered", "label": "Recovered", "value": recovered},
            {"stage": "converted", "label": "Converted", "value": converted},
        ],
    }


@router.get("/objection-insights", response_model=ObjectionConversionAnalyticsOut)
async def analytics_objection_insights(
    date_range: DateRange = Depends(date_range_query),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Conversion rate by CallSummary.objection_tags (docs/tasks/
    building-intelligence.md, Implementation 4) -- read-only, informational
    only. Deliberately has NO write path back into NegotiationRule/
    PricingRule/pricing_engine.py -- see lead_service.objection_conversion_
    analytics's own docstring for why. A host reads this and decides
    whether/how to act (e.g. editing their own NegotiationRule policy text),
    same as every other host-authored pricing/negotiation input in this
    codebase; nothing here applies a pricing change automatically.
    """
    return await lead_service.objection_conversion_analytics(db, current_user.id, date_range)


def _reporting_window(date_range: DateRange) -> tuple[date, date]:
    """Inclusive start/end days for the Analytics/Overview endpoints:
    defaults to the last 30 days ending today (IST, same as the dashboard's
    DateRangeProvider), at most a year, start <= end."""
    end = date_range.end_date or today_ist()
    start = date_range.start_date or end - timedelta(days=29)
    if start > end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "start_date must be on or before end_date")
    if (end - start).days > 365:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Date range can be at most a year")
    return start, end


@router.get("/overview")
async def analytics_overview(
    include_test_calls: bool = Query(default=False),
    date_range: DateRange = Depends(date_range_query),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """The Overview page's snapshot + "Tickets raised" in one request.
    Which numbers follow the selected dates and which are current-state is
    documented on analytics_service.overview. Defaults to the last 30 days
    (IST) when no dates are given."""
    start, end = _reporting_window(date_range)
    properties = list((await db.scalars(select(Property).where(Property.user_id == current_user.id))).all())
    scope = analytics_service.AnalyticsScope(
        host=current_user, properties=properties, start=start, end=end, include_test_calls=include_test_calls
    )
    return await analytics_service.overview(db, scope)
