"""주간 정기 보고서 자동 생성 (Windows 작업 스케줄러: 매주 수요일 09:00).

실행 순서
  1) 조달청 API로 전일 기준 최근 7일 입찰공고·사전규격·낙찰·개찰결과 수집
  2) DB 병합 (사전규격↔본공고 연결, 공고취소·재공고 연결, 일정 경과 단계 갱신, 종결 처리)
  3) 진행 중 전체 사업을 직전 주간 보고서 스냅샷과 비교해
     신규·변경 셀은 붉은색(#DC2626) 굵은 글씨로 Excel·PDF 저장
       → output/weekly_reports/YYYY-MM-DD/ (웹앱 사이드바에서 루트 폴더 변경 가능)
  4) 이번 보고서를 새 스냅샷으로 저장 (다음 주 비교 기준)

사용법
  .venv\\Scripts\\python.exe weekly_auto_report.py            # 수집 + 보고서
  .venv\\Scripts\\python.exe weekly_auto_report.py --no-collect   # 수집 없이 보고서만
  .venv\\Scripts\\python.exe weekly_auto_report.py --out D:\\보고서   # 저장 루트 폴더 지정

로그: logs/weekly_auto_report.log  (인증키는 기록하지 않음)
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)                      # 작업 스케줄러는 시작 폴더가 다를 수 있음 → .env·DB 상대경로 기준 고정
sys.path.insert(0, str(BASE_DIR))

import database as db                   # noqa: E402
import pipeline                         # noqa: E402
from api_client import NaraApiClient, NaraApiError   # noqa: E402


def _setup_logging() -> Path:
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    path = log_dir / "weekly_auto_report.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
    )
    return path


def _f(v) -> str:
    return "-" if v is None or v != v else f"{v:.3f}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="주간 정기 보고서 자동 생성")
    ap.add_argument("--no-collect", action="store_true", help="API 수집 없이 DB 현재 상태로 보고서만 생성")
    ap.add_argument("--out", default="", help="보고서 저장 루트 폴더 (기본: 웹앱에서 설정한 폴더)")
    ap.add_argument("--paper", default="A3", choices=["A3", "A4"])
    args = ap.parse_args(argv)

    log_path = _setup_logging()
    log = logging.getLogger("weekly")
    for h in logging.getLogger().handlers:   # 콘솔이 cp949여도 한글 로그가 깨져 중단되지 않도록
        if isinstance(h, logging.StreamHandler) and hasattr(h.stream, "reconfigure"):
            h.stream.reconfigure(errors="replace")

    db.init_db()
    client = NaraApiClient()
    collect = not args.no_collect
    if collect and not client.is_configured():
        log.error("인증키(.env의 DATA_GO_KR_SERVICE_KEY)가 설정되지 않아 수집할 수 없습니다. --no-collect로 보고서만 만들 수 있습니다.")
        return 2
    try:
        res = pipeline.generate_weekly_report(
            out_root=args.out or None, collect=collect, client=client, paper=args.paper,
            progress=lambda i, n, msg: log.info("  %s", msg),
        )
    except NaraApiError as e:
        log.error("수집 실패 → 보고서를 만들지 않았습니다: %s", e)   # NaraApiError 메시지는 인증키를 가림
        return 1
    except Exception:
        log.exception("보고서 생성 중 오류")
        return 1

    if "collect" in res:
        log.info(pipeline.summary_text(res["collect"]))
    log.info("보고서 저장: %s", res["folder"])
    log.info("  Excel: %s", Path(res["excel"]).name)
    log.info("  PDF  : %s", Path(res["pdf"]).name)
    log.info("  진행 중 %d건 (이번 주 신규 %d건, 변경 %d건)%s", res["rows"], res["new_rows"], res["changed_rows"],
             " — 첫 보고서라 강조 없음" if res["first"] else "")
    for r in res["rate_summary"].itertuples(index=False):      # 복수예가 사정률 요약 (기술용역)
        log.info("  사정률 %-12s n=%-4d μ=%s σ=%s | PQ대상 n=%d μ=%s | PQ비대상 n=%d μ=%s", r[0], r[1],
                 _f(r[2]), _f(r[3]), r[4], _f(r[5]), r[6], _f(r[7]))
    log.info("로그 파일: %s", log_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
