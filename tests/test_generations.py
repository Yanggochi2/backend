"""API-GEN-01~05 자동 생성"""
import uuid
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

from conftest import Api, NEXT, YM, add_nurses, confirm_schedule, err, ward_head

from app.business import generations
from app.persistence.db import SessionLocal, now
from app.persistence.models import GenerationJob


def test_generation_succeeds_and_applies():
    h = ward_head(2, 2, 1)
    add_nurses(h, 13)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    job = h.generation(f"/wards/me/schedules/{s['id']}/generations", {})
    assert job["status"] == "SUCCEEDED" and job["hardViolationCount"] == 0 and job["progress"] == 100
    assert h.data("GET", f"/wards/me/generations/{job['id']}")["id"] == job["id"]
    err(h("POST", f"/wards/me/generations/{job['id']}/stop", {}), 409, "JOB_ALREADY_FINISHED")
    after = h.data("GET", f"/wards/me/schedules/{s['id']}")
    assert after["version"] > s["version"] and all(c["dutyCode"] for c in after["cells"])
    assert after["readiness"]["hardViolations"] == 0


def test_fixed_cells_are_kept():
    h = ward_head(2, 2, 1)
    add_nurses(h, 13)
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


def test_preflight_conversion_uses_only_selected_offs_and_rolls_back_on_shortage(monkeypatch):
    h = ward_head(1, 0, 0)
    nurse = add_nurses(h, 1)[0]
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{s['id']}"
    refs = [{"nurseId": nurse, "date": cell["date"]} for cell in s["cells"] if cell["nurseId"] == nurse]
    edited = h.data("PATCH", path + "/cells", {
        "baseVersion": s["version"], "changes": [{**ref, "dutyCode": "O"} for ref in refs],
    })
    preview = h.data("POST", path + "/generation-preflight", {"fixedCells": refs})
    plan = [{k: row[k] for k in ("nurseId", "date")} for row in preview["excessOffs"]]
    target = next(row["offTarget"] for row in s["statistics"] if row["nurseId"] == nurse)
    assert plan == refs[target:] and len(plan) > 1
    assert preview["excessOffGroups"][0]["dates"] == [cell["date"] for cell in refs]
    assert preview["dailyShortages"]
    picked = refs[:1]
    body = {"baseVersion": edited["version"], "fixedCells": refs, "convertToAnnualLeave": picked}
    err(h("POST", path + "/generations", {**body, "convertToAnnualLeave": picked * 2}), 422, "OFF_CONVERSION_CHANGED")
    err(h("POST", path + "/generations", {**body, "convertToAnnualLeave": refs}), 422, "OFF_CONVERSION_CHANGED")
    err(h("POST", path + "/generations", body), 422, "STAFFING_SHORTAGE")
    unchanged = h.data("GET", path)
    assert unchanged["version"] == edited["version"]
    assert all(c["dutyCode"] == "O" for c in unchanged["cells"] if c["nurseId"] == nurse)
    monkeypatch.setattr(generations, "run", lambda _: None)
    h.data("POST", path + "/generations", {**body, "allowShortage": True}, status=202)
    saved = h.data("GET", path)
    assert [c["date"] for c in saved["cells"] if c["nurseId"] == nurse and c["dutyCode"] == "AL"] == [
        x["date"] for x in picked
    ]
    stats = next(row for row in saved["statistics"] if row["nurseId"] == nurse)
    assert (stats["O"], stats["remainingOff"], stats["excessOff"]) == (len(refs) - 1, 0, len(plan) - 1)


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
    h = ward_head(1, 1, 2)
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


def test_head_can_confirm_off_over_warning_too():
    """한 사람이 오프를 몰아 쓰면 OFF 목표를 정확히 맞출 수 없다. OFF 과다는 인원 미달처럼 확인 후 확정한다 (12/7)"""
    h = ward_head(1, 0, 0)
    nurse = add_nurses(h, 1)[0]
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    path = f"/wards/me/schedules/{s['id']}"
    days = sorted({c["date"] for c in s["cells"]})
    s = h.data("PATCH", path + "/cells", {"baseVersion": s["version"],
                                          "changes": [{"nurseId": nurse, "date": d, "dutyCode": "O"} for d in days]})
    version = s["version"] if "version" in s else s["schedule"]["version"]
    vs = h("GET", path + "/violations?size=100").json()["data"]
    over = [v["id"] for v in vs if v["ruleCode"] == "OFF_TARGET" and v["severity"] == "HARD"]
    staffing = [v["id"] for v in vs if v["ruleCode"] == "COVERAGE" and v["severity"] == "HARD"]
    assert len(over) == 1 and staffing, vs
    assert {v["ruleCode"] for v in vs if v["severity"] == "HARD"} == {"OFF_TARGET", "COVERAGE"}
    body = {"baseVersion": version, "acknowledgedSoftViolationIds": [v["id"] for v in vs if v["severity"] == "SOFT"]}
    err(h("POST", path + "/confirm", body), 409, "HARD_VIOLATIONS_EXIST")
    # 인원 미달만 확인하고 OFF 과다를 빠뜨리면 다시 확인하게 한다
    err(h("POST", path + "/confirm", {**body, "acknowledgedStaffingViolationIds": staffing}), 409, "WARNINGS_CHANGED")
    confirmed = h.data("POST", path + "/confirm", {**body, "acknowledgedStaffingViolationIds": staffing + over})
    assert confirmed["status"] == "CONFIRMED"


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


def test_staffing_quota_assigns_surplus_to_off_and_can_confirm():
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
    job = h.generation(path + "/generations", {"maxSeconds": 15})
    assert job["status"] == "SUCCEEDED"
    s = h.data("GET", path)
    for c in s["coverage"]:
        quota = ({"D": 1, "E": 0, "N": 1} if c["date"] == special else {"D": 2, "E": 2, "N": 1})[c["dutyCode"]]
        assert c["requiredCount"] == c["minimumCount"] == c["actualCount"] == quota
    assert sum(c["dutyCode"] == "O" for c in s["cells"] if c["date"] == special) == 12
    review = s["excessOffGroups"][0]
    before = h.data("GET", path + "/staffing-recommendation")
    assert before["surplusRecommended"]["N"] == before["current"]["N"]
    assert before["surplusRecommended"]["D"] > before["current"]["D"]
    assert before["surplusRecommended"]["E"] > before["current"]["E"]
    added = sum(before["surplusRecommended"][duty] - before["current"][duty] for duty in "DE")
    assert added * monthrange(NEXT.year, NEXT.month)[1] <= before["surplus"]
    chosen = review["dates"][0]
    h.data("PATCH", path + "/cells", {"baseVersion": s["version"], "changes": [
        {"nurseId": review["nurseId"], "date": chosen, "dutyCode": "AL"},
    ]})
    updated = h.data("GET", path)
    assert updated["coverage"] == s["coverage"]
    assert sum(c["dutyCode"] == "AL" for c in updated["cells"]) == 1
    assert all(chosen not in group["dates"] for group in updated["excessOffGroups"] if group["nurseId"] == review["nurseId"])
    assert h.data("GET", path + "/staffing-recommendation")["surplus"] == before["surplus"] - 1
    assert confirm_schedule(h, updated)["status"] == "CONFIRMED"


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
