"""10/26 전환: 기존 데이터 보존. 빈 DB/기존 SQLite·PostgreSQL에서 재실행 가능."""
from sqlalchemy import inspect, text


def upgrade(engine):
    with engine.begin() as connection:
        if "wards" in inspect(connection).get_table_names():
            columns = {c["name"] for c in inspect(connection).get_columns("wards")}
            for name in ("share_code_hash", "share_code_salt"):
                if name not in columns:
                    connection.execute(text(f"ALTER TABLE wards ADD COLUMN {name} VARCHAR(64)"))
        if "nurses" in inspect(connection).get_table_names():
            columns = {c["name"] for c in inspect(connection).get_columns("nurses")}
            if "is_preceptor" not in columns:
                connection.execute(text("ALTER TABLE nurses ADD COLUMN is_preceptor BOOLEAN NOT NULL DEFAULT FALSE"))
            if "staff_type" not in columns:
                connection.execute(text("ALTER TABLE nurses ADD COLUMN staff_type VARCHAR(20) NOT NULL DEFAULT 'NURSE'"))
            if "gender" not in columns:
                connection.execute(text("ALTER TABLE nurses ADD COLUMN gender VARCHAR(20) NOT NULL DEFAULT 'FEMALE'"))
            connection.execute(text("UPDATE nurses SET is_preceptor = TRUE, duty_role = 'GENERAL' WHERE duty_role = 'PRECEPTOR'"))
        if "schedules" in inspect(connection).get_table_names():
            columns = {c["name"] for c in inspect(connection).get_columns("schedules")}
            if "confirmed_off_carry" not in columns:
                connection.execute(text("ALTER TABLE schedules ADD COLUMN confirmed_off_carry JSON"))
            if "daily_staffing" not in columns:
                connection.execute(text("ALTER TABLE schedules ADD COLUMN daily_staffing JSON"))
        if "ward_rules" in inspect(connection).get_table_names():
            # 잠긴 규칙(예: 11/30 NIGHT_REST)을 예전에 꺼 두었거나 완화한 병동도 화면·수정이 실제 적용과 같게 켜진 HARD로 맞춘다
            from app.domain.rule_catalog import CATALOG
            for code in (c for c, d in CATALOG.items() if d.locked):
                connection.execute(text("UPDATE ward_rules SET enabled = TRUE, severity = 'HARD' WHERE code = :code"),
                                   {"code": code})
