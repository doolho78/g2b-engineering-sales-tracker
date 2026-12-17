"""선택 항목 사내 보고서 출력 모듈 (Excel / PDF).

입력: database.load_projects() 형태의 DataFrame 중 출력할 행 (보고서 15개 열 포함)
출력: bytes  → st.download_button에 그대로 전달

  to_excel(df, ...)  openpyxl  : 제목·조회기준, 헤더 색·얇은 테두리, 열 너비 최적화,
                                 줄바꿈·행 높이, 가로 인쇄(fitToWidth=1)
  to_pdf(df, ...)    reportlab : 맑은 고딕, A3/A4 가로, 15열 비율 배분, 셀 자동 줄바꿈

복수예가 사정률 요약 (주간 보고서)
  rate_summary = database.rate_summary(...) DataFrame 을 넘기면
  Excel은 '복수예가 사정률 요약' 별도 시트, PDF는 새 페이지에 요약 표를 추가.

변동분 강조 (주간 보고서)
  changes = {project_id: {바뀐 열, ...}} 를 넘기면 해당 셀만 붉은색(#DC2626) 굵은 글씨,
  나머지는 검정 글씨. df에 'id' 열이 있어야 함. (database.diff_against_snapshot 결과)
"""
from __future__ import annotations

import math
import unicodedata
from datetime import datetime
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A3, A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from database import RATE_SUMMARY_COLUMNS, REPORT_COLUMNS

DEFAULT_TITLE = "도로설계 용역 수주영업 현황"
AMOUNT_COL = "부가세포함금액"

# 한글 폰트 후보 (앞에서부터 존재하는 것 사용)
FONT_CANDIDATES = [
    ("C:/Windows/Fonts/malgun.ttf", "C:/Windows/Fonts/malgunbd.ttf"),
    ("C:/Windows/Fonts/NanumGothic.ttf", "C:/Windows/Fonts/NanumGothicBold.ttf"),
    # Linux (Streamlit Community Cloud): packages.txt 의 fonts-nanum 으로 설치되는 경로
    ("/usr/share/fonts/truetype/nanum/NanumGothic.ttf", "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"),
    ("/usr/share/fonts/nanum/NanumGothic.ttf", "/usr/share/fonts/nanum/NanumGothicBold.ttf"),
]

# 열별 (Excel 최소 너비, 최대 너비, PDF 비율 가중치)
COLUMN_SPEC = {
    "발주처":       (12, 18, 7),
    "사업명":       (24, 42, 14),
    AMOUNT_COL:     (10, 14, 6),      # 원 단위 PDF는 to_pdf에서 가중치 상향
    "발주단계":     (9, 12, 6),
    "발주시기":     (10, 11, 5),
    "해당부서":     (9, 14, 5),
    "발주청담당":   (16, 24, 9),
    "본부":         (7, 12, 4),
    "책임자":       (7, 10, 4),
    "보조자":       (7, 10, 4),
    "전차사":       (9, 16, 5),
    "공동도급":     (10, 20, 6),
    "수주여부":     (7, 9, 4),
    "진행상황":     (24, 45, 13),
    "비고":         (10, 24, 7),
}
CENTER_COLUMNS = {"발주단계", "발주시기", "본부", "책임자", "보조자", "수주여부"}

HEADER_FILL_HEX = "D9E1F2"
CHANGED_HEX = "DC2626"        # 이번 주 신규·변경 셀 (붉은색 굵은 글씨)
LINE_HEIGHT_PT = 15

RATE_SHEET_TITLE = "복수예가 사정률 요약"
RATE_INT_COLS = {"표본 수 n", "PQ 대상 n", "PQ 비대상 n"}
RATE_WIDTHS = [20, 11, 15, 14, 11, 14, 12, 15, 25]     # Excel 열 너비 (RATE_SUMMARY_COLUMNS 순)
RATE_NOTE = ("분석 대상: 기술용역 개찰결과(일반용역·업무구분 미확인 제외), 사정률 = 예정가격 ÷ 기초금액 × 100 "
             "(90~110% 범위만). PQ 대상 = 추정가격(부가세 제외) 2.3억 원 이상, PQ 비대상 = 2.3억 원 미만 일반입찰. "
             "추정가격은 원공고 값, 없으면 기초금액(또는 배정예산) ÷ 1.1 로 환산. 표본 1건 이하이면 σ는 빈칸.")


def _rate_cell_text(col: str, v) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return ""
    if col in RATE_INT_COLS:
        return f"{int(v):,}"
    if isinstance(v, (int, float)):
        return f"{v:.3f}"
    return str(v)


def default_filename(ext: str) -> str:
    return f"수주영업현황_{datetime.now():%Y%m%d_%H%M}.{ext}"


# ──────────────────────────────────────────────────────────────
# 공통 준비
# ──────────────────────────────────────────────────────────────
def amount_header(unit: str) -> str:
    return f"{AMOUNT_COL}\n({unit})"


def amount_value(won, unit: str) -> float | None:
    if won is None or (isinstance(won, float) and math.isnan(won)):
        return None
    return round(won / 1_000_000) if unit == "백만원" else int(won)


def amount_text(won, unit: str) -> str:
    v = amount_value(won, unit)
    return "" if v is None else f"{v:,}"


def _prepare(df: pd.DataFrame) -> pd.DataFrame:
    """보고서 15개 열만 순서대로, 텍스트 결측값은 빈 문자열로."""
    out = df.reindex(columns=REPORT_COLUMNS).copy()
    for c in REPORT_COLUMNS:
        if c != AMOUNT_COL:
            out[c] = out[c].fillna("").astype(str).str.replace("\r\n", "\n")
    return out.reset_index(drop=True)


def _display_width(text: str) -> int:
    """한글·전각 2, 그 외 1로 센 표시 폭."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _wrapped_lines(text: str, width_chars: float) -> int:
    """열 너비(문자 단위)에서 줄바꿈 포함 예상 줄 수."""
    if not text:
        return 1
    usable = max(width_chars - 1, 1)
    return sum(max(1, math.ceil(_display_width(line) / usable)) for line in str(text).split("\n"))


def _subtitle(query_info: str, count: int) -> str:
    parts = [f"출력일시: {datetime.now():%Y-%m-%d %H:%M}", f"총 {count}건"]
    if query_info:
        parts.insert(0, f"조회 기준: {query_info}")
    return "   |   ".join(parts)


def _row_changes(df: pd.DataFrame, changes: dict[int, set[str]] | None) -> list[set[str]]:
    """행 순서대로 붉게 표시할 열 집합."""
    if not changes or "id" not in df.columns:
        return [set() for _ in range(len(df))]
    return [changes.get(int(i), set()) for i in df["id"]]


def _legend(changes: dict | None, legend: str) -> str:
    if changes is None:
        return ""
    return legend or "붉은색 굵은 글씨 = 직전 주간 보고서 이후 신규 등록·변경된 항목"


# ──────────────────────────────────────────────────────────────
# Excel
# ──────────────────────────────────────────────────────────────
def to_excel(df: pd.DataFrame, title: str = DEFAULT_TITLE, query_info: str = "",
             amount_unit: str = "백만원", paper: str = "A3",
             changes: dict[int, set[str]] | None = None, legend: str = "",
             rate_summary: pd.DataFrame | None = None, rate_info: str = "") -> bytes:
    marks = _row_changes(df, changes)
    data = _prepare(df)
    ncol = len(REPORT_COLUMNS)
    last_col = get_column_letter(ncol)

    wb = Workbook()
    ws = wb.active
    ws.title = "수주영업현황"

    thin = Side(style="thin", color="808080")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    base_font = "맑은 고딕"

    # 제목·조회 기준 (1~2행), 3행 공백, 4행 헤더
    ws.merge_cells(f"A1:{last_col}1")
    ws["A1"] = title
    ws["A1"].font = Font(name=base_font, size=16, bold=True)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30
    ws.merge_cells(f"A2:{last_col}2")
    ws["A2"] = _subtitle(query_info, len(data))
    ws["A2"].font = Font(name=base_font, size=10, color="404040")
    ws["A2"].alignment = Alignment(horizontal="right", vertical="center")
    if note := _legend(changes, legend):     # 3행: 변동분 범례
        ws.merge_cells(f"A3:{last_col}3")
        ws["A3"] = "■ " + note
        ws["A3"].font = Font(name=base_font, size=10, bold=True, color=CHANGED_HEX)
        ws["A3"].alignment = Alignment(horizontal="left", vertical="center")

    header_row = 4
    headers = [amount_header(amount_unit) if c == AMOUNT_COL else c for c in REPORT_COLUMNS]
    for ci, h in enumerate(headers, 1):
        cell = ws.cell(row=header_row, column=ci, value=h)
        cell.font = Font(name=base_font, size=10, bold=True)
        cell.fill = PatternFill("solid", fgColor=HEADER_FILL_HEX)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    ws.row_dimensions[header_row].height = 32

    # 열 너비 최적화: 내용 최장 줄 기준, 열별 최소·최대 범위로 제한
    widths = {}
    for ci, col in enumerate(REPORT_COLUMNS, 1):
        lo, hi, _ = COLUMN_SPEC[col]
        if col == AMOUNT_COL:
            longest = max([len(amount_text(v, amount_unit)) for v in data[col]] + [0])
        else:
            longest = max([_display_width(line) for v in data[col] for line in v.split("\n")] + [0])
        widths[col] = min(max(longest + 2, lo), hi)
        ws.column_dimensions[get_column_letter(ci)].width = widths[col]

    # 데이터
    for ri, (row, mark) in enumerate(zip(data.itertuples(index=False), marks), header_row + 1):
        max_lines = 1
        for ci, col in enumerate(REPORT_COLUMNS, 1):
            val = getattr(row, col)
            if col == AMOUNT_COL:
                cell = ws.cell(row=ri, column=ci, value=amount_value(val, amount_unit))
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell = ws.cell(row=ri, column=ci, value=val)
                cell.alignment = Alignment(
                    horizontal="center" if col in CENTER_COLUMNS else "left",
                    vertical="center", wrap_text=True,
                )
                max_lines = max(max_lines, _wrapped_lines(val, widths[col]))
            cell.font = (Font(name=base_font, size=10, bold=True, color=CHANGED_HEX) if col in mark
                         else Font(name=base_font, size=10, color="000000"))
            cell.border = border
        # openpyxl은 자동 맞춤을 계산하지 않으므로 줄 수로 행 높이 지정
        ws.row_dimensions[ri].height = max(max_lines * LINE_HEIGHT_PT + 4, 20)

    # 인쇄 설정: 가로, 한 페이지 너비에 맞춤, 헤더 행 반복
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A3 if paper == "A3" else ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = ws.page_margins.right = 0.4
    ws.page_margins.top = ws.page_margins.bottom = 0.5
    ws.print_options.horizontalCentered = True
    ws.print_title_rows = f"{header_row}:{header_row}"
    ws.oddFooter.center.text = "&P / &N"
    ws.freeze_panes = ws.cell(row=header_row + 1, column=4)   # 헤더 + 발주단계·발주처·사업명 고정
    ws.auto_filter.ref = f"A{header_row}:{last_col}{max(header_row + len(data), header_row)}"

    if rate_summary is not None:
        _excel_rate_sheet(wb, rate_summary, rate_info, paper, base_font, border)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _excel_rate_sheet(wb: Workbook, summary: pd.DataFrame, info: str, paper: str, base_font: str,
                      border: Border) -> None:
    """'복수예가 사정률 요약' 시트: 4개 광역 권역별 n·μ·σ, PQ 대상/비대상 평균."""
    ws = wb.create_sheet(RATE_SHEET_TITLE)
    cols = RATE_SUMMARY_COLUMNS
    last = get_column_letter(len(cols))
    ws.merge_cells(f"A1:{last}1")
    ws["A1"] = f"{RATE_SHEET_TITLE} (기술용역)"
    ws["A1"].font = Font(name=base_font, size=14, bold=True)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 26
    ws.merge_cells(f"A2:{last}2")
    ws["A2"] = "   |   ".join(x for x in [info, f"출력일시: {datetime.now():%Y-%m-%d %H:%M}"] if x)
    ws["A2"].font = Font(name=base_font, size=10, color="404040")
    ws["A2"].alignment = Alignment(horizontal="right", vertical="center")
    header_row = 4
    for ci, h in enumerate(cols, 1):
        c = ws.cell(row=header_row, column=ci, value=h)
        c.font = Font(name=base_font, size=10, bold=True)
        c.fill = PatternFill("solid", fgColor=HEADER_FILL_HEX)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
        ws.column_dimensions[get_column_letter(ci)].width = RATE_WIDTHS[ci - 1]
    ws.row_dimensions[header_row].height = 30
    last_idx = len(summary) - 1
    for ri, rec in enumerate(summary.itertuples(index=False), header_row + 1):
        total = ri - header_row - 1 == last_idx            # 마지막 행 = 4개 권역 합계
        for ci, col in enumerate(cols, 1):
            v = rec[ci - 1]
            empty = v is None or (isinstance(v, float) and math.isnan(v))
            c = ws.cell(row=ri, column=ci, value=None if empty else (int(v) if col in RATE_INT_COLS else v))
            if col in RATE_INT_COLS:
                c.number_format = "#,##0"
            elif ci > 1 and col != "개찰 기간":
                c.number_format = "0.000"
            c.alignment = Alignment(horizontal="left" if ci == 1 else "center" if col == "개찰 기간" else "right",
                                    vertical="center")
            c.font = Font(name=base_font, size=10, bold=total)
            c.border = border
            if total:
                c.fill = PatternFill("solid", fgColor="F2F2F2")
        ws.row_dimensions[ri].height = 20
    note_row = header_row + len(summary) + 2
    ws.merge_cells(f"A{note_row}:{last}{note_row}")
    ws[f"A{note_row}"] = "※ " + RATE_NOTE
    ws[f"A{note_row}"].font = Font(name=base_font, size=9, color="404040")
    ws[f"A{note_row}"].alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[note_row].height = 48
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A3 if paper == "A3" else ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_options.horizontalCentered = True


# ──────────────────────────────────────────────────────────────
# PDF
# ──────────────────────────────────────────────────────────────
_FONT_REGISTERED: tuple[str, str] | None = None


def _register_korean_font() -> tuple[str, str]:
    global _FONT_REGISTERED
    if _FONT_REGISTERED:
        return _FONT_REGISTERED
    for regular, bold in FONT_CANDIDATES:
        if Path(regular).exists():
            pdfmetrics.registerFont(TTFont("KR", regular))
            bold_name = "KR"
            if Path(bold).exists():
                pdfmetrics.registerFont(TTFont("KR-Bold", bold))
                bold_name = "KR-Bold"
            _FONT_REGISTERED = ("KR", bold_name)
            return _FONT_REGISTERED
    raise FileNotFoundError("한글 폰트(맑은 고딕 malgun.ttf)를 찾을 수 없습니다: " + str(FONT_CANDIDATES))


def _para_text(text: str) -> str:
    return escape(str(text)).replace("\n", "<br/>")


def to_pdf(df: pd.DataFrame, title: str = DEFAULT_TITLE, query_info: str = "",
           amount_unit: str = "백만원", paper: str = "A3",
           changes: dict[int, set[str]] | None = None, legend: str = "",
           rate_summary: pd.DataFrame | None = None, rate_info: str = "") -> bytes:
    marks = _row_changes(df, changes)
    data = _prepare(df)
    font, font_bold = _register_korean_font()

    pagesize = landscape(A3 if paper == "A3" else A4)
    font_size = 8 if paper == "A3" else 6
    margin = 10 * mm

    cell = ParagraphStyle("cell", fontName=font, fontSize=font_size, leading=font_size * 1.3,
                          wordWrap="CJK")   # CJK: 한글을 글자 단위로 줄바꿈 → 셀 밖으로 넘치지 않음
    cell_c = ParagraphStyle("cell_c", parent=cell, alignment=TA_CENTER)
    cell_r = ParagraphStyle("cell_r", parent=cell, alignment=TA_RIGHT)
    head = ParagraphStyle("head", parent=cell_c, fontName=font_bold)
    red = colors.HexColor("#" + CHANGED_HEX)
    hot = {k: ParagraphStyle(k + "_hot", parent=v, fontName=font_bold, textColor=red)
           for k, v in {"l": cell, "c": cell_c, "r": cell_r}.items()}
    legend_style = ParagraphStyle("legend", fontName=font_bold, fontSize=9, leading=11, textColor=red)
    title_style = ParagraphStyle("title", fontName=font_bold, fontSize=16, leading=20, alignment=TA_CENTER)
    sub_style = ParagraphStyle("sub", fontName=font, fontSize=8, leading=10, alignment=TA_RIGHT,
                               textColor=colors.HexColor("#404040"))

    # 열 너비: 가중치 비율로 인쇄 가능 폭 전체를 배분 → 표가 오른쪽으로 잘리지 않음
    avail = pagesize[0] - 2 * margin
    weights = [COLUMN_SPEC[c][2] for c in REPORT_COLUMNS]
    if amount_unit == "원":   # '1,250,000,000' 13자리가 한 줄에 들어가도록
        weights[REPORT_COLUMNS.index(AMOUNT_COL)] = 9 if paper == "A4" else 8
    col_widths = [avail * w / sum(weights) for w in weights]

    header = [Paragraph(_para_text(amount_header(amount_unit) if c == AMOUNT_COL else c), head)
              for c in REPORT_COLUMNS]
    rows = [header]
    for row, mark in zip(data.itertuples(index=False), marks):
        cells = []
        for col in REPORT_COLUMNS:
            val = getattr(row, col)
            if col == AMOUNT_COL:
                cells.append(Paragraph(amount_text(val, amount_unit), hot["r"] if col in mark else cell_r))
            else:
                align = "c" if col in CENTER_COLUMNS else "l"
                base = cell_c if align == "c" else cell
                cells.append(Paragraph(_para_text(val), hot[align] if col in mark else base))
        rows.append(cells)

    table = LongTable(rows, colWidths=col_widths, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#" + HEADER_FILL_HEX)),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#808080")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2.5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2.5),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont(font, 7)
        canvas.drawCentredString(pagesize[0] / 2, margin / 2, f"- {doc.page} -")
        canvas.restoreState()

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=pagesize, leftMargin=margin, rightMargin=margin,
                            topMargin=margin, bottomMargin=margin, title=title)
    story = [Paragraph(escape(title), title_style), Spacer(1, 3 * mm),
             Paragraph(escape(_subtitle(query_info, len(data))), sub_style), Spacer(1, 2 * mm)]
    if note := _legend(changes, legend):
        story += [Paragraph("■ " + escape(note), legend_style), Spacer(1, 2 * mm)]
    story.append(table)
    if rate_summary is not None:
        story += _pdf_rate_section(rate_summary, rate_info, avail, font, font_bold, font_size + 1)
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def _pdf_rate_section(summary: pd.DataFrame, info: str, avail: float, font: str, font_bold: str,
                      size: float) -> list:
    """새 페이지: 복수예가 사정률 요약 표."""
    cols = RATE_SUMMARY_COLUMNS
    h2 = ParagraphStyle("rate_h2", fontName=font_bold, fontSize=14, leading=18)
    sub = ParagraphStyle("rate_sub", fontName=font, fontSize=8, leading=10, alignment=TA_RIGHT,
                         textColor=colors.HexColor("#404040"))
    cell = ParagraphStyle("rate_cell", fontName=font, fontSize=size, leading=size * 1.3, wordWrap="CJK")
    cell_r = ParagraphStyle("rate_r", parent=cell, alignment=TA_RIGHT)
    cell_c = ParagraphStyle("rate_c", parent=cell, alignment=TA_CENTER)
    head = ParagraphStyle("rate_head", parent=cell_c, fontName=font_bold)
    bold = {k: ParagraphStyle(k.name + "_b", parent=k, fontName=font_bold) for k in (cell, cell_r, cell_c)}
    note = ParagraphStyle("rate_note", fontName=font, fontSize=8, leading=11, textColor=colors.HexColor("#404040"),
                          wordWrap="CJK")
    rows = [[Paragraph(escape(c), head) for c in cols]]
    last_idx = len(summary) - 1
    for i, rec in enumerate(summary.itertuples(index=False)):
        line = []
        for ci, col in enumerate(cols):
            st_ = cell if ci == 0 else cell_c if col == "개찰 기간" else cell_r
            line.append(Paragraph(escape(_rate_cell_text(col, rec[ci])), bold[st_] if i == last_idx else st_))
        rows.append(line)
    weights = [16, 8, 11, 11, 8, 11, 8, 11, 18]
    table = Table(rows, colWidths=[avail * w / sum(weights) for w in weights], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#" + HEADER_FILL_HEX)),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#F2F2F2")),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#808080")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    out = [PageBreak(), Paragraph(f"{RATE_SHEET_TITLE} (기술용역)", h2), Spacer(1, 2 * mm)]
    if info:
        out += [Paragraph(escape(info), sub), Spacer(1, 2 * mm)]
    return out + [table, Spacer(1, 3 * mm), Paragraph("※ " + escape(RATE_NOTE), note)]
