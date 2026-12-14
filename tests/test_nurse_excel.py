"""간호사 엑셀 양식 다운로드·일괄 등록."""
import io
from pathlib import Path

from openpyxl import load_workbook

from app.business.common import today_kst
from conftest import Api, add_nurses, err, ward_head


def _template(h):
    response = h("GET", "/wards/me/nurses/import-template.xlsx")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    return load_workbook(io.BytesIO(response.content))


def test_export_roster_scopes_to_head_ward_and_keeps_names_as_text():
    h = ward_head()
    add_nurses(h, 1, prefix="=2+3")
    add_nurses(ward_head(), 1, prefix="다른병동")
    path = "/wards/me/nurses/export.xlsx"
    err(Api()("GET", path), 401, "UNAUTHENTICATED")
    response = h("GET", path)
    assert response.status_code == 200
    sheet = load_workbook(io.BytesIO(response.content)).active
    data = {row[0].value: row[0].data_type for row in list(sheet.rows)[1:]}
    assert data == {"=2+300": "s", "수간호사": "s"}


def test_exported_roster_can_be_uploaded_to_another_ward():
    """명단 내보내기의 권한·소속 종료일 열은 등록할 때 읽지 않고 넘긴다."""
    source = ward_head()
    add_nurses(source, 2, prefix="내보낸")
    exported = source("GET", "/wards/me/nurses/export.xlsx").content
    workbook = load_workbook(io.BytesIO(exported))
    sheet = workbook.active
    assert [cell.value for cell in sheet[1]][-2:] == ["권한", "소속 종료일"]
    for row in range(sheet.max_row, 1, -1):  # 수간호사 본인 행은 빼고 올린다
        if not str(sheet.cell(row, 1).value).startswith("내보낸"):
            sheet.delete_rows(row)

    result = ward_head().data("POST", "/wards/me/nurses/import.xlsx",
                              files={"file": ("roster.xlsx", _bytes(workbook))}, status=201)
    assert result["createdCount"] == 2


def _put(sheet, row: int, values) -> None:
    """양식에 미리 서식이 잡힌 2~501행에 사용자가 입력하듯 값을 쓴다. 성별을 빼면 여성"""
    values = list(values) + ["여성"] * (len(values) == 9)
    for column, value in enumerate(values, start=1):
        sheet.cell(row, column, value)


def _bytes(workbook) -> bytes:
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_download_template_and_import_nurses_atomically():
    h = ward_head()
    year = today_kst().year
    workbook = _template(h)
    sheet = workbook["간호사 등록"]
    assert [cell.value for cell in sheet[1]] == [
        "이름", "입사연도", "직종", "직급", "프리셉터", "총 경력(년)", "총 경력(개월)", "상태", "소속 시작일", "성별"]
    _put(sheet, 2, ["김차지", year - 6, "NURSE", "CHARGE", "N", 6, 0, "ACTIVE", "2025-01-01"])
    _put(sheet, 3, ["이프리", year - 5, "NURSE", "GENERAL", "Y", 5, 0, "ACTIVE", "2025-01-01"])
    _put(sheet, 4, ["박조무", year - 1, "NURSING_ASSISTANT", None, None, 1, 0, "ACTIVE",
                    "2025-01-01"])

    result = h.data("POST", "/wards/me/nurses/import.xlsx",
                    files={"file": ("nurses.xlsx", _bytes(workbook))}, status=201)
    assert result["createdCount"] == 3
    created = {n["name"]: n for n in result["nurses"]}
    assert created["김차지"]["dutyRole"] == "CHARGE"
    assert created["이프리"]["dutyRole"] == "GENERAL" and created["이프리"]["isPreceptor"]
    assert created["박조무"]["staffType"] == "NURSING_ASSISTANT" and created["박조무"]["skillLevel"] == 3


def test_nursing_assistant_excel_rejects_hidden_nurse_only_fields():
    h = ward_head()
    workbook = _template(h)
    year = today_kst().year - 1
    _put(workbook["간호사 등록"], 2,
         ["잘못된조무", year, "NURSING_ASSISTANT", "CHARGE", "Y", 1, 0, "ACTIVE", "2025-01-01"])
    response = h("POST", "/wards/me/nurses/import.xlsx", files={"file": ("nurses.xlsx", _bytes(workbook))})
    details = err(response, 422, "INVALID_NURSE_EXCEL")["details"]
    assert details["errors"] == [{
        "row": 2, "field": "직급", "reason": "간호조무사는 비워 두거나 GENERAL만 입력할 수 있습니다",
    }]


def test_invalid_import_rolls_back_all_rows():
    h = ward_head()
    year = today_kst().year - 6
    workbook = _template(h)
    sheet = workbook["간호사 등록"]
    _put(sheet, 2, ["등록되면안됨", year, "NURSE", "GENERAL", "N", 6, 0, "ACTIVE", "2025-01-01"])
    _put(sheet, 3, ["잘못된행", year, "NURSE", "GENERAL", "N", 5, 12, "ACTIVE", "2025-01-01"])
    response = h("POST", "/wards/me/nurses/import.xlsx", files={"file": ("nurses.xlsx", _bytes(workbook))})
    details = err(response, 422, "INVALID_NURSE_EXCEL")["details"]
    assert details["errors"][0]["field"] == "총 경력(개월)"
    assert not h.data("GET", "/wards/me/nurses?q=등록되면안됨")


def test_nurse_excel_is_head_only_and_rejects_invalid_file():
    err(Api()("GET", "/wards/me/nurses/import-template.xlsx"), 401, "UNAUTHENTICATED")
    h = ward_head()
    err(h("POST", "/wards/me/nurses/import.xlsx", files={"file": ("bad.xlsx", b"not xlsx")}),
        422, "INVALID_NURSE_EXCEL")


def test_non_ascii_digit_text_is_row_error():
    h = ward_head()
    workbook = _template(h)
    _put(workbook["간호사 등록"], 2,
         ["윗첨자", 2020, "NURSE", "GENERAL", "N", "²", 0, "ACTIVE", "2025-01-01"])
    response = h("POST", "/wards/me/nurses/import.xlsx", files={"file": ("nurses.xlsx", _bytes(workbook))})
    details = err(response, 422, "INVALID_NURSE_EXCEL")["details"]
    assert details["errors"] == [{"row": 2, "field": "총 경력(년)", "reason": "정수여야 합니다"}]


def test_career_months_is_required_like_single_nurse_creation():
    h = ward_head()
    workbook = _template(h)
    year = today_kst().year
    _put(workbook["간호사 등록"], 2,
         ["경력누락", year, "NURSE", "NEW", "N", None, 3, "ACTIVE", f"{year}-01-01"])
    response = h("POST", "/wards/me/nurses/import.xlsx", files={"file": ("nurses.xlsx", _bytes(workbook))})
    details = err(response, 422, "INVALID_NURSE_EXCEL")["details"]
    assert details["errors"] == [{"row": 2, "field": "총 경력(년)", "reason": "정수여야 합니다"}]


def test_row_limit_counts_blank_rows():
    h = ward_head()
    year = today_kst().year - 6
    workbook = _template(h)
    sheet = workbook["간호사 등록"]
    _put(sheet, 2, ["앞행", year, "NURSE", "GENERAL", "N", 6, 0, "ACTIVE", "2025-01-01"])
    _put(sheet, 3 + 500, ["멀리", year, "NURSE", "GENERAL", "N", 6, 0, "ACTIVE", "2025-01-01"])
    response = h("POST", "/wards/me/nurses/import.xlsx", files={"file": ("nurses.xlsx", _bytes(workbook))})
    err(response, 422, "INVALID_NURSE_EXCEL")
    assert not h.data("GET", "/wards/me/nurses?q=앞행")


def test_committed_sample_workbook_can_be_uploaded():
    h = ward_head()
    sample = Path(__file__).parents[1] / "docs" / "samples" / "nurse-import-test.xlsx"
    result = h.data("POST", "/wards/me/nurses/import.xlsx",
                    files={"file": (sample.name, sample.read_bytes())}, status=201)
    assert result["createdCount"] == 4
    assert {row["staffType"] for row in result["nurses"]} == {"NURSE", "NURSING_ASSISTANT"}
    created = {row["name"]: row for row in result["nurses"]}
    assert {name: row["careerMonths"] for name, row in created.items()} == {
        "김차지": 72, "이프리": 60, "박신규": 3, "최조무": 12,
    }
    assert created["박신규"]["skillLevel"] == 1 and created["박신규"]["gender"] == "MALE"


def test_import_reads_gender_and_requires_it():
    h = ward_head()
    year = today_kst().year
    workbook = _template(h)
    sheet = workbook["간호사 등록"]
    _put(sheet, 2, ["남간호", year - 2, "NURSE", "GENERAL", "N", 2, 0, "ACTIVE", "2025-01-01", "남성"])
    result = h.data("POST", "/wards/me/nurses/import.xlsx", files={"file": ("n.xlsx", _bytes(workbook))}, status=201)
    assert result["nurses"][0]["gender"] == "MALE"
    workbook = _template(h)
    _put(workbook["간호사 등록"], 2, ["무성별", year - 2, "NURSE", "GENERAL", "N", 2, 0, "ACTIVE", "2025-01-01", None])
    err(h("POST", "/wards/me/nurses/import.xlsx", files={"file": ("n.xlsx", _bytes(workbook))}), 422, "INVALID_NURSE_EXCEL")
