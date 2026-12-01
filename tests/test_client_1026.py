from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
import secrets

from sqlalchemy import create_engine, select, text

from app.domain.generator import generate
from app.domain.staffing import off_cut
from app.domain.model import Duty, DutyRole, Gender, NurseInfo, NurseStatus, Preset, Role, Roster, Rules, Severity
from app.domain.validator import off_target, validate
from app.persistence.db import SessionLocal
from app.persistence.migrations import upgrade
from app.persistence.models import Nurse, Ward
from app.seed import GENERAL, seed
from conftest import NURSE, YM, add_nurses, confirm_schedule, err, ward_head


def test_off_formula_never_expands_to_fill_staffing_and_holidays_deduplicate():
    h = ward_head(1, 1, 1)
    add_nurses(h, 27)
    h.data('POST', '/wards/me/schedules', {'yearMonth': '2026-11'})
    path = '/wards/me/off-targets/2026-11'
    assert h.data('GET', path)['autoCount'] == 10  # 토요일4 + 일요일5 + 1
    h.data('PUT', '/wards/me/holidays/2026-11-07', {'isHoliday': True, 'name': '주말 중복'})
    assert h.data('GET', path)['autoCount'] == 10
    h.data('PUT', '/wards/me/holidays/2026-11-09', {'isHoliday': True, 'name': '평일 휴일'})
    assert h.data('GET', path)['autoCount'] == 11
    assert h('DELETE', '/wards/me/holidays/2026-11-09').status_code == 204
    assert h.data('GET', path)['autoCount'] == 10


def test_seed_has_exactly_28_nurses_and_is_repeatable():
    password = secrets.token_urlsafe(24)
    with SessionLocal() as db:
        result = seed(db, password)
        again = seed(db, password)
        assert "headPassword" not in result
        assert result['ward']['id'] == again['ward']['id']
        rows = list(db.scalars(select(Nurse).where(Nurse.ward_id == result['ward']['id'])))
        assert len(rows) == 28
        assert sum(n.role == Role.HEAD_NURSE for n in rows) == 1
        assert sum(n.duty_role == DutyRole.CHARGE for n in rows) == 2
        assert sum(n.role != Role.HEAD_NURSE and n.duty_role != DutyRole.CHARGE for n in rows) == 25
        assert all(60 <= n.career_months <= 72 for n in rows if n.is_preceptor)
        assert any(n.career_months == 300 and n.duty_role == DutyRole.GENERAL for n in rows)
        assert any(n.career_months == 276 and n.duty_role == DutyRole.CHARGE for n in rows)
        # 남성이 차지·일반·신규에 섞여 있어 여성만 받는 OFF +1을 비교할 수 있다
        male = [n for n in rows if n.gender == Gender.MALE]
        assert len(male) == 6 and {n.duty_role for n in male} == {DutyRole.CHARGE, DutyRole.GENERAL, DutyRole.NEW}
        db.rollback()


def test_existing_database_upgrade_preserves_data_and_is_repeatable(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path}/old.db')
    with engine.begin() as db:
        db.execute(text('CREATE TABLE nurses (id INTEGER PRIMARY KEY, duty_role VARCHAR(20), joined_at DATE)'))
        db.execute(text("INSERT INTO nurses VALUES (1, 'PRECEPTOR', '2020-07-15')"))
        db.execute(text('CREATE TABLE schedules (id INTEGER PRIMARY KEY, status VARCHAR(20))'))
        db.execute(text("INSERT INTO schedules VALUES (1, 'CONFIRMED')"))
    upgrade(engine)
    upgrade(engine)
    with engine.connect() as db:
        assert db.execute(text('SELECT joined_at, is_preceptor, staff_type FROM nurses')).one() == \
            ('2020-07-15', 1, 'NURSE')
        assert db.execute(text('SELECT status, confirmed_off_carry FROM schedules')).one() == ('CONFIRMED', None)


def test_28_person_roster_matches_meeting_rules():
    month = date(2026, 11, 1)
    ns = [NurseInfo(0, '수간호사', DutyRole.GENERAL, NurseStatus.ACTIVE, date(2020, 1, 1), role=Role.HEAD_NURSE)]
    ns += [NurseInfo(i, f'차지{i}', DutyRole.CHARGE, NurseStatus.ACTIVE, date(2020, 1, 1)) for i in (1, 2)]
    ns += [NurseInfo(i + 3, name, DutyRole.NEW if career < 12 else DutyRole.GENERAL, NurseStatus.ACTIVE,
                     date(2020, 1, 1), career_months=career, is_preceptor=pre) for i, (name, career, pre) in enumerate(GENERAL)]
    holiday = date(2026, 11, 9)
    r = Roster(month, ns, {4: {date(2026, 11, 12): Duty.AL}, 5: {date(2026, 11, 13): Duty.ED}},
               Rules.preset(Preset.STANDARD, 7, 5, 4), 11, holidays=frozenset({holiday}))
    result = r.with_cells(generate(r, max_seconds=30))
    hard = [v for v in validate(result) if v.severity == Severity.HARD]
    assert not hard, hard[:5]
    counts = {n.id: Counter(result.cells[n.id].values()) for n in ns}
    for n in ns[:3]:
        # 주말·공휴일은 O, 평일은 D. 여성(기본)이라 +1 OFF를 평일 하루 O로 쓴다 (11/30)
        rest = [d for d in r.days() if d.weekday() >= 5 or d == holiday]
        assert all(result.cell(n.id, d) == Duty.O for d in rest)
        weekday = [result.cell(n.id, d) for d in r.days() if d not in rest]
        assert set(weekday) <= {Duty.D, Duty.O} and weekday.count(Duty.O) == 1, weekday
    # O 목표 11. 남는 인력으로 적정 인원을 날마다 같게(올림) 고정하느라 모두 off_cut만큼 덜 쉴 수 있다 (11/23, 이월됨)
    fewest, most = off_cut(r)
    assert all(11 - most <= counts[n.id][Duty.O] <= 11 - fewest for n in ns[3:]), [counts[n.id][Duty.O] for n in ns[3:]]
    assert result.cell(4, date(2026, 11, 12)) == Duty.AL
    assert result.cell(5, date(2026, 11, 13)) == Duty.ED
    for duty in (Duty.E, Duty.N):
        values = [counts[n.id][duty] for n in ns[3:]]
        assert max(values) - min(values) <= 2, (duty, values)
    # 남는 인력은 듀티별 하루 인원을 올려 흡수한다: 필요 인원 이상, 날마다 같은 수 (11/23 "딱 고정")
    for duty, need in ((Duty.D, 7), (Duty.E, 5), (Duty.N, 4)):
        daily = [sum(result.cell(n.id, d) == duty for n in ns) for d in r.days()]
        assert min(daily) >= need and max(daily) == min(daily), (duty, daily)
    assert sum(c[Duty.N] for c in counts.values()) == 4 * 30


def test_fixed_conflicting_charge_and_unachievable_target_are_reported():
    n = NurseInfo(1, '차지', DutyRole.CHARGE, NurseStatus.ACTIVE, date(2020, 1, 1))
    day = date(2026, 11, 2)
    # 평일 O 하루는 여성의 +1 OFF로 허용되므로(11/30) 평일 E로 충돌을 만든다
    r = Roster(day.replace(day=1), [n], {1: {day: Duty.E}}, Rules.preset(Preset.STANDARD, 1, 0, 0), 10)
    out = r.with_cells(generate(r, max_seconds=.3))
    assert out.cell(1, day) == Duty.E
    assert any(v.rule_id == 'WEEKDAY_DAY_ONLY' and v.severity == Severity.HARD for v in validate(out))


def test_leave_education_do_not_replace_off_and_partial_affiliation_prorates():
    n = NurseInfo(1, '일반', DutyRole.GENERAL, NurseStatus.ACTIVE, date(2026, 11, 16))
    r = Roster(date(2026, 11, 1), [n], {}, Rules.preset(Preset.STANDARD, 0, 0, 0), 10)
    assert off_target(r, n) == 5
    cells = {1: {date(2026, 11, 16) + timedelta(days=i): Duty.AL for i in range(5)}}
    assert any(v.rule_id == 'OFF_TARGET' for v in validate(r.with_cells(cells)))


def test_seed_generation_confirmation_and_public_view():
    from app.business import members
    from app.persistence.models import Schedule
    from conftest import Api, confirm_schedule
    from app.business.common import today_kst
    password = secrets.token_urlsafe(24)
    with SessionLocal() as db:
        seeded = seed(db, password)
        schedule = db.scalar(select(Schedule).where(Schedule.ward_id == seeded['ward']['id']))
        schedule_id = str(schedule.id)
        db.commit()
    manager = Api()
    manager.data('POST', '/auth/login', {'email': seeded['headEmail'], 'password': password})
    path = f'/wards/me/schedules/{schedule_id}'
    job = manager.generation(path + '/generations', {'maxSeconds': 30})
    assert job['status'] == 'SUCCEEDED', job['conflicts'][:5]
    result = manager.data('GET', path)
    assert len(result['nurses']) == 28 and result['readiness']['hardViolations'] == 0
    result = confirm_schedule(manager, result)
    token = manager.data('POST', path + '/share-link')['shareToken']
    shared = Api().data('GET', f'/shared/schedules/{token}')
    assert shared['status'] == 'CONFIRMED' and len(shared['nurses']) == 28
    assert all(c['editable'] is False for c in shared['cells'])


def test_unused_offs_allow_confirmation_and_carry_into_february():
    """1월에 O 2칸을 연차로 바꿔 O를 다 못 써도 확정할 수 있어야 하고, 남은 O는 2월 목표에 더해져 2월 생성에 반영된다"""
    h = ward_head(1, 1, 1)
    add_nurses(h, 6)
    jan = h.data('POST', '/wards/me/schedules', {'yearMonth': '2027-01'}, status=201)
    assert h.generation(f"/wards/me/schedules/{jan['id']}/generations", {'maxSeconds': 5})['status'] == 'SUCCEEDED'
    jan = h.data('GET', f"/wards/me/schedules/{jan['id']}")
    nurse = next(n for n in jan['nurses'] if n['role'] != 'HEAD_NURSE')
    cut = next(s for s in jan['statistics'] if s['nurseId'] == nurse['id'])['remainingOff']  # 생성 때 덜 준 O
    offs = [c['date'] for c in jan['cells'] if c['nurseId'] == nurse['id'] and c['dutyCode'] == 'O'][:2]
    h.data('PATCH', f"/wards/me/schedules/{jan['id']}/cells", {'baseVersion': jan['version'], 'changes': [
        {'nurseId': nurse['id'], 'date': d, 'dutyCode': 'AL'} for d in offs]})
    jan = h.data('GET', f"/wards/me/schedules/{jan['id']}")
    assert next(s for s in jan['statistics'] if s['nurseId'] == nurse['id'])['remainingOff'] == cut + 2
    confirm_schedule(h, jan)

    feb = h.data('POST', '/wards/me/schedules', {'yearMonth': '2027-02'}, status=201)
    stat = next(s for s in feb['statistics'] if s['nurseId'] == nurse['id'])
    assert stat['offCarry'] == cut + 2 and stat['offTarget'] == feb['offTarget'] + cut + 2
    assert h.generation(f"/wards/me/schedules/{feb['id']}/generations", {'maxSeconds': 5})['status'] == 'SUCCEEDED'
    feb = h.data('GET', f"/wards/me/schedules/{feb['id']}")
    o = {n['id']: sum(c['dutyCode'] == 'O' for c in feb['cells'] if c['nurseId'] == n['id'])
         for n in feb['nurses'] if n['role'] != 'HEAD_NURSE'}
    carry = {s['nurseId']: s['offCarry'] for s in feb['statistics']}
    # 2월 생성에 이월이 반영된다: 이월을 더 많이 받은 사람이 그만큼 더 쉰다 (덜 주는 O는 모두 같게 ±1)
    least = min(carry[n] for n in o)
    assert all(o[nurse['id']] >= o[n] + (carry[nurse['id']] - least) - 1 for n in o if carry[n] == least), (o, carry)


def test_keep_entered_regeneration_survives_conflicting_edits_and_new_nurse():
    """
    손으로 고친 칸이 필수 규칙과 부딪치고 새 간호사까지 들어온 달에서 '넣어 둔 근무 그대로 두기'로 다시 짜도
    해가 나와야 한다. 꼭 바꿔야 하는 칸만 바뀌고 나머지 넣어 둔 칸은 그대로다 (#99)
    """
    h = ward_head(2, 2, 2)
    add_nurses(h, 12)
    s = h.data('POST', '/wards/me/schedules', {'yearMonth': '2027-01'}, status=201)
    assert h.generation(f"/wards/me/schedules/{s['id']}/generations", {'maxSeconds': 10})['status'] == 'SUCCEEDED'
    s = h.data('GET', f"/wards/me/schedules/{s['id']}")
    day = '2027-01-04'
    edits = [c['nurseId'] for c in s['cells'] if c['date'] == day and c['dutyCode'] == 'O'][:3]
    h.data('PATCH', f"/wards/me/schedules/{s['id']}/cells", {'baseVersion': s['version'], 'changes': [
        {'nurseId': n, 'date': day, 'dutyCode': 'D'} for n in edits]})
    new = h.data('POST', '/wards/me/nurses', {**NURSE, 'name': '새사람'}, status=201)['id']
    s = h.data('GET', f"/wards/me/schedules/{s['id']}")
    before = {(c['nurseId'], c['date']): c['dutyCode'] for c in s['cells'] if c['dutyCode'] not in (None, 'AL', 'ED')}
    job = h.generation(f"/wards/me/schedules/{s['id']}/generations",
                       {'maxSeconds': 10, 'fixedCells': [{'nurseId': n, 'date': d} for n, d in before]})
    assert job['status'] == 'SUCCEEDED', job.get('conflicts')
    after = {(c['nurseId'], c['date']): c['dutyCode'] for c in h.data('GET', f"/wards/me/schedules/{s['id']}")['cells']}
    changed = [k for k, x in before.items() if after[k] != x]
    assert len(changed) == job['metrics']['changedKeptCells'] <= 6
    assert any(after[(new, d)] in ('D', 'E', 'N') for n, d in after if n == new)


def test_empty_cells_do_not_carry_whole_off_target():
    """빈 칸이 남은 채 확정돼도 그 칸은 쉰 날로 보고, 근무를 하나도 넣지 않은 사람의 O 목표가 통째로 이월되지 않는다 (#98)"""
    h = ward_head(1, 1, 1)
    add_nurses(h, 6)
    jan = h.data('POST', '/wards/me/schedules', {'yearMonth': '2027-01'}, status=201)
    assert h.generation(f"/wards/me/schedules/{jan['id']}/generations", {'maxSeconds': 5})['status'] == 'SUCCEEDED'
    late = h.data('POST', '/wards/me/nurses', {**NURSE, 'name': '늦게온사람'}, status=201)['id']
    jan = h.data('GET', f"/wards/me/schedules/{jan['id']}")
    assert all(c['dutyCode'] is None for c in jan['cells'] if c['nurseId'] == late)
    nurse = next(n for n in jan['nurses'] if n['role'] != 'HEAD_NURSE' and n['id'] != late)
    cut = next(s for s in jan['statistics'] if s['nurseId'] == nurse['id'])['remainingOff']  # 생성 때 덜 준 O
    offs = [c['date'] for c in jan['cells'] if c['nurseId'] == nurse['id'] and c['dutyCode'] == 'O'][:2]
    h.data('PATCH', f"/wards/me/schedules/{jan['id']}/cells", {'baseVersion': jan['version'], 'changes': [
        {'nurseId': nurse['id'], 'date': d, 'dutyCode': 'AL'} for d in offs]})
    confirm_schedule(h, h.data('GET', f"/wards/me/schedules/{jan['id']}"))

    feb = h.data('POST', '/wards/me/schedules', {'yearMonth': '2027-02'}, status=201)
    carry = {s['nurseId']: s['offCarry'] for s in feb['statistics']}
    assert carry[late] == 0
    assert carry[nurse['id']] == cut + 2
