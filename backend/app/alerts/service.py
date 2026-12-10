from __future__ import annotations
from datetime import date,datetime,timedelta
from statistics import mean
from sqlalchemy import desc,select
from sqlalchemy.orm import Session

from app.capacity.service import evaluate_center_capaacity
from app.models import(
    Alert,
    AlertSeverity,
    AlertStatus,
    AlertType,
    CollectionCenter,
    Forecast,
    ForecastShift,
    MilkCollection,
    OrganizationSettings,
    RiskLevel,
    Shift,
)
from app.servics.planning import computer_surplus_and_shortfall
from app.servics.seasonal import build_seasonal_summary
from app.utils.common import daterange,local_now,utcnow

def _upsert_alert(
    db: Seddion,
    *,
    Organization_id:int,
    center_id:int,
    dedup_key:str,
    alert_type: str,
    severity:str,
    title:str,
    message:str,
    recommendation:str | None,
    forecast_id: int | None = None,
    target_date:date | None = None,
    shift:str | None = None,
    expected_milk_1: float | None=None,
    available_capacity_1: float | None=None,
    excess_1: float | None=None,
    utilization_pct: float | None=None,
    details : dict | None=None,
) -> tuple[Alert,bool,bool]:

existing = db.scalar(
    select(Alert).where(
        Alert.Organization_id==Organization_id,
        Alert.dedup_key==dedup_key,
        Alert.status != AlertStatus.RESOLVED.value,
    )
)
if existing is not None:
    existing:severity=severity
    existing:title=title
    existing.message=message
    existing.recommendation=recommendation
    existing.forecast_id=forecast_id or existing.forecast_id
    existing.capacity_snapshot_id=collection_snapshot_id or existing.capacity_snapshot_id
    existing.collection_id=collection_id or existing.collection_id
    existing.expected_milk_1=expected_milk_1
    existing.available_capacity_1=available_capacity_1
    existing.excess_1=excess_1
    existing.utilization_pct=utilization_pct
    existing.details=details or existing.details
    existing.occurrence_count += 1
    existing.updated_at=utcnow()
    return existing,False,True

alert = Alert(
    Organization_id=Organization_id,
    center_id=center_id,
    forecast_id=forecast_id,
    capacity_snapshot_id=capacity_snapshot_id,
    collection_id=collection_id,
    type=alert_type,
    severity=severity,
    title=title,
    message=message,
    recommendation=recommendation,
    target_date=target_date,
    shift=shift,
    expected_milk_1=expected_milk_1,
    available_capacity_1=available_capacity_1,
    excess_1=excess_1,
    utilization_pct=utilization_pct,
    details=details or {},
    dedup_key=dedup_key,
    status=AlertStatus.OPEN.value,
)
db.add(alert)
db.flush()
return alert,True,False

def find_missing_entries(
    db: Session,
    *,
    centres: list[CollectionCenter],
    org_settings: OrganizationSettings,
    now_utc: datetime | None =None,
) -> list[dict]:
if not centres:
    return[]
now_local=local_now(org_settings.timezone) if now_utc is None else now_utctoday = now_local.date()
today = now_local.date()
lookback = int(org_settings.missing_lookback_days)
start_d=today-timedelta(days=lookback)

center_ids=[c.id for c in centres]
centres_with_history=set(
    db.scalars(
        select(MilkCollection.center_id)
        .where(MilkCollection.center_id.in_(center_ids),MilkCollection.Collection_date < today)
        .distinct()
    ).all()
)
if not centres_with_history:
    return[]

existing_keys=set(
    db.ececute(
        select(MilkCollection.center_id, MilkCollection.Collection_date, MilkCollection.shift).where(
            MilkCollection.center_id.in_(centres_with_history),
            MilkCollection.Collection_date>=start_d,
            MilkCollection.Collection_date<=today,
        )
    ).all()
)

missing: list[dict]=[]
for c in centres:
    if c.id not in centres_with_history:
        continue
    for d in daterange(start_d,today):
        for shift_name, cutoff_h in(
            (Shift.MORNING.value, int(org_settings.morning_cutoff_hour)),
            (Shift.EVENING.value, int(org_settings.evening_cutoff_hour)),
        ):
            if d == today and now_local.hour<cutoff_h:
                continue
            if (c.id,d,shift_name) not in existing_keys:
                missing.append(
                    {
                        "centre_id":c.id,
                        "centre_name":c.name,
                        "centre_code":c.centre_code,
                        "date":d,
                        "shift":shift_name,
                    }
                )
    missing.sort(key=lambda m: (m["date"], m["centre_code"], m["shift"]),reverse=True)
    return missing

    def evaluate_capacity_and_forecast_alerts(
        db: Session,
        *,
        Organization_id:int,
        centres:list[CollectionCenter],
        target_date:date,
        org_settings: OrganizationSettings,
    )-> tuple[list[Alert],int,int]:

         alerts:list[Alert]=[]
         created_cnt=0
         updated_cnt=0

         for centre in centres:
            cap=evaluate_center_capaacity(db,centre,target_date,org_settings)
            snap_id=cap["snapshot"]["id"] if cap["snapshot"] else None

            if cap["snapshot_status"] in ("MISSING","STALE"):
                al,cr,up=_upsert_alert(
                    db,
                    Organization_id=Organization_id,
                    center_id=center_id,
                    dedup_key=f"cap-unavail:{centrre.id}",
                    aleert_type=AlertType.CAPACITY_DATA_UNAVAILABLE.value,
                    severity=AlertSeverity.WARNING.value,
                    title=f"Capacity data {cap['snapshot_status'].lower()}-{center.name}",
                    message=cap["risk_reason"],
                    recommendation="record a current storage/chilling tank occupacy snapshot before on utilization matrics",
                    capacity_snapshot_id=snap_id,
                    target_date=target_date,
                    details={"snapshot_status":cap["snapshot_status"],"snapshot_age_hours":cap["snapshot_age_hours"]},
                )