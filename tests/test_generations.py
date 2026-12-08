"""API-GEN-01~05 자동 생성"""
import uuid
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event

from conftest import Api, NEXT, YM, add_nurses, confirm_schedule, err, ward_head

from app.business import generations
from app.persistence.db import SessionLocal, now
from app.persistence.models import Assignment, GenerationJob
from app.domain.model import Duty


def test_generation_succeeds_and_applies():
    h = ward_head(3, 2, 1)
    add_nurses(h, 7)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    job = h.generation(f"/wards/me/schedules/{s['id']}/generations", {"maxSeconds": 12})
    assert job["status"] == "SUCCEEDED" and job["hardViolationCount"] == 0 and job["progress"] == 100
    assert h.data("GET", f"/wards/me/generations/{job['id']}")["id"] == job["id"]
    err(h("POST", f"/wards/me/generations/{job['id']}/stop", {}), 409, "JOB_ALREADY_FINISHED")
    after = h.data("GET", f"/wards/me/schedules/{s['id']}")
    assert after["version"] > s["version"] and all(c["dutyCode"] for c in after["cells"])
    assert after["readiness"]["hardViolations"] == 0


def test_fixed_cells_are_kept():
    h = ward_head(3, 2, 1)
    add_nurses(h, 7)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    a, d = s["nurses"][0]["id"], s["cells"][0]["date"]
    h.data("PATCH", f"/wards/me/schedules/{s['id']}/cells",
           {"baseVersion": s["version"], "changes": [{"nurseId": a, "date": d, "dutyCode": "ED"}]})
    err(h("POST", f"/wards/me/schedules/{s['id']}/generations", {"maxSeconds": 999}), 400, "VALIDATION_ERROR")
    err(h("POST", f"/wards/me/schedules/{s['id']}/generations", {"fixedCells": [{"nurseId": a, "date": "2020-01-01"}]}),
        422, "PRECONDITION_FAILED")
    h.data("POST", f"/wards/me/schedules/{s['id']}/generations", {"fixedCells": [{"nurseId": a, "date": d}]})
    cells = h.data("GET", f"/wards/me/schedules/{s['id']}")["cells"]
    assert next(c for c in cells if c["nurseId"] == a and c["date"] == d)["dutyCode"] == "ED"


def _seed_legacy_offs(schedule_id, nurse, days):
    with SessionLocal.begin() as db:
        db.add_all(Assignment(schedule_id=uuid.UUID(schedule_id), nurse_id=uuid.UUID(nurse),
                              date=date.fromisoformat(day), duty=Duty.O) for day in days)


def test_preflight_conversion_requires_enough_confirmed_annual_leave(monkeypatch):
    h = ward_head(1, 0, 0)
    nurse = add_nurses(h, 1)[0]
    schedule = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{schedule['id']}"
    days = sorted(cell["date"] for cell in schedule["cells"] if cell["nurseId"] == nurse)
    _seed_legacy_offs(schedule["id"], nurse, days)
    refs = [{"nurseId": nurse, "date": day} for day in days]
    preview = h.data("POST", path + "/generation-preflight", {"fixedCells": refs})
    target = next(row["offTarget"] for row in schedule["statistics"] if row["nurseId"] == nurse)
    assert preview["excessOffGroups"][0]["excessCount"] == len(days) - target
    body = {"baseVersion": schedule["version"], "fixedCells": refs, "allowShortage": True}
    err(h("POST", path + "/generations", {**body, "convertToAnnualLeave": refs[:1]}), 422, "EXCESS_OFF_CONFIRMATION")
    err(h("POST", path + "/generations", {**body, "convertToAnnualLeave": refs}), 422, "OFF_CONVERSION_CHANGED")
    unchanged = h.data("GET", path)
    assert unchanged["version"] == schedule["version"]
    assert all(cell["dutyCode"] == "O" for cell in unchanged["cells"] if cell["nurseId"] == nurse)
    monkeypatch.setattr(generations, "run", lambda _: None)
    h.data("POST", path + "/generations", {**body, "convertToAnnualLeave": refs[target:]}, status=202)
    saved = h.data("GET", path)
    stats = next(row for row in saved["statistics"] if row["nurseId"] == nurse)
    assert (stats["O"], stats["AL"], stats["excessOff"]) == (target, len(days) - target, 0)


def test_daily_minimum_applies_only_to_selected_date_and_can_reset():
    h = ward_head(1, 0, 0)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    date = NEXT.isoformat()
    path = f"/wards/me/schedules/{s['id']}/daily-staffing/{date}"
    saved = h.data("PUT", path, {"baseVersion": s["version"], "minimum": {"E": 6}})
    assert saved["dailyStaffing"] == {date: {"E": 6}}
    assert {r["date"]: r["minimumCount"] for r in saved["coverage"] if r["dutyCode"] == "E" and r["minimumCount"]} == {date: 6}
    err(h("PUT", path, {"baseVersion": s["version"], "minimum": {}}), 409, "VERSION_CONFLICT")
    reset = h.data("PUT", path, {"baseVersion": saved["version"], "minimum": {}})
    assert reset["dailyStaffing"] == {}
    assert all(r["minimumCount"] == 0 for r in reset["coverage"] if r["dutyCode"] == "E")


def test_night_capacity_preflight_checks_monthly_limits_and_locked_leave(monkeypatch):
    h = ward_head(3, 2, 2)
    eligible = add_nurses(h, 4)
    add_nurses(h, 4, prefix="야간제외", status="PREGNANT")
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    length = monthrange(NEXT.year, NEXT.month)[1]
    path = f"/wards/me/schedules/{s['id']}"
    preview = h.data("POST", path + "/generation-preflight", {})
    assert preview["dailyShortages"] == []
    assert preview["nightShortage"] == {"requiredNights": 2 * length, "availableNights": 24, "missingNights": 2 * length - 24}

    # 연차로 후보 일이 2일만 남은 사람은 월 상한 6회까지 배정할 수 없다.
    h.data("PATCH", path + "/cells", {"baseVersion": s["version"], "changes": [
        {"nurseId": eligible[0], "date": NEXT.replace(day=day).isoformat(), "dutyCode": "AL"}
        for day in range(1, length - 1)
    ]})
    preview = h.data("POST", path + "/generation-preflight", {})
    warning = err(h("POST", path + "/generations", {}), 422, "STAFFING_SHORTAGE")["details"]
    assert warning["dailyShortages"] == [] and "nursesNeeded" not in warning
    assert warning["nightShortage"] == preview["nightShortage"] == {
        "requiredNights": 2 * length, "availableNights": 20, "missingNights": 2 * length - 20,
    }
    rule = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "MAX_MONTHLY_NIGHTS")
    h.data("PATCH", f"/wards/me/rules/{rule['id']}", {"enabled": False})
    assert h.data("POST", path + "/generation-preflight", {})["nightShortage"] is None
    h.data("PATCH", f"/wards/me/rules/{rule['id']}", {"enabled": True})
    monkeypatch.setattr(generations, "run", lambda _: None)
    assert h.data("POST", path + "/generations", {"allowShortage": True}, status=202)["status"] == "QUEUED"


def test_head_can_confirm_exact_staffing_warnings_without_changing_coverage_rule():
    h = ward_head(1, 0, 0)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{s['id']}"
    warnings = h("GET", path + "/violations?size=100").json()["data"]
    staffing = [v["id"] for v in warnings if v["ruleCode"] == "COVERAGE"]
    soft = [v["id"] for v in warnings if v["severity"] == "SOFT"]
    assert len(staffing) > 1
    body = {"baseVersion": s["version"], "acknowledgedSoftViolationIds": soft}
    err(h("POST", path + "/confirm", body), 409, "HARD_VIOLATIONS_EXIST")
    err(h("POST", path + "/confirm", {**body, "acknowledgedStaffingViolationIds": staffing[1:]}), 409, "WARNINGS_CHANGED")
    confirmed = h.data("POST", path + "/confirm", {**body, "acknowledgedStaffingViolationIds": staffing})
    assert confirmed["status"] == "CONFIRMED"
    link = h.data("POST", path + "/share-link", status=201)
    assert Api().data("GET", f"/shared/schedules/{link['shareToken']}")["yearMonth"] == YM
    assert next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "COVERAGE")["severity"] == "HARD"


def test_monthly_off_limit_blocks_edits_and_confirmation_until_annual_leave_review():
    h = ward_head(1, 0, 0)
    nurse = add_nurses(h, 1)[0]
    schedule = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{schedule['id']}"
    days = sorted(cell["date"] for cell in schedule["cells"] if cell["nurseId"] == nurse)
    target = next(row["offTarget"] for row in schedule["statistics"] if row["nurseId"] == nurse)
    changes = [{"nurseId": nurse, "date": day, "dutyCode": "O"} for day in days[:target + 1]]
    details = err(h("PATCH", path + "/cells", {"baseVersion": schedule["version"], "changes": changes}),
                  422, "EXCESS_OFF_CONFIRMATION")["details"]
    assert details["excessOffGroups"][0]["excessCount"] == 1
    err(h("PATCH", path + "/forced-offs", {"baseVersion": schedule["version"],
          "cells": [{k: change[k] for k in ("nurseId", "date")} for change in changes]}),
        422, "EXCESS_OFF_CONFIRMATION")
    assert h.data("GET", path)["version"] == schedule["version"]
    _seed_legacy_offs(schedule["id"], nurse, days[:target + 1])
    vs = h("GET", path + "/violations?size=100").json()["data"]
    ack = [v["id"] for v in vs if v["severity"] == "HARD"]
    err(h("POST", path + "/confirm", {"baseVersion": schedule["version"], "acknowledgedStaffingViolationIds": ack}),
        422, "EXCESS_OFF_CONFIRMATION")
    edited = h.data("PATCH", path + "/cells", {"baseVersion": schedule["version"],
                     "changes": [{**changes[-1], "dutyCode": "AL"}]})
    assert not edited["excessOffGroups"]
    stat = next(row for row in h.data("GET", path)["statistics"] if row["nurseId"] == nurse)
    assert (stat["O"], stat["AL"]) == (target, 1)


def test_no_solution_partial_result_and_relaxation():
    h = ward_head(3, 3, 3)  # 수간호사 1명뿐
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    short = err(h("POST", f"/wards/me/schedules/{s['id']}/generations", {"maxSeconds": 10}), 422, "STAFFING_SHORTAGE")
    assert short["details"]["nursesNeeded"] > 0 and short["details"]["shortDays"] > 0
    job = h.generation(f"/wards/me/schedules/{s['id']}/generations", {"maxSeconds": 10, "allowShortage": True})
    assert job["status"] == "NO_SOLUTION" and job["partialResultAvailable"]
    assert {c["ruleCode"] for c in job["conflicts"]} == {"COVERAGE"}
    assert [x["id"] for x in job["relaxations"]] == ["SOFTEN_COVERAGE"]
    assert h.data("GET", f"/wards/me/schedules/{s['id']}")["version"] == s["version"], "해가 없으면 근무표는 그대로"
    err(h("POST", f"/wards/me/generations/{job['id']}/relaxations", {"relaxationIds": ["SOFTEN_X"]}),
        422, "RELAXATION_NOT_ALLOWED")
    url = f"/wards/me/generations/{job['id']}/partial-result/apply"
    err(h("POST", url, {"baseVersion": s["version"] - 1}), 409, "VERSION_CONFLICT")
    r = h.data("POST", url, {"baseVersion": s["version"]})
    assert r["schedule"]["version"] == s["version"] + 1 and r["violations"]
    err(h("POST", url, {"baseVersion": r["schedule"]["version"]}), 404, "PARTIAL_RESULT_NOT_FOUND")
    new = h.generation(f"/wards/me/generations/{job['id']}/relaxations", {"relaxationIds": ["SOFTEN_COVERAGE"]})
    assert new["status"] == "SUCCEEDED" and new["id"] != job["id"]
    cov = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "COVERAGE")
    assert cov["severity"] == "SOFT"
    err(ward_head()("GET", f"/wards/me/generations/{job['id']}"), 404, "JOB_NOT_FOUND")


def test_staffing_surplus_is_blocked_before_generation():
    h = ward_head(2, 2, 1)
    add_nurses(h, 13)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{s['id']}"
    special = NEXT.replace(day=12).isoformat()
    h.data("PUT", path + f"/daily-staffing/{special}", {"baseVersion": s["version"], "minimum": {"D": 1, "E": 0}})
    preview = h.data("POST", path + "/generation-preflight", {})
    recommendation = h.data("GET", path + "/staffing-recommendation")
    assert preview["excessOffGroups"] == []
    assert preview["staffingSurplus"] == {
        "estimatedExcessOffs": recommendation["surplus"], "current": recommendation["current"],
        "recommended": recommendation["surplusRecommended"],
        "surplusAfterRecommendation": recommendation["surplusAfterRecommendation"],
        "dailyStaffingRecommended": recommendation["dailyStaffingRecommended"],
    }
    assert preview["staffingSurplus"]["estimatedExcessOffs"] > 0
    assert preview["offLimitShortfall"] > 0
    version = preview["baseVersion"]
    err(h("POST", path + "/generations", {"maxSeconds": 15, "allowShortage": True}), 422, "EXCESS_OFF_CONFIRMATION")
    assert h.data("GET", path)["version"] == version
    assert recommendation["surplusRecommended"]["N"] == recommendation["current"]["N"]
    assert recommendation["surplusRecommended"]["D"] > recommendation["current"]["D"]
    assert recommendation["surplusRecommended"]["E"] > recommendation["current"]["E"]


def test_fixed_over_quota_blocks_generation_and_confirmation():
    h = ward_head(1, 1, 0)
    ids = add_nurses(h, 2)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{s['id']}"
    day = NEXT.isoformat()
    fixed = [{"nurseId": n, "date": day} for n in ids]
    edited = h.data("PATCH", path + "/cells", {"baseVersion": s["version"],
                                              "changes": [{**cell, "dutyCode": "E"} for cell in fixed]})
    expected = [{"date": day, "dutyCode": "E", "assignedCount": 2, "requiredCount": 1}]
    preview = h.data("POST", path + "/generation-preflight", {"fixedCells": fixed})
    assert preview["fixedStaffingExcess"] == expected
    warning = err(h("POST", path + "/generations", {"fixedCells": fixed, "allowShortage": True}), 422, "FIXED_STAFFING_EXCESS")
    assert warning["details"]["fixedStaffingExcess"] == expected
    assert h.data("GET", path)["version"] == edited["version"]
    failure = err(h("POST", path + "/confirm", {"baseVersion": edited["version"]}), 409, "HARD_VIOLATIONS_EXIST")
    assert "COVERAGE_EXCESS" in str(failure["details"])


def test_partial_result_respects_ward_quota_changed_after_generation():
    h = ward_head(1, 0, 1)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{s['id']}"
    job = h.generation(path + "/generations", {"maxSeconds": 4, "allowShortage": True})
    assert job["status"] == "NO_SOLUTION" and job["partialResultAvailable"]
    rule = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "COVERAGE")
    h.data("PATCH", f"/wards/me/rules/{rule['id']}", {"parameters": {"D": 0, "E": 0, "N": 1}})
    apply = f"/wards/me/generations/{job['id']}/partial-result/apply"
    err(h("POST", apply, {"baseVersion": s["version"]}), 409, "VERSION_CONFLICT")
    assert all(c["dutyCode"] is None for c in h.data("GET", path)["cells"])


def test_running_job_is_visible_and_blocks_edits_until_stopped(monkeypatch):
    h = ward_head(1, 0, 0)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{s['id']}"
    observer = Api()
    observer.c.cookies.update(h.c.cookies)
    started, release = Event(), Event()
    solve = generations._generate

    def paused(*args):
        started.set()
        assert release.wait(10)
        return solve(*args)

    monkeypatch.setattr(generations, "_generate", paused)
    with ThreadPoolExecutor() as pool:
        response = pool.submit(h.data, "POST", path + "/generations", {"maxSeconds": 1, "allowShortage": True}, 202)
        try:
            assert started.wait(5)
            draft = observer.data("GET", path)
            assert draft["status"] == "GENERATING"
            assert not any(c["editable"] for c in draft["cells"])
            job_path = f"/wards/me/generations/{draft['activeGenerationJobId']}"
            job = observer.data("GET", job_path)
            assert job["status"] == "RUNNING" and job["stage"] == "OPTIMIZING" and job["progress"] == 0
            err(observer("POST", path + "/generations", {}), 409, "GENERATION_ALREADY_RUNNING")
            err(observer("PATCH", path + "/cells", {"baseVersion": s["version"], "changes": [
                {"nurseId": s["nurses"][0]["id"], "date": NEXT.isoformat(), "dutyCode": "O"}]}),
                409, "GENERATION_ALREADY_RUNNING")
            err(observer("POST", path + "/confirm", {}), 409, "GENERATION_ALREADY_RUNNING")
            err(observer("PATCH", f"/wards/me/off-targets/{YM}", {"targetCount": 12}),
                409, "GENERATION_ALREADY_RUNNING")
            assert observer.data("POST", job_path + "/stop")["status"] == "STOPPED"
        finally:
            release.set()
        assert response.result()["status"] == "QUEUED"
    after = observer.data("GET", path)
    assert after["status"] == "DRAFT" and after["activeGenerationJobId"] is None
    assert after["version"] == s["version"] and all(c["dutyCode"] is None for c in after["cells"])


def test_lost_background_job_expires_without_overwriting_draft(monkeypatch):
    h = ward_head(1, 0, 0)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{s['id']}"
    monkeypatch.setattr(generations, "run", lambda _: None)
    queued = h.data("POST", path + "/generations", {"maxSeconds": 1, "allowShortage": True}, status=202)
    job_id = uuid.UUID(queued["id"])
    with SessionLocal.begin() as db:
        db.get(GenerationJob, job_id).started_at = now() - timedelta(minutes=10)
    result = h.data("GET", f"/wards/me/generations/{job_id}")
    assert result["status"] == "FAILED" and result["finishedAt"]
    after = h.data("GET", path)
    assert after["status"] == "DRAFT" and after["activeGenerationJobId"] is None
    assert after["version"] == s["version"] and all(c["dutyCode"] is None for c in after["cells"])
