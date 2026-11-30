"""간호조무사 관리, 근무표 집계, 강제 OFF."""
import uuid

from conftest import Api, NURSE, NEXT, YM, add_nurses, confirm_schedule, err, fill_rotation, ward_head

from app.domain.model import Duty
from app.persistence.db import SessionLocal
from app.persistence.models import Assignment


def test_assistant_is_not_in_schedule_even_with_legacy_assignment():
    h = ward_head()
    add_nurses(h, 5)
    assistant = h.data("POST", "/wards/me/nurses", {
        **NURSE, "name": "김조무", "staffType": "NURSING_ASSISTANT",
    })
    schedule = h.data("POST", "/wards/me/schedules", {"yearMonth": YM}, status=201)
    path = f"/wards/me/schedules/{schedule['id']}"
    with SessionLocal.begin() as db:
        db.add(Assignment(schedule_id=uuid.UUID(schedule["id"]), nurse_id=uuid.UUID(assistant["id"]),
                          date=NEXT, duty=Duty.D))
    schedule = h.data("GET", path)
    assert schedule["nurseCount"] == len(schedule["nurses"]) == 6
    assert all(n["staffType"] == "NURSE" for n in schedule["nurses"])
    for field in ("cells", "statistics"):
        assert assistant["id"] not in {row["nurseId"] for row in schedule[field]}
    err(h("PATCH", path + "/cells", {
        "baseVersion": schedule["version"],
        "changes": [{"nurseId": assistant["id"], "date": NEXT.isoformat(), "dutyCode": "D"}],
    }), 404, "NURSE_NOT_FOUND")
    coverage = next(row for row in schedule["coverage"] if row["date"] == NEXT.isoformat() and row["dutyCode"] == "D")
    assert coverage["actualCount"] == 0 and coverage["status"] == "UNDER"

    confirm_schedule(h, fill_rotation(h, schedule))
    link = h.data("POST", path + "/share-link")["shareToken"]
    shared = Api().data("GET", f"/shared/schedules/{link}")
    assert shared["nurseCount"] == 6
    assert assistant["id"] not in {row["id"] for row in shared["nurses"]}
    assert assistant["id"] not in {row["nurseId"] for row in shared["cells"]}
    assert h("DELETE", f"/wards/me/nurses/{assistant['id']}").status_code == 204
    assert h.data("GET", path)["nurseCount"] == 6


def test_force_off_can_be_assigned_to_a_nurse():
    h = ward_head()
    nurse = add_nurses(h, 1)[0]
    schedule = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{schedule['id']}"
    forced = h.data("PATCH", path + "/forced-offs", {
        "baseVersion": schedule["version"], "reason": "인력 운영 조정",
        "cells": [{"nurseId": nurse, "date": NEXT.isoformat()}],
    })
    assert forced["changedCells"] == 1
    assert next(cell for cell in h.data("GET", path)["cells"]
                if cell["nurseId"] == nurse and cell["date"] == NEXT.isoformat())["dutyCode"] == "O"


def test_dashboard_returns_graph_ready_monthly_aggregates():
    h = ward_head(d=1, e=0, n=0)
    h.data("POST", "/wards/me/nurses", {
        **NURSE, "name": "박조무", "staffType": "NURSING_ASSISTANT",
    })
    schedule = h.data("POST", "/wards/me/schedules", {"yearMonth": YM}, status=201)
    h.data("PATCH", f"/wards/me/schedules/{schedule['id']}/forced-offs", {
        "baseVersion": schedule["version"],
        "cells": [{"nurseId": schedule["nurses"][0]["id"], "date": NEXT.isoformat()}],
    })

    dashboard = h.data("GET", f"/wards/me/dashboard?yearMonth={YM}")
    composition = {row["staffType"]: row["count"] for row in dashboard["staffComposition"]}
    assert composition == {"NURSE": 1, "NURSING_ASSISTANT": 1}
    assert dashboard["schedule"]["id"] == schedule["id"]
    assert {row["dutyCode"] for row in dashboard["dutyDistribution"]} == {"D", "E", "N", "O", "AL", "ED"}
    assert dashboard["offSummary"]["assigned"] == 1
    assert len(dashboard["dailyCoverage"]) > 0
    assert {row["name"] for row in dashboard["nurseWorkloads"]} == {"수간호사"}
    err(Api()("GET", f"/wards/me/dashboard?yearMonth={YM}"), 401, "UNAUTHENTICATED")
