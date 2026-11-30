"""API-SCH-01~08 근무표 생성·조회·편집·확정"""
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
from time import monotonic, sleep

import pytest
from sqlalchemy import text

from app.business import schedules
from app.persistence.db import SessionLocal, engine
from conftest import NURSE, YM, NEXT, add_nurses, confirm_schedule, err, fill_rotation, member, ward_head


def _ward_with_schedule(extra=5):
    h = ward_head()
    add_nurses(h, extra)
    return h, h.data("POST", "/wards/me/schedules", {"yearMonth": YM}, status=201)


def test_create_and_read():
    h, s = _ward_with_schedule()
    err(h("POST", "/wards/me/schedules", {"yearMonth": "2026/11"}), 400, "INVALID_YEAR_MONTH")
    err(h("POST", "/wards/me/schedules", {"yearMonth": YM}), 409, "SCHEDULE_ALREADY_EXISTS")
    assert s["status"] == "DRAFT" and len(s["nurses"]) == 6
    assert len(s["cells"]) == 6 * len({c["date"] for c in s["cells"]}) and all(c["editable"] for c in s["cells"])
    assert h.data("GET", f"/wards/me/schedules?yearMonth={YM}")["id"] == s["id"]
    cov = h.data("GET", f"/wards/me/schedules/{s['id']}/coverage")
    # requiredCount: 적정 인원(6명이라 인력이 남아 최소 1명보다 많다), minimumCount: 병동 설정 최소 인원
    assert cov[0] == {"date": NEXT.isoformat(), "dutyCode": "D", "actualCount": 0,
                      "requiredCount": cov[0]["requiredCount"], "minimumCount": 1, "status": "UNDER"}
    assert cov[0]["requiredCount"] > 1


def test_nurse_cannot_see_draft():
    h, s = _ward_with_schedule()
    n, _ = member(h)
    err(n("GET", f"/wards/me/schedules/{s['id']}"), 401, "UNAUTHENTICATED")
    err(n("GET", f"/wards/me/schedules?yearMonth={YM}"), 401, "UNAUTHENTICATED")
    err(n("POST", "/wards/me/schedules", {"yearMonth": "2030-01"}), 401, "UNAUTHENTICATED")


def test_edit_cells_is_atomic_and_versioned():
    h, s = _ward_with_schedule()
    a, b = s["nurses"][0]["id"], s["nurses"][1]["id"]
    d1 = NEXT.isoformat()
    url = f"/wards/me/schedules/{s['id']}/cells"
    err(h("PATCH", url, {"baseVersion": s["version"] - 1, "changes": [{"nurseId": a, "date": d1, "dutyCode": "D"}]}),
        409, "VERSION_CONFLICT")
    # 하나라도 틀리면 전부 취소 (두 번째 변경이 다른 달)
    bad = [{"nurseId": a, "date": d1, "dutyCode": "D"}, {"nurseId": b, "date": "2020-01-01", "dutyCode": "D"}]
    err(h("PATCH", url, {"baseVersion": s["version"], "changes": bad}), 400, "VALIDATION_ERROR")
    r = h.data("PATCH", url, {"baseVersion": s["version"], "changes": [{"nurseId": a, "date": d1, "dutyCode": "D"},
                                                                       {"nurseId": b, "date": d1, "dutyCode": "N"}]})
    assert r["version"] == s["version"] + 1 and r["changedCells"] == 2
    d = next(c for c in r["coverage"] if c["date"] == d1 and c["dutyCode"] == "D")
    assert d["actualCount"] == 1 and d["status"] == ("MET" if d["requiredCount"] == 1 else "UNDER")
    r = h.data("PATCH", url, {"baseVersion": r["version"], "changes": [{"nurseId": a, "date": d1, "dutyCode": None}]})
    assert r["changedCells"] == 1


def test_statistics_include_remaining_off():
    h, schedule = _ward_with_schedule(extra=1)
    nurse_id = next(n["id"] for n in schedule["nurses"] if n["role"] != "HEAD_NURSE")
    before = next(x for x in schedule["statistics"] if x["nurseId"] == nurse_id)
    assert before["remainingOff"] == before["offTarget"]
    h.data("PATCH", f"/wards/me/schedules/{schedule['id']}/cells", {
        "baseVersion": schedule["version"],
        "changes": [{"nurseId": nurse_id, "date": NEXT.isoformat(), "dutyCode": "O"}],
    })
    after = next(x for x in h.data("GET", f"/wards/me/schedules/{schedule['id']}")["statistics"]
                 if x["nurseId"] == nurse_id)
    assert after["remainingOff"] == max(after["offTarget"] - 1, 0)


def test_out_of_affiliation_cell_is_protected():
    h = ward_head()
    late = h.data("POST", "/wards/me/nurses", {**NURSE, "name": "늦게", "affiliationStart": NEXT.replace(day=15)
                                               .isoformat()})["id"]
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    assert not next(c for c in s["cells"] if c["nurseId"] == late and c["date"] == NEXT.isoformat())["editable"]
    err(h("PATCH", f"/wards/me/schedules/{s['id']}/cells",
          {"baseVersion": s["version"], "changes": [{"nurseId": late, "date": NEXT.isoformat(), "dutyCode": "D"}]}),
        422, "PROTECTED_CELL")


def test_violations_and_confirm():
    h, s = _ward_with_schedule()
    err(h("POST", f"/wards/me/schedules/{s['id']}/confirm", {}), 409, "HARD_VIOLATIONS_EXIST")
    hard = h("GET", f"/wards/me/schedules/{s['id']}/violations?severity=HARD&size=5").json()
    assert hard["meta"]["totalElements"] > 5 and {v["ruleCode"] for v in hard["data"]} <= {"COVERAGE", "OFF_TARGET"}
    s = fill_rotation(h, s)
    assert s["readiness"]["hardViolations"] == 0 and s["readiness"]["confirmable"]
    # 소프트 위반은 확정을 막지 않는다 (목록은 100건 상한이라 개별 확인을 요구하면 큰 병동은 확정 불가였다)
    assert s["readiness"]["softViolations"] > 0
    c = h.data("POST", f"/wards/me/schedules/{s['id']}/confirm", {})
    assert c["status"] == "CONFIRMED" and c["confirmedAt"] and not any(x["editable"] for x in c["cells"])
    err(h("POST", f"/wards/me/schedules/{s['id']}/confirm", {}), 409, "INVALID_SCHEDULE_STATE")
    err(h("PATCH", f"/wards/me/schedules/{s['id']}/cells", {"baseVersion": c["version"], "changes": [
        {"nurseId": s["nurses"][0]["id"], "date": NEXT.isoformat(), "dutyCode": "O"}]}), 409, "INVALID_SCHEDULE_STATE")


def test_unused_offs_of_confirmed_month_carry_over():
    h, s = _ward_with_schedule()
    s = fill_rotation(h, s)
    # 목표를 높여 O를 다 못 쓰게 한다 → 확정 후 남은 O가 다음 달 목표에 더해진다 (수간호사는 평일 D 고정이라 제외)
    h.data("PATCH", f"/wards/me/off-targets/{YM}", {"targetCount": 20, "reason": "이월 확인"})
    s = h.data("GET", f"/wards/me/schedules/{s['id']}")
    shift = {n["id"] for n in s["nurses"] if n["role"] != "HEAD_NURSE"}
    left = {x["nurseId"]: 20 - x["O"] for x in s["statistics"] if x["nurseId"] in shift}
    after = (NEXT + timedelta(days=32)).strftime("%Y-%m")
    # 확정 전에는 다음 달을 만들 수 없다 (이월이 빠진 채로 짜이는 것을 막는다, 11/30)
    err(h("POST", "/wards/me/schedules", {"yearMonth": after}), 409, "PREVIOUS_MONTH_NOT_CONFIRMED")
    confirm_schedule(h, s)
    nxt = h.data("POST", "/wards/me/schedules", {"yearMonth": after}, status=201)
    base = h.data("GET", f"/wards/me/off-targets/{after}")["targetCount"]
    for x in nxt["statistics"]:
        if x["nurseId"] in shift:
            assert x["offCarry"] == left[x["nurseId"]] > 0 and x["offTarget"] == min(31, base + x["offCarry"])
        else:
            assert x["offCarry"] == 0
    h.data("POST", f"/wards/me/schedules/{s['id']}/confirmation-cancellations", {"reason": "이월 재검증"})
    nxt = h.data("GET", f"/wards/me/schedules/{nxt['id']}")
    assert all(x["offCarry"] == 0 for x in nxt["statistics"])


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL 행 잠금 동시성 검증")
def test_confirm_waits_for_previous_month_cancellation_before_saving_carry():
    h = ward_head(1, 0, 0)
    nurse = add_nurses(h, 1)[0]
    coverage = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "COVERAGE")
    h.data("PATCH", f"/wards/me/rules/{coverage['id']}", {"severity": "SOFT"})
    nov = h.data("POST", "/wards/me/schedules", {"yearMonth": "2026-11"})
    nov_path = f"/wards/me/schedules/{nov['id']}"
    h.data("PATCH", "/wards/me/off-targets/2026-11", {"targetCount": 30})
    nov = h.data("GET", nov_path)
    h.data("PATCH", nov_path + "/cells", {"baseVersion": nov["version"], "changes": [
        {"nurseId": nurse, "date": "2026-11-10", "dutyCode": "AL"}]})
    confirm_schedule(h, nov)

    dec = h.data("POST", "/wards/me/schedules", {"yearMonth": "2026-12"})
    dec_path = f"/wards/me/schedules/{dec['id']}"
    assert next(s for s in dec["statistics"] if s["nurseId"] == nurse)["offCarry"] == 1
    h.data("PATCH", "/wards/me/off-targets/2026-12", {"targetCount": 10})
    dec = h.data("GET", dec_path)
    h.data("PATCH", dec_path + "/cells", {"baseVersion": dec["version"], "changes": [
        {"nurseId": nurse, "date": c["date"], "dutyCode": "O" if int(c["date"][-2:]) <= 10 else "AL"}
        for c in dec["cells"] if c["nurseId"] == nurse]})

    user_id = uuid.UUID(h.account["id"])
    confirm_pid = Queue()

    def confirm_december():
        with SessionLocal.begin() as db:
            confirm_pid.put(db.scalar(text("SELECT pg_backend_pid()")))
            return schedules.confirm(db, user_id, uuid.UUID(dec["id"]), set())

    # 취소 트랜잭션은 11월 행을 보유한 채, 12월 확정 트랜잭션이 그 행에서 기다릴 때까지 커밋을 보류한다.
    with ThreadPoolExecutor(max_workers=1) as pool, SessionLocal() as cancellation:
        cancel_pid = cancellation.scalar(text("SELECT pg_backend_pid()"))
        schedules.cancel_confirmation(cancellation, user_id, uuid.UUID(nov["id"]), "동시 취소 검증")
        future = pool.submit(confirm_december)
        waiting_pid = confirm_pid.get(timeout=5)
        deadline = monotonic() + 5
        while cancel_pid not in cancellation.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting_pid}):
            assert not future.done() and monotonic() < deadline, "12월 확정이 11월 취소를 기다리지 않았습니다"
            sleep(0.01)
        cancellation.commit()
        assert future.result(timeout=5)["status"] == "CONFIRMED"

    jan = h.data("POST", "/wards/me/schedules", {"yearMonth": "2027-01"})
    assert next(s for s in jan["statistics"] if s["nurseId"] == nurse)["offCarry"] == 0
    assert h.data("GET", nov_path)["status"] == "DRAFT"


def _assignment_count(schedule_id, nurse_id) -> int:
    from sqlalchemy import func, select

    from app.persistence.db import SessionLocal
    from app.persistence.models import Assignment
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(Assignment).where(
            Assignment.schedule_id == uuid.UUID(schedule_id), Assignment.nurse_id == uuid.UUID(nurse_id)))


def _staff(h, s) -> str:
    return next(c["nurseId"] for c in s["cells"]
                if c["dutyCode"] and c["nurseId"] != h.workspace["headNurseId"])


def test_deleting_nurse_clears_draft_cells_after_end_but_keeps_confirmed():
    h, s = _ward_with_schedule()
    s = fill_rotation(h, s)
    nurse = _staff(h, s)
    assert _assignment_count(s["id"], nurse)
    assert h("DELETE", f"/wards/me/nurses/{nurse}").status_code == 204
    assert _assignment_count(s["id"], nurse) == 0
    assert h.data("GET", f"/wards/me/schedules/{s['id']}")["version"] > s["version"]

    h, s = _ward_with_schedule()
    s = fill_rotation(h, s)
    confirm_schedule(h, s)
    nurse = _staff(h, s)
    count = _assignment_count(s["id"], nurse)
    assert h("DELETE", f"/wards/me/nurses/{nurse}").status_code == 204
    assert _assignment_count(s["id"], nurse) == count > 0
