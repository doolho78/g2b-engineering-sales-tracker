"""수집 → DB 반영 → 주간 보고서 생성 공통 절차.

웹앱(app.py)의 [최신화] 버튼, 사이드바 [주간 정기 보고서 즉시 생성 테스트] 버튼,
작업 스케줄러가 매주 수요일 09:00에 실행하는 weekly_auto_report.py 가 모두 이 모듈을 사용.

  run_collection()          최근 7일 공고·사전규격·낙찰 수집 + 병합 + 일정 경과 단계 갱신 + 종결 처리
                            (+ 같은 기간 개찰결과·복수예가 누적)
  collect_bid_results()     지정 기간 개찰결과·복수예가 누적 (과거 데이터 일괄 수집에도 사용)
  generate_weekly_report()  진행 중 전체 사업 → 직전 주간 스냅샷과 비교 → 변동 셀 붉은색 Excel·PDF 저장
                            → 이번 보고서를 새 스냅샷으로 저장
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import database as db
import exporter
from api_client import INQRY_DIV, NaraApiClient, NaraApiError, notice_meta_rows, query_window

log = logging.getLogger(__name__)

DEFAULT_REPORT_DIR = db.BASE_DIR / "output" / "weekly_reports"
META_REPORT_DIR = "weekly_report_dir"
# 공고번호로 낙찰하한율을 보충 조회하는 최대 건수. 입찰공고 서비스의 일일 호출 한도(개발계정 약 1,000회)를
# 정기 수집과 함께 쓰므로 작게 유지. 하한율은 대부분 정기 수집 때 쌓이는 notice_meta로 채워짐
FLOOR_LOOKUP_LIMIT = 40
FLOOR_LOOKUP_LIMIT_BULK = 150
PARALLEL_LOOKUPS = 3          # 요청 간격은 api_client가 조절 (초당 제한 23 방지)
QUOTA_CODES = {"22"}          # 일일 서비스 요청제한 초과


def report_root() -> Path:
    """주간 보고서 저장 루트 폴더 (사이드바에서 변경 가능, meta에 저장)."""
    v = db.get_meta(META_REPORT_DIR)
    return Path(v) if v else DEFAULT_REPORT_DIR


def collect_bid_results(client: NaraApiClient, start: datetime, end: datetime, progress=None,
                        floor_limit: int = FLOOR_LOOKUP_LIMIT) -> dict:
    """개찰결과·예비가격(사정률) 누적 + 비어 있는 낙찰하한율 보충 (floor_limit=0 이면 보충 안 함)."""
    rows = client.fetch_bid_results(start, end, progress)
    stats = db.upsert_bid_results(rows)
    stats["fetched"] = len(rows)
    stats["with_rate"] = sum(1 for r in rows if r.get("사정률"))
    if floor_limit:
        stats["floor_filled"] = fill_floor_rates(client, progress, floor_limit)
    return stats


def fill_floor_rates(client: NaraApiClient, progress=None, limit: int = FLOOR_LOOKUP_LIMIT) -> int:
    """낙찰하한율이 빈 개찰결과의 원 공고를 공고번호로 조회해 notice_meta에 채움."""
    nos = db.missing_floor_notice_nos(limit)
    stop = threading.Event()        # 일일 호출 한도 초과(22) 시 남은 조회 중단 → 공고 수집용 한도 보호

    def lookup(no: str) -> list[dict] | None:
        if stop.is_set():
            return None
        try:
            items = client._fetch_all("bid", None, None, INQRY_DIV["bid"]["by_no"], {"bidNtceNo": no})
        except NaraApiError as e:
            if e.code in QUOTA_CODES and not stop.is_set():
                stop.set()
                log.warning("낙찰하한율 보충 조회 중단: %s", e)
            elif not stop.is_set():
                log.warning("공고번호 %s 조회 실패: %s", no, e)
            return None
        # 조회되지 않은 공고(또는 하한율 없는 협상계약 등)도 메타로 남겨 다음에 다시 조회하지 않음
        return notice_meta_rows(items) or [{"공고번호": no}]

    metas = []
    with ThreadPoolExecutor(max_workers=PARALLEL_LOOKUPS) as ex:      # 1건당 약 3초 → 동시 조회
        for i, found in enumerate(ex.map(lookup, nos), 1):
            if found:
                metas += found
            if progress and (i == 1 or i % 10 == 0 or i == len(nos)):
                progress(i, len(nos), f"낙찰하한율 보충 조회 {i}/{len(nos)}")
    db.upsert_notice_meta(metas)
    return sum(1 for m in metas if m.get("낙찰하한율") is not None)


def run_collection(client: NaraApiClient | None = None, now: datetime | None = None,
                   with_results: bool = True, progress=None) -> dict:
    """최근 7일 수집·병합. 진행 중 누적 사업은 그대로 유지하고 일정 경과분 단계 갱신."""
    client = client or NaraApiClient()
    now = now or datetime.now()
    start, end = query_window(now)
    if progress:
        progress(0, 1, "입찰공고·사전규격·낙찰 수집")
    records = client.collect(now)
    stats = db.upsert_records(records)
    stats["fetched"] = len(records)
    stats["merged"] = db.consolidate_duplicates()     # 연결 후보가 겹쳐 따로 생긴 같은 사업 행 정리
    db.upsert_notice_meta(notice_meta_rows(getattr(client, "last_bid_items", [])))
    stats["time_advanced"] = db.refresh_time_stages(now)
    stats["closed"] = db.close_finished()
    if with_results:
        try:
            stats["results"] = collect_bid_results(client, start, end, progress)
        except NaraApiError as e:      # 개찰결과 누적 실패가 공고 수집 결과를 막지 않도록
            log.warning("개찰결과 수집 실패: %s", e)
            stats["results_error"] = str(e)
    db.set_meta("last_collected", now.strftime("%Y-%m-%d %H:%M"))
    db.set_meta("last_window", f"{start:%Y-%m-%d %H:%M} ~ {end:%Y-%m-%d %H:%M}")
    return stats


def summary_text(stats: dict) -> str:
    s = (f"수집 {stats.get('fetched', 0)}건 → 신규 {stats['inserted']} · 갱신 {stats['updated']} · "
         f"단계변경 {stats['stage_changed']} · 사전규격→본공고 {stats['transitioned']} · "
         f"공고취소 {stats['canceled']} · 재공고 연결 {stats['reannounced'] + stats.get('merged', 0)} · "
         f"일정 경과 갱신 {stats.get('time_advanced', 0)} · 종결 {stats.get('closed', 0)}")
    if r := stats.get("results"):
        s += f" | 개찰결과 {r['fetched']}건 누적(사정률 {r['with_rate']}건)"
    if stats.get("results_error"):
        s += f" | 개찰결과 수집 실패: {stats['results_error']}"
    return s


def generate_weekly_report(out_root: Path | str | None = None, now: datetime | None = None,
                           collect: bool = True, client: NaraApiClient | None = None,
                           paper: str = "A3", amount_unit: str = "백만원", progress=None,
                           save_snapshot: bool = True) -> dict:
    """주간 정기 보고서 생성. 반환: {'folder', 'excel', 'pdf', 'rows', 'changed_rows', 'new_rows', ...}"""
    now = now or datetime.now()
    result: dict = {}
    if collect:
        result["collect"] = run_collection(client, now, progress=progress)

    df = db.load_projects()                       # 진행 중 전체 누적 사업 (종결 제외)
    info, prev = db.latest_snapshot("주간")
    changes = db.diff_against_snapshot(df, prev, info is not None)
    base = f"직전 주간 보고서({info['생성일시'][:16]})" if info else ""
    legend = (f"붉은색 굵은 글씨 = {base} 이후 신규 등록되었거나 발주단계·금액·발주시기·진행상황 등이 변경된 항목"
              if info else "첫 주간 보고서입니다. 다음 보고서부터 이번 주 대비 변동 항목이 붉은색으로 표시됩니다.")

    folder = Path(out_root or report_root()) / f"{now:%Y-%m-%d}"
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"주간_수주영업현황_{datetime.now():%Y%m%d_%H%M%S}"
    query_info = f"진행 중 전체 {len(df)}건 · 수집 구간 {db.get_meta('last_window')}"
    kw = dict(title="도로설계 용역 수주영업 주간 현황", query_info=query_info, amount_unit=amount_unit,
              paper=paper, changes=changes, legend=legend)
    xlsx, pdf = folder / f"{stem}.xlsx", folder / f"{stem}.pdf"
    xlsx.write_bytes(exporter.to_excel(df, **kw))
    pdf.write_bytes(exporter.to_pdf(df, **kw))

    if save_snapshot:
        db.save_snapshot(df, "주간", str(folder))
    db.set_meta("last_weekly_report", f"{now:%Y-%m-%d %H:%M}|{folder}")
    new_rows = sum(1 for c in changes.values() if len(c) == len(db.REPORT_COLUMNS))
    result.update(folder=str(folder), excel=str(xlsx), pdf=str(pdf), rows=len(df),
                  changed_rows=len(changes) - new_rows, new_rows=new_rows, first=info is None)
    return result


def default_bulk_range(months: int, now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or datetime.now()
    end = datetime.combine(now.date() - timedelta(days=1), datetime.max.time()).replace(second=0, microsecond=0)
    start = datetime.combine(now.date() - timedelta(days=30 * months), datetime.min.time())
    return start, end
