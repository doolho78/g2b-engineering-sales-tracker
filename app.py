"""도로설계 엔지니어링 수주영업 관리 웹앱 (Streamlit).

실행:  .venv\\Scripts\\python.exe -m streamlit run app.py

화면 구성
  - 사이드바 : 데이터 최신화(수집은 전일 기준 최근 1주일), 주간 정기 보고서(저장 폴더·즉시 생성 테스트),
               권역·발주단계·키워드 필터
  - 메인     : [발주관리 통합표] / [발주청별 현황] / [대시보드] 탭
               표에는 수집 기간과 무관하게 아직 종결되지 않은 누적 진행 사업 전체를 표시
               st.data_editor 표에서 출력선택·영업정보를 직접 편집 → [변경사항 DB 저장]
               표 아래 [영업정보 빠른 입력] 패널에서 한 행씩 칸별 입력

편집 상태 관리
  표마다 편집 내용(edited_rows)이 session_state에 남습니다. 저장·전체선택·필터 변경·수집
  버튼은 콜백에서 먼저 미저장 편집을 DB에 반영(persist_pending)한 뒤 표 상태를 초기화하므로,
  필터를 바꾸다가 입력 내용이 다른 행에 붙거나 사라지지 않습니다.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd
import streamlit as st

import dashboard
import database as db
import exporter
import pipeline
from api_client import (
    STAGE_AWARD, STAGE_BID, STAGE_CANCEL, STAGE_NOTICE, STAGE_OPENED, STAGE_PQ, STAGE_PRESPEC,
    G2B_MAIN_URL, REGION_LABELS, REGION_UNITS, REGIONS, UNIT_REGION, NaraApiClient, NaraApiError,
    classify_agency, query_window, resolve_service_key,
)

st.set_page_config(page_title="수주영업 관리", page_icon="🛣️", layout="wide")
if (_backup := db.init_db()) is not None:
    st.toast(f"이전 형식의 DB를 백업하고 새로 만들었습니다: {_backup.name}", icon="ℹ️")
if db.DB_FALLBACK_REASON:   # data 폴더에 쓸 수 없어 임시 경로(/tmp)로 전환된 경우
    st.warning(f"기본 DB 폴더에 쓸 수 없어 임시 경로({db.DB_PATH})를 사용합니다. 앱이 재시작되면 수집·입력 내용이 "
               "초기화될 수 있습니다.", icon=":material/warning:")

# ──────────────────────────────────────────────────────────────
# 상수
# ──────────────────────────────────────────────────────────────
EDITOR_PREFIX = "editor__"
# 행 높이가 64px를 넘어야 셀 안 텍스트가 여러 줄로 표시됨 (발주청담당 3줄)
ROW_HEIGHT = 90
# 사업명 링크 열: 셀 값 = '나라장터 상세 URL#사업명', 화면에는 # 뒤 사업명만 표시 (클릭 시 새 탭으로 원문)
LINK_COLUMN = "사업명링크"
PAGE_SIZES = [5, 10, 15, 20, 25, 30, 40, 50]
DEFAULT_PAGE_SIZE = 10

# 웹앱 표 열 순서 (보고서 15개 열 + 맨 앞 출력선택 + 사업명 뒤 공고번호)
TABLE_COLUMNS = [
    "출력선택", "발주단계", "발주처", LINK_COLUMN, "공고번호", "부가세포함금액", "발주시기",
    "해당부서", "발주청담당", "본부", "책임자", "보조자",
    "전차사", "공동도급", "수주여부", "진행상황", "비고",
]
USER_TEXT_COLUMNS = ["해당부서", "발주청담당", "본부", "책임자", "보조자",
                     "전차사", "공동도급", "수주여부", "진행상황", "비고"]
EDITABLE_COLUMNS = ["출력선택"] + USER_TEXT_COLUMNS
# 빠른 입력 패널에서 함께 편집하는 열 (발주청담당은 과장/팀장/담당 3칸으로 따로)
QUICK_FIELDS = ["해당부서", "본부", "책임자", "보조자", "전차사", "공동도급", "수주여부", "진행상황", "비고"]
SEARCH_COLUMNS = ["발주처", "사업명", "공고번호", "사전규격번호"] + USER_TEXT_COLUMNS

STAGE_FILTERS = {
    "전체": None,
    STAGE_PRESPEC: [STAGE_PRESPEC],
    STAGE_PQ: [STAGE_PQ],
    "입찰 (입찰공고·입찰·개찰)": [STAGE_NOTICE, STAGE_BID, STAGE_OPENED],
    STAGE_AWARD: [STAGE_AWARD],
    STAGE_CANCEL: [STAGE_CANCEL],
}
REGION_ORDER = {r: i for i, r in enumerate(REGIONS)} | {"기타": len(REGIONS)}


# ──────────────────────────────────────────────────────────────
# 미저장 편집 관리
# ──────────────────────────────────────────────────────────────
def _editor_keys() -> list[str]:
    return [k for k in st.session_state if str(k).startswith(EDITOR_PREFIX)]


def pending_changes() -> dict[int, dict]:
    """모든 표의 미저장 편집을 {id: {열: 값}}으로 모음 (같은 칸은 나중 표가 우선)."""
    sources: dict[str, list[int]] = st.session_state.get("_editor_sources", {})
    changes: dict[int, dict] = {}
    for key in _editor_keys():
        ids, state = sources.get(key), st.session_state.get(key)
        if not ids or not isinstance(state, dict):
            continue
        for pos, cols in (state.get("edited_rows") or {}).items():
            pos = int(pos)
            if pos < len(ids):
                changes.setdefault(ids[pos], {}).update(cols)
    return changes


def reset_editors() -> None:
    for k in _editor_keys():
        del st.session_state[k]


def apply_changes(df: pd.DataFrame, changes: dict[int, dict]) -> pd.DataFrame:
    """DB 형태 DataFrame에 표 편집 내용({id: {표 열: 값}})을 반영한 사본 반환."""
    if df.empty or not changes:
        return df
    out = df.copy().set_index("id", drop=False)
    for rid, cols in changes.items():
        if rid not in out.index:
            continue
        for col, val in cols.items():
            val = "" if val is None else val
            if col == "출력선택":
                out.at[rid, "보고서출력체크"] = bool(val)
            elif col == "발주청담당":
                # 줄바꿈 통일, 전부 지우면 기본 3줄로 복원
                val = str(val).replace("\r\n", "\n").strip("\n")
                out.at[rid, col] = val if val.strip() else db.DEFAULT_CONTACT
            elif col in db.USER_COLUMNS:
                out.at[rid, col] = val
    return out.reset_index(drop=True)


def persist_pending() -> int:
    """미저장 편집을 DB에 저장하고 표 상태 초기화. 실제 변경된 행 수 반환."""
    changes = pending_changes()
    saved = 0
    if changes:
        base = db.load_projects()
        base = base[base["id"].isin(list(changes))]
        saved = db.save_user_edits(apply_changes(base, changes))
    reset_editors()
    return saved


def flash(kind: str, msg: str) -> None:
    st.session_state.setdefault("_flash", []).append((kind, msg))


# ──────────────────────────────────────────────────────────────
# 콜백
# ──────────────────────────────────────────────────────────────
def on_save() -> None:
    n = persist_pending()
    flash("success" if n else "info", f"변경사항 {n}건을 DB에 저장했습니다." if n else "저장할 변경사항이 없습니다.")


def on_filter_change() -> None:
    n = persist_pending()
    st.session_state["page"] = 1   # 목록이 바뀌면 첫 페이지로
    if n:
        flash("info", f"필터 변경 전 미저장 변경 {n}건을 자동 저장했습니다.")


def on_check_all(checked: bool) -> None:
    persist_pending()
    ids = st.session_state.get("_visible_ids", [])
    db.set_report_check(ids, checked)
    flash("success", f"현재 목록 {len(ids)}건을 출력{'선택' if checked else '해제'}했습니다.")


def api_client() -> NaraApiClient:
    return NaraApiClient(service_key=st.session_state.get("api_key") or None)


def on_collect() -> None:
    persist_pending()
    try:
        with st.spinner("조달청 API 수집·병합 중… (개찰결과 누적 포함 1~3분)"):
            stats = pipeline.run_collection(api_client(), with_results=st.session_state.get("c_results", True))
    except NaraApiError as e:
        flash("error", f"수집 실패: {e}")
        return
    flash("success", pipeline.summary_text(stats))


def on_report_dir_change() -> None:
    v = (st.session_state.get("w_dir") or "").strip()
    db.set_meta(pipeline.META_REPORT_DIR, "" if not v or Path(v) == pipeline.DEFAULT_REPORT_DIR else v)


def on_weekly_test() -> None:
    """사이드바 '주간 정기 보고서 즉시 생성 테스트' → 작업 스케줄러와 같은 절차를 지금 실행."""
    persist_pending()
    ss = st.session_state
    try:
        with st.spinner("주간 정기 보고서 생성 중…"):
            res = pipeline.generate_weekly_report(
                out_root=(ss.get("w_dir") or "").strip() or None, collect=ss.get("w_collect", False),
                client=api_client(), paper=ss.get("r_paper", "A3"), save_snapshot=ss.get("w_snapshot", False))
    except NaraApiError as e:
        flash("error", f"주간 보고서 생성 실패(수집 오류): {e}")
        return
    except OSError as e:
        flash("error", f"주간 보고서 저장 실패: {e}")
        return
    ss["_weekly_result"] = res
    msg = (f"주간 보고서를 저장했습니다: {res['folder']} — 진행 중 {res['rows']}건 "
           f"(신규 {res['new_rows']} · 변경 {res['changed_rows']})")
    if "collect" in res:
        msg += " / " + pipeline.summary_text(res["collect"])
    flash("success", msg)


def on_page_move(delta: int) -> None:
    """페이지 이동 전 현재 페이지의 미저장 편집을 먼저 저장 (표 편집은 행 위치 기준이라)."""
    n = persist_pending()
    st.session_state["page"] = max(1, st.session_state.get("page", 1) + delta)
    if n:
        flash("info", f"페이지 이동 전 미저장 변경 {n}건을 자동 저장했습니다.")


def on_region_change() -> None:
    """권역을 빼면 그 권역의 세부 기관 선택도 함께 해제."""
    regions = st.session_state.get("f_regions") or REGIONS
    st.session_state["f_units"] = [u for u in st.session_state.get("f_units", []) if UNIT_REGION.get(u) in regions]
    on_filter_change()


def on_page_size_change() -> None:
    on_filter_change()
    st.session_state["page"] = 1


def on_quick_save(rid: int, token: str) -> None:
    """빠른 입력 패널 저장: 과장/팀장/담당 개별 칸 → 발주청담당 3줄로 합쳐 DB 저장."""
    persist_pending()   # 표의 미저장 편집을 먼저 반영
    ss = st.session_state
    base = db.load_projects()
    base = base[base["id"] == rid].copy()
    if base.empty:
        flash("error", "선택한 행을 찾을 수 없습니다.")
        return
    i = base.index[0]
    base.at[i, "발주청담당"] = db.join_contact({r: ss.get(f"qp_{token}_{r}", "") for r in db.CONTACT_ROLES})
    for col in QUICK_FIELDS:
        base.at[i, col] = ss.get(f"qp_{token}_{col}", "")
    n = db.save_user_edits(base)
    flash("success" if n else "info", "선택 행 영업정보를 저장했습니다." if n else "변경된 내용이 없습니다.")


# ──────────────────────────────────────────────────────────────
# 사이드바
# ──────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("🔄 데이터 수집")
    start, end = query_window()
    st.button("전일 기준 최근 1주일 데이터 최신화", type="primary", width="stretch", on_click=on_collect)
    st.caption(f"수집 구간: **{start:%Y-%m-%d %H:%M} ~ {end:%Y-%m-%d %H:%M}**  \n"
               "화면·보고서에는 이 구간과 관계없이 종결 전 누적 진행 사업이 모두 유지됩니다.")
    st.checkbox("개찰결과·복수예가도 함께 누적", value=True, key="c_results",
                help="같은 7일 구간의 개찰결과(예정가격·기초금액·1순위 투찰률)를 대시보드 분석용으로 쌓습니다.")
    last = db.get_meta("last_collected")
    if last:
        st.caption(f"마지막 최신화: {last}  \n(당시 구간 {db.get_meta('last_window')})")
    else:
        st.caption("아직 최신화한 기록이 없습니다.")
    # 인증키 순서: 사이드바 입력 → st.secrets(Streamlit Cloud Secrets) → .env·환경변수 (키 값은 표시하지 않음)
    _, key_source = resolve_service_key(st.session_state.get("api_key"))
    key_ok = bool(key_source)
    with st.expander("API 연동 설정", expanded=not key_ok):
        st.text_input("공공데이터포털 인증키 (Decoding)", type="password", key="api_key",
                      help="입력하면 이번 접속 동안 이 키를 사용합니다. 비워 두면 Streamlit Secrets → "
                           ".env 순서로 DATA_GO_KR_SERVICE_KEY를 찾습니다.")
        if key_ok:
            st.caption(f":material/check_circle: 인증키 확인됨 (출처: {key_source}) — 실제 조달청 Open API로만 수집합니다.")
        else:
            st.caption(":material/error: 인증키가 없습니다. 위에 입력하거나, Streamlit Cloud의 Secrets 또는 "
                       "로컬 .env에 DATA_GO_KR_SERVICE_KEY를 설정하세요.")
        if st.button("API 연결 점검 (3개 서비스)", width="stretch",
                     disabled=not key_ok, help="인증키로 각 서비스에 1건씩 시험 호출합니다."):
            client = NaraApiClient(service_key=st.session_state.get("api_key") or None)
            with st.spinner("조달청 API 점검 중…"):
                for name, ok, msg in client.check_services():
                    (st.success if ok else st.error)(f"**{name}**  \n{msg}")

    st.divider()
    st.header("📅 주간 정기 보고서")
    st.caption("매주 수요일 09:00 작업 스케줄러가 weekly_auto_report.bat을 실행해 Excel·PDF를 저장합니다 "
               "(등록 안내: WEEKLY_REPORT_SETUP.md). 직전 주간 보고서 대비 신규·변경 셀은 붉은색 굵은 글씨로 표시됩니다.")
    st.session_state.setdefault("w_dir", str(pipeline.report_root()))
    st.text_input("저장 폴더 (하위에 YYYY-MM-DD 폴더 생성)", key="w_dir", on_change=on_report_dir_change)
    st.checkbox("API 수집 후 생성", value=False, key="w_collect",
                help="끄면 현재 DB 상태로 보고서만 만듭니다. 켜면 정기 실행과 똑같이 최근 7일 수집·병합 후 생성합니다.")
    st.checkbox("다음 주 비교 기준(스냅샷)으로 저장", value=False, key="w_snapshot",
                help="정기 실행은 항상 저장합니다. 테스트 결과가 다음 정기 보고서의 비교 기준을 바꾸지 않게 하려면 끄세요.")
    st.button("주간 정기 보고서 즉시 생성 테스트", width="stretch", icon=":material/schedule_send:",
              on_click=on_weekly_test)
    if res := st.session_state.get("_weekly_result"):
        st.caption(f"저장 위치: `{res['folder']}`")
        w1, w2 = st.columns(2)
        for col, key, label, mime in (
                (w1, "excel", "Excel", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                (w2, "pdf", "PDF", "application/pdf")):
            path = Path(res[key])
            if path.exists():
                col.download_button(label, data=path.read_bytes(), file_name=path.name, mime=mime,
                                    on_click="ignore", width="stretch", key=f"w_dl_{key}")
    if last_weekly := db.get_meta("last_weekly_report"):
        st.caption(f"마지막 생성: {last_weekly.split('|')[0]}")

    st.divider()
    st.header("🔎 필터")
    regions = st.multiselect("발주처 권역", REGIONS, default=REGIONS, key="f_regions",
                             format_func=REGION_LABELS.get, on_change=on_region_change,
                             help="비우면 4개 권역 전체를 봅니다.") or REGIONS
    units = st.multiselect("세부 기관 (시·군·구 / 사업소 / 국토관리사무소)",
                           [u for r in regions for u in REGION_UNITS[r]], key="f_units",
                           on_change=on_filter_change, placeholder="선택하지 않으면 권역 전체",
                           help="고르면 선택한 기관만 표시합니다.")
    status_box = st.container(border=True)   # '필터 적용 발주처 현황' (목록 계산 후 채움)
    stage = st.selectbox("발주단계", list(STAGE_FILTERS), key="f_stage", on_change=on_filter_change)
    keyword = st.text_input("키워드 검색", key="f_keyword", on_change=on_filter_change,
                            placeholder="사업명·발주처·담당자 등 (공백=AND)")
    unit = st.radio("화면 금액 단위", ["백만원", "원"], horizontal=True, key="f_unit", on_change=on_filter_change)
    show_closed = st.toggle("종결 사업도 보기", key="f_closed", on_change=on_filter_change,
                            help="수주여부가 '미참여' 또는 '종결'인 사업은 기본 목록·보고서에서 빠집니다. "
                                 "낙찰자결정 단계 사업은 수집 때 자동으로 '종결' 처리됩니다(당사 '낙찰' 건 제외).")

    st.divider()
    st.header("📄 보고서 옵션")
    rpt_unit = st.radio("보고서 금액 단위", ["백만원", "원"], horizontal=True, key="r_unit",
                        help="사내 양식 기본: 백만원 (예: 1,250)")
    rpt_order = st.radio("보고서 정렬", ["발주청별", "공고일 최신순"], horizontal=True, key="r_order")
    rpt_paper = st.radio("용지 (가로)", ["A3", "A4"], horizontal=True, key="r_paper",
                         help="15개 열을 한 페이지 너비에 맞춥니다. A4는 글자가 작아집니다.")


# ──────────────────────────────────────────────────────────────
# 데이터 준비
# ──────────────────────────────────────────────────────────────
def apply_filters(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    cls = df["발주처"].fillna("").map(classify_agency)
    df = df.assign(_region=cls.str[0], _unit=cls.str[1])

    df = df[df["_region"].isin(regions)]
    if units:
        df = df[df["_unit"].isin(units)]

    if STAGE_FILTERS[stage]:
        df = df[df["발주단계"].isin(STAGE_FILTERS[stage])]

    terms = keyword.lower().split()
    if terms:
        text = df[SEARCH_COLUMNS].fillna("").astype(str).agg(" ".join, axis=1).str.lower()
        for t in terms:
            df = df[text.loc[df.index].str.contains(t, regex=False)]
    return df.sort_values(["공고일시", "id"], ascending=False)


def agency_order(df: pd.DataFrame) -> list[str]:
    """발주청 표시 순서: 대구 → 경북 → 기타, 각 광역 안에서 본청·산하기관 먼저, 이후 시·군 이름순."""
    if df.empty:
        return []
    return list(df.groupby("발주처")
                .agg(_r=("_region", lambda s: REGION_ORDER.get(s.iloc[0], 9)),
                     _u=("_unit", lambda s: "" if "본청" in s.iloc[0] else s.iloc[0]))
                .sort_values(["_r", "_u"]).index)


def sort_by_agency(df: pd.DataFrame) -> pd.DataFrame:
    """발주청별로 묶고 각 발주청 안은 공고일시 최신순."""
    rank = {a: i for i, a in enumerate(agency_order(df))}
    return (df.assign(_rank=df["발주처"].map(rank))
            .sort_values(["_rank", "공고일시", "id"], ascending=[True, False, False])
            .drop(columns="_rank"))


def to_view(df: pd.DataFrame) -> pd.DataFrame:
    view = df.rename(columns={"보고서출력체크": "출력선택"}).copy()
    for c in USER_TEXT_COLUMNS + ["발주처", "사업명", "발주단계", "발주시기"]:
        view[c] = view[c].fillna("")
    if unit == "백만원":
        view["부가세포함금액"] = view["부가세포함금액"] / 1_000_000
    # 사업명 링크: URL 뒤에 '#사업명'을 붙여 두고 display_text 정규식으로 사업명만 표시
    urls = view["상세링크"].fillna("").replace("", G2B_MAIN_URL)
    view[LINK_COLUMN] = urls + "#" + view["사업명"].str.replace("#", "＃", regex=False)
    return view


AMOUNT_LABEL = f"부가세포함금액({unit})"
COLUMN_CONFIG = {
    "출력선택": st.column_config.CheckboxColumn("출력선택", width="small", pinned=True,
                                             help="체크한 건만 보고서에 포함"),
    "발주단계": st.column_config.TextColumn("발주단계", width=88, pinned=True),
    "발주처": st.column_config.TextColumn("발주처", width=130, pinned=True),
    # 링크 열은 표 렌더러가 줄바꿈을 지원하지 않아 한 줄로 그려짐 (클릭 시 원문 새 창)
    LINK_COLUMN: st.column_config.LinkColumn(
        "사업명 (클릭 시 원문)", width="large", pinned=True, display_text=r"#(.+)$",
        help="사업명을 클릭하면 나라장터 공고 상세 페이지가 새 탭으로 열립니다."),
    "공고번호": st.column_config.TextColumn(
        "공고번호", width=130,
        help="입찰공고번호(R..BK..) 또는 사전규격등록번호(R..BD..). 셀 선택 후 Ctrl+C로 복사해 "
             "나라장터 검색창에 붙여넣으면 바로 조회됩니다."),
    "부가세포함금액": st.column_config.NumberColumn(AMOUNT_LABEL, format="localized", width=95),
    "발주시기": st.column_config.TextColumn("발주시기", width=90),
    "해당부서": st.column_config.TextColumn("해당부서", width=90),
    # 너비 110px: '과장: ○○○' 한 줄씩 넘어가도록 맞춘 값 (표는 줄바꿈 문자를 공백으로 그림)
    "발주청담당": st.column_config.TextColumn(
        "발주청담당", width=110,
        help="더블클릭하면 '과장: / 팀장: / 담당:' 3줄 편집창이 열립니다. 각 줄 끝에 이름을 입력하세요 "
             "(줄 이동은 방향키, 새 줄은 Shift+Enter)."),
    "본부": st.column_config.TextColumn("본부", width=80),
    "책임자": st.column_config.TextColumn("책임자", width=80),
    "보조자": st.column_config.TextColumn("보조자", width=80),
    "전차사": st.column_config.TextColumn("전차사", width=110),
    "공동도급": st.column_config.TextColumn("공동도급", width=140),
    "수주여부": st.column_config.SelectboxColumn("수주여부", options=db.ORDER_STATUS_OPTIONS, width=85),
    "진행상황": st.column_config.TextColumn(
        "진행상황", width=340,
        help="첫 줄은 공고 단계 이력(예: [12/05 사전규격공개] → [12/08 입찰공고])으로 수집 때마다 자동 갱신됩니다. "
             "그 아래 줄에 추진사항·메모를 입력하세요 (Shift+Enter로 줄바꿈)."),
    "비고": st.column_config.TextColumn("비고", width=160),
}


def render_editor(data: pd.DataFrame, key: str, alt: str) -> None:
    key = EDITOR_PREFIX + key
    st.session_state.setdefault("_editor_sources", {})[key] = data["id"].astype(int).tolist()
    st.data_editor(
        data[TABLE_COLUMNS],
        key=key,
        column_order=TABLE_COLUMNS,
        column_config=COLUMN_CONFIG,
        disabled=[c for c in TABLE_COLUMNS if c not in EDITABLE_COLUMNS],
        hide_index=True,
        num_rows="fixed",
        row_height=ROW_HEIGHT,
        height=40 + len(data) * (ROW_HEIGHT + 1),   # 페이지 단위로 나눠 보여 주므로 표 안 스크롤 없이 전부 표시
        width="stretch",
        alt=alt,
    )


# ──────────────────────────────────────────────────────────────
# 메인
# ──────────────────────────────────────────────────────────────
st.title("🛣️ 도로설계 수주영업 관리")

# 요청에 따라 표 영역에 줄바꿈 스타일 적용.
# 주의: st.data_editor 셀은 HTML이 아닌 캔버스에 그려지고, Streamlit이 그리기 전에 줄바꿈(\n)을
# 공백으로 바꾸므로 이 CSS는 셀 글자에는 영향을 주지 못함 (표 주변 HTML 요소에만 적용).
# 셀 안 3줄 확인·입력은 표 아래 '빠른 입력 패널'과 셀 더블클릭 편집창에서 가능.
st.html("""<style>
[class*="st-key-editor__"] * { white-space: normal !important; word-break: keep-all; line-height: 1.4 !important; }
</style>""")

all_df = db.load_projects(include_closed=show_closed)

for kind, msg in st.session_state.pop("_flash", []):
    if kind == "error":
        st.error(msg)
    else:   # 표 편집 직후 재실행으로 메시지가 사라지지 않도록 토스트 사용
        st.toast(msg, icon="✅" if kind == "success" else "ℹ️")

filtered = apply_filters(all_df)
st.session_state["_visible_ids"] = filtered["id"].astype(int).tolist() if not filtered.empty else []
pending = pending_changes()

m1, m2, m3, m4 = st.columns(4)
m1.metric("관리 대상 (종결 포함)" if show_closed else "진행 중 관리 대상", f"{len(all_df)}건",
          help=f"종결(미참여·종결) {db.count_closed()}건은 사이드바 '종결 사업도 보기'를 켜면 표시됩니다.")
m2.metric("현재 목록", f"{len(filtered)}건")
m3.metric("출력선택", f"{int(filtered['보고서출력체크'].sum()) if not filtered.empty else 0}건")
m4.metric("미저장 변경", f"{len(pending)}건")

# 출력 대상: 현재 화면 목록 중 출력선택 체크된 건 (저장 전 체크·편집도 반영)
report_df = apply_changes(filtered, pending) if not filtered.empty else filtered
if not report_df.empty:
    report_df = report_df[report_df["보고서출력체크"].astype(bool)]
    report_df = sort_by_agency(report_df) if rpt_order == "발주청별" else report_df
last_window = db.get_meta("last_window")
query_info = f"{last_window} (최신화 {db.get_meta('last_collected')})" if last_window else ""
export_kwargs = dict(query_info=query_info, amount_unit=rpt_unit, paper=rpt_paper)

b1, b2, b3, b4, b5 = st.columns([1, 1, 1.3, 1.4, 1.4])
b1.button("☑ 전체 선택", width="stretch", on_click=on_check_all, args=(True,),
          disabled=filtered.empty, help="현재 목록(필터 결과) 전체를 출력선택")
b2.button("☐ 전체 해제", width="stretch", on_click=on_check_all, args=(False,),
          disabled=filtered.empty, help="현재 목록(필터 결과) 전체를 출력해제")
b3.button("💾 변경사항 DB 저장", type="primary", width="stretch", on_click=on_save)

EXCEL_LABEL, PDF_LABEL = f"📊 선택 항목 Excel 출력 ({len(report_df)})", f"📕 선택 항목 PDF 출력 ({len(report_df)})"
if report_df.empty:
    no_sel = b4.button(EXCEL_LABEL, width="stretch") | b5.button(PDF_LABEL, width="stretch")
    if no_sel:
        st.warning("출력선택(체크)된 항목이 0건입니다. 표 맨 앞 체크박스로 보고서에 넣을 용역을 선택하세요.")
else:
    b4.download_button(
        EXCEL_LABEL, data=lambda: exporter.to_excel(report_df, **export_kwargs),
        file_name=exporter.default_filename("xlsx"), on_click="ignore", width="stretch",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    b5.download_button(
        PDF_LABEL, data=lambda: exporter.to_pdf(report_df, **export_kwargs),
        file_name=exporter.default_filename("pdf"), on_click="ignore", width="stretch",
        mime="application/pdf",
    )
st.caption("회색 열은 공고에서 수집되는 값입니다. 해당부서~비고는 셀을 더블클릭해 입력하고 [변경사항 DB 저장]을 누르세요. "
           "**사업명을 클릭**하면 나라장터 공고 상세가 새 탭으로 열립니다. 발주청담당 과장·팀장·담당 칸별 입력은 "
           "표 아래 **영업정보 빠른 입력**에서 할 수 있습니다. 진행상황 첫 줄의 단계 이력(취소·재공고 포함)은 수집할 때마다 자동 갱신됩니다. "
           "전체 선택·해제와 Excel/PDF 출력은 현재 페이지가 아니라 필터 결과 전체에 적용됩니다.")
if pending:
    st.warning(f"저장되지 않은 변경 {len(pending)}건이 있습니다.")


# ──────────────────────────────────────────────────────────────
# 사이드바: 필터 적용 발주처 현황
# ──────────────────────────────────────────────────────────────
def render_status_box(df: pd.DataFrame) -> None:
    with status_box:
        st.markdown("**:material/fact_check: 필터 적용 발주처 현황**")
        n_agency = df["발주처"].nunique() if not df.empty else 0
        st.caption(f"권역 {len(regions)}개 · 발주처 {n_agency}곳 · 용역 {len(df)}건"
                   + (f" · 세부 기관 {len(units)}곳 선택" if units else ""))
        for r in regions:
            sub = df[df["_region"] == r] if not df.empty else df
            st.markdown(f"**{REGION_LABELS[r]}** · {len(sub)}건")
            if sub.empty:
                st.caption("해당 용역 없음")
                continue
            counts = sub["발주처"].value_counts()
            st.caption("  \n".join(f"· {a} ({c}건)" for a, c in counts.items()))
        with st.expander("필터 포함 기관 범위"):
            for r in regions:
                scope = units and [u for u in units if UNIT_REGION.get(u) == r] or REGION_UNITS[r]
                if units and not [u for u in units if UNIT_REGION.get(u) == r]:
                    continue
                st.markdown(f"**{REGION_LABELS[r]}**")
                st.caption(", ".join(scope))
            st.caption("본청·산하기관에는 산하 공기업(대구도시개발공사·경북개발공사·경기주택도시공사(GH) 등)이 포함됩니다. "
                       "국가기관·대학·교육청·다른 지방국토청은 제외합니다.")


render_status_box(filtered)

# ── 페이지 넘김 ──────────────────────────────────────────────
page_size = st.session_state.get("page_size", DEFAULT_PAGE_SIZE)
total_pages = max(1, -(-len(filtered) // page_size))
st.session_state["page"] = page = min(max(1, st.session_state.get("page", 1)), total_pages)


def page_nav(where: str) -> None:
    """[이전] '1 / 3 페이지 (총 22건)' [다음] 이동 줄."""
    c_prev, c_info, c_next = st.columns([1, 2.2, 1], vertical_alignment="center")
    c_prev.button("◀ 이전 페이지", key=f"prev_{where}", width="stretch", disabled=page <= 1,
                  on_click=on_page_move, args=(-1,))
    c_info.markdown(f"**{page} / {total_pages} 페이지** (총 {len(filtered)}건)", text_alignment="center")
    c_next.button("다음 페이지 ▶", key=f"next_{where}", width="stretch", disabled=page >= total_pages,
                  on_click=on_page_move, args=(1,))


# ──────────────────────────────────────────────────────────────
# 영업정보 빠른 입력 (표 아래 유일한 패널)
# ──────────────────────────────────────────────────────────────
def render_quick_input(rows: pd.DataFrame, pfx: str) -> None:
    """현재 페이지 행 중 하나를 골라 발주청담당(과장·팀장·담당)·영업정보를 칸별로 입력."""
    labels = {int(r.id): f"[{r.발주단계}] {r.사업명}  ·  {r.발주처}" for r in rows.itertuples()}
    with st.expander(":material/edit_note: 영업정보 빠른 입력 (발주청담당 과장·팀장·담당 칸별 입력)", expanded=False):
        rid = st.selectbox("입력할 사업 (현재 페이지)", list(labels), format_func=labels.get, key=f"qp_{pfx}_select")
        if rid is None:
            return
        row = apply_changes(filtered[filtered["id"] == rid], pending).iloc[0]
        _quick_form(row, rid, pfx)


def _quick_form(row: pd.Series, rid: int, pfx: str) -> None:
    parts = db.split_contact(row["발주청담당"])
    values = {c: ("" if pd.isna(row[c]) else str(row[c])) for c in QUICK_FIELDS}
    # 저장·표 편집으로 값이 바뀌면 새 입력칸으로 다시 그리도록 값 기반 토큰 사용
    token = pfx + hashlib.md5(f"{rid}|{row['발주청담당']}|{values}".encode()).hexdigest()[:12]
    st.caption("저장하면 '과장: ○○ / 팀장: ○○ / 담당: ○○' 3줄로 합쳐져 보고서의 발주청담당 1칸에 출력됩니다. "
               "이름은 확인된 경우에만 입력하세요.")
    with st.form(f"qp_form_{token}"):
        c1, c2, c3 = st.columns(3)
        for col, role in zip((c1, c2, c3), db.CONTACT_ROLES):
            col.text_input(f"발주청담당 · {role}", value=parts[role], key=f"qp_{token}_{role}",
                           placeholder="이름 (확인된 경우만)")
        c1, c2, c3, c4 = st.columns(4)
        for col, name in zip((c1, c2, c3, c4), ("해당부서", "본부", "책임자", "보조자")):
            col.text_input(name, value=values[name], key=f"qp_{token}_{name}")
        c1, c2, c3 = st.columns([1.2, 1.6, 1])
        c1.text_input("전차사", value=values["전차사"], key=f"qp_{token}_전차사")
        c2.text_input("공동도급", value=values["공동도급"], key=f"qp_{token}_공동도급")
        options = db.ORDER_STATUS_OPTIONS + (
            [values["수주여부"]] if values["수주여부"] and values["수주여부"] not in db.ORDER_STATUS_OPTIONS else [])
        c3.selectbox("수주여부", options,
                     index=options.index(values["수주여부"]) if values["수주여부"] in options else 0,
                     key=f"qp_{token}_수주여부")
        st.text_area("진행상황 (첫 줄 단계 이력은 수집 때 자동 갱신)", value=values["진행상황"],
                     key=f"qp_{token}_진행상황", height=110)
        st.text_input("비고", value=values["비고"], key=f"qp_{token}_비고")
        st.form_submit_button("이 행 저장", type="primary", icon=":material/save:",
                              on_click=on_quick_save, args=(int(rid), token))


# ──────────────────────────────────────────────────────────────
# 탭
# ──────────────────────────────────────────────────────────────
tab_all, tab_group, tab_dash = st.tabs(["📋 발주관리 통합표", "🏢 발주청별 현황", "📊 발주·수주 시뮬레이션 대시보드"])

if filtered.empty:
    for t in (tab_all, tab_group):
        t.info("조건에 맞는 용역이 없습니다. 사이드바에서 데이터를 최신화하거나 필터를 조정하세요.")
else:
    view = to_view(filtered)
    lo, hi = (page - 1) * page_size, page * page_size

    def table_header(where: str) -> None:
        ctl_size, ctl_nav = st.columns([1, 3], vertical_alignment="bottom")
        if where == "all":   # 페이지당 건수 위젯은 하나만 (두 탭이 같은 설정을 공유)
            ctl_size.selectbox("페이지당 표시 건수", PAGE_SIZES, index=PAGE_SIZES.index(DEFAULT_PAGE_SIZE),
                               key="page_size", on_change=on_page_size_change, format_func=lambda n: f"{n}건씩 보기")
        else:
            ctl_size.caption(f"페이지당 {page_size}건 (통합표 탭에서 변경)")
        with ctl_nav:
            page_nav(f"top_{where}")

    with tab_all:
        table_header("all")
        page_rows = view.iloc[lo:hi]
        render_editor(page_rows, "all", alt="수주영업 관리 대상 용역 목록 (현재 페이지, 편집 가능)")
        if total_pages > 1:
            page_nav("bottom_all")
        render_quick_input(page_rows, "a")

    with tab_group:
        table_header("grp")
        st.caption("발주청 순서(대구 → 경북 → 경기 → 부산국토청)로 정렬한 목록을 같은 페이지 단위로 나눠 보여 줍니다. "
                   "한 탭에서 편집한 내용은 저장 후 다른 탭에 반영됩니다.")
        grouped = sort_by_agency(view).iloc[lo:hi]
        for agency in dict.fromkeys(grouped["발주처"]):    # 순서 유지
            g = grouped[grouped["발주처"] == agency]
            with st.expander(f"**{agency}** · {len(g)}건 (이 페이지)", expanded=True):
                render_editor(g, "grp_" + hashlib.md5(agency.encode()).hexdigest()[:10],
                              alt=f"{agency} 발주 용역 목록 (편집 가능)")
        if total_pages > 1:
            page_nav("bottom_grp")
        render_quick_input(grouped, "g")

with tab_dash:
    current = apply_changes(filtered, pending) if not filtered.empty else filtered
    selected = current[current["보고서출력체크"].astype(bool)] if not current.empty else current
    dashboard.render_dashboard(current, api_client)
