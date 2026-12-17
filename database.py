"""SQLite DB 관리 모듈 (g2b_tracker.db).

테이블
  - projects : 용역 1건 = 1행. 시스템 관리 열 + 보고서 표출 15개 열
  - history  : 발주단계 변경 이력 (변경일시, 이전단계 → 신규단계)

업데이트 규칙 (upsert_records)
  - 공고번호가 이미 있거나, 사전규격 행이 본공고로 전환된 경우
    → '발주단계', '부가세포함금액', '발주시기'(+ 시스템 열)만 최신화
  - 사용자 입력 열(해당부서~비고, 보고서출력체크)은 절대 덮어쓰지 않음
    (해당부서는 비어 있을 때만, 발주청담당은 빈 기본 3줄일 때만 API 실제 값으로 채움)
  - 단계가 바뀌면 history에 기록하고, '진행상황' 첫 줄의 단계 타임라인을 다시 만듦
    (예: [12/05 사전규격공개] → [12/08 입찰공고] → [12/10 PQ제출]). 그 아래 사용자 메모는 보존
  - 단계는 뒤로 되돌리지 않음 (예: 입찰 → 사전규격공개 무시). 단, 공고취소는 반영

장기 추적 (v4)
  - 수집은 최근 7일분만 하지만 DB의 진행 중 사업(종결 전)은 계속 유지·표시
    종결 = 수주여부 '미참여'/'종결' (낙찰자결정 후 close_finished()로 '종결' 처리)
  - 사전규격 ↔ 입찰공고 연결: 사전규격등록번호(bfSpecRgstNo) 일치, 또는
    같은 발주처 + 핵심 사업명 유사도 85% 이상 (안내문구·'기본 및 실시설계 용역' 등 접미사 제거 후)
  - 공고취소 → 발주단계 '공고취소' + 이력 기록. 이후 같은 사업의 재공고(새 공고번호)는
    취소된 행에 연결해 공고번호·차수·단계만 갱신 (발주청담당·전차사·공동도급 등 수기 입력 보존)
  - 저장된 공고 일정(PQ마감·입찰마감·개찰)이 지나면 재수집 없이도 단계 갱신 (refresh_time_stages)
"""
from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

from api_client import (
    DEFAULT_CONTACT, PQ_PRESUMED_PRICE_MIN, STAGE_AWARD, STAGE_BID, STAGE_CANCEL, STAGE_NOTICE, STAGE_OPENED, STAGE_ORDER, STAGE_PQ,
    STAGE_PRESPEC, ProjectRecord, _fmt_dt, core_title, get_setting, is_mock_notice, stage_from_schedule, title_similarity,
)

load_dotenv()
log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "g2b_tracker.db"          # OS와 무관한 절대 경로 (Windows·Linux 공통)
# 기본 경로에 쓸 수 없을 때(예: Cloud의 읽기 전용 폴더) 쓰는 임시 경로. Linux에서는 /tmp/g2b_tracker.db
FALLBACK_DB_PATH = Path(tempfile.gettempdir()) / "g2b_tracker.db"


def _configured_db_path() -> Path:
    """DB 경로: st.secrets → .env의 DB_PATH, 없으면 기본 경로. 상대경로는 이 파일 폴더 기준.
    Windows 경로(C:\\..., 역슬래시)를 Linux에서 받으면 쓸 수 없으므로 기본 경로를 사용."""
    raw = get_setting("DB_PATH", "").strip().strip("'\"")
    if not raw:
        return DEFAULT_DB_PATH
    if os.name != "nt" and (re.match(r"^[A-Za-z]:[\\/]", raw) or "\\" in raw):
        log.warning("DB_PATH가 Windows 경로라 이 OS에서는 기본 경로를 사용합니다: %s", DEFAULT_DB_PATH)
        return DEFAULT_DB_PATH
    path = Path(raw)
    return path if path.is_absolute() else BASE_DIR / path


DB_PATH = _configured_db_path()
DB_FALLBACK_REASON = ""          # 임시 경로로 바꿨을 때 그 이유 (화면 안내용)
_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()   # 이 프로세스에서 이미 초기화한 DB (Streamlit 재실행마다 반복하지 않음)

# 스키마 버전 (SQLite PRAGMA user_version).
#   2: 발주청담당 단일 3줄 열 + 임의 담당자 정보 미기입 + 공고원문 링크 정비
#   3: history.기준일 추가, 진행상황 첫 줄에 단계 이력 타임라인 통합 (v2에서 자동 이전, 사용자 입력 보존)
#   4: 장기 추적(일정 열·이전공고번호), 개찰결과 누적(bid_results), 공고 메타(notice_meta),
#      주간 보고서 스냅샷(report_snapshots·snapshot_rows) — v2·v3에서 자동 이전, 사용자 입력 보존
SCHEMA_VERSION = 4
MIN_COMPATIBLE_VERSION = 2   # 이보다 낮은 DB만 백업 후 새로 생성

ORDER_STATUS_OPTIONS = ["검토중", "참여", "낙찰", "미참여", "종결"]
# 수주여부가 이 값이면 '종결' 사업 → 화면·보고서 기본 목록(진행 중)에서 빠짐
CLOSED_STATUSES = ["미참여", "종결"]
# 사전규격·재공고 연결 기준: 같은 발주처 + 핵심 사업명 유사도
TITLE_MATCH_THRESHOLD = 0.85
# projects에 v4에서 추가된 열 (이전 DB는 ALTER TABLE로 추가)
V4_PROJECT_COLUMNS = {
    "PQ마감일시": "TEXT DEFAULT ''", "입찰개시일시": "TEXT DEFAULT ''", "입찰마감일시": "TEXT DEFAULT ''",
    "개찰일시": "TEXT DEFAULT ''", "공고차수": "TEXT DEFAULT ''", "이전공고번호": "TEXT DEFAULT ''",
}

# 보고서 표출 15개 열 (순서 = 보고서 열 순서)
REPORT_COLUMNS = [
    "발주단계", "발주처", "사업명", "부가세포함금액", "발주시기",
    "해당부서", "발주청담당", "본부", "책임자", "보조자",
    "전차사", "공동도급", "수주여부", "진행상황", "비고",
]
# 수집 시 갱신되는 보고서 열
API_UPDATED_COLUMNS = ["발주단계", "부가세포함금액", "발주시기"]
# 사용자가 편집하며, 수집 시 절대 덮어쓰지 않는 열
USER_COLUMNS = [
    "해당부서", "발주청담당", "본부", "책임자", "보조자",
    "전차사", "공동도급", "수주여부", "진행상황", "비고", "보고서출력체크",
]
SYSTEM_COLUMNS = ["id", "공고번호", "사전규격번호", "추정가격_부가세제외", "공고일시", "보고서출력체크", "상세링크"]

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS projects (
    -- 시스템 관리
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    공고번호            TEXT    NOT NULL UNIQUE,   -- 입찰공고번호(차수 제외) 또는 사전규격등록번호
    사전규격번호        TEXT,                      -- 사전규격→본공고 전환 추적용
    추정가격_부가세제외 INTEGER,
    공고일시            TEXT,                      -- 정렬용 YYYY-MM-DD HH:MM
    보고서출력체크      INTEGER NOT NULL DEFAULT 1 CHECK (보고서출력체크 IN (0, 1)),
    상세링크            TEXT    DEFAULT '',
    -- 보고서 15개 열
    발주처              TEXT    DEFAULT '',
    사업명              TEXT    NOT NULL,
    부가세포함금액      INTEGER,                   -- 원 단위 저장
    발주단계            TEXT    DEFAULT '',
    발주시기            TEXT    DEFAULT '',
    해당부서            TEXT    DEFAULT '',
    발주청담당          TEXT    NOT NULL DEFAULT '{DEFAULT_CONTACT}',
    본부                TEXT    DEFAULT '',
    책임자              TEXT    DEFAULT '',
    보조자              TEXT    DEFAULT '',
    전차사              TEXT    DEFAULT '',
    공동도급            TEXT    DEFAULT '',
    수주여부            TEXT    DEFAULT '검토중',
    진행상황            TEXT    DEFAULT '',
    비고                TEXT    DEFAULT '',
    -- 장기 추적 (공고 일정: 다시 수집되지 않아도 날짜 경과로 단계 갱신)
    PQ마감일시          TEXT    DEFAULT '',
    입찰개시일시        TEXT    DEFAULT '',
    입찰마감일시        TEXT    DEFAULT '',
    개찰일시            TEXT    DEFAULT '',
    공고차수            TEXT    DEFAULT '',
    이전공고번호        TEXT    DEFAULT '',        -- 취소 후 재공고로 연결된 옛 공고번호 (쉼표 구분)
    -- 관리용 타임스탬프
    등록일시            TEXT    DEFAULT (datetime('now', 'localtime')),
    수정일시            TEXT    DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_projects_prespec ON projects(사전규격번호);
CREATE INDEX IF NOT EXISTS idx_projects_date ON projects(공고일시);

CREATE TABLE IF NOT EXISTS history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    공고번호    TEXT,
    변경일시    TEXT    DEFAULT (datetime('now', 'localtime')),
    기준일      TEXT,                      -- 단계가 실제로 바뀐 날 (공고일·개찰일, 없으면 수집일)
    이전단계    TEXT,
    신규단계    TEXT,
    내용        TEXT    DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_history_project ON history(project_id);

CREATE TABLE IF NOT EXISTS meta (          -- 마지막 수집 일시 등 앱 상태
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- 개찰결과 누적 (대상 권역 수요기관, 복수예가 사정률 분석용)
CREATE TABLE IF NOT EXISTS bid_results (
    공고번호      TEXT NOT NULL,
    공고차수      TEXT NOT NULL DEFAULT '',
    분류번호      TEXT NOT NULL DEFAULT '',
    재입찰번호    TEXT NOT NULL DEFAULT '',
    사업명        TEXT,
    발주처        TEXT,
    권역          TEXT,
    세부기관      TEXT,
    개찰일시      TEXT,
    참가업체수    INTEGER,
    기초금액      INTEGER,
    예정가격      INTEGER,
    예가개수      INTEGER,
    사정률        REAL,                      -- 예정가격 / 기초금액 × 100
    낙찰하한율    REAL,                      -- 입찰공고의 낙찰하한율 (notice_meta에서 채움)
    업무구분      TEXT,
    "1순위업체"     TEXT,
    "1순위투찰금액" INTEGER,
    "1순위투찰률"   REAL,                    -- 1순위 투찰금액 / 예정가격 × 100 (나라장터 표기)
    수집일시      TEXT DEFAULT (datetime('now', 'localtime')),
    PRIMARY KEY (공고번호, 공고차수, 분류번호, 재입찰번호)
);
CREATE INDEX IF NOT EXISTS idx_bid_results_agency ON bid_results(발주처);

-- 입찰공고 메타 (낙찰하한율·업무구분): 공고 수집 때 쌓아 두었다가 나중 개찰결과에 붙임
CREATE TABLE IF NOT EXISTS notice_meta (
    공고번호    TEXT PRIMARY KEY,
    업무구분    TEXT,
    낙찰하한율  REAL,
    추정가격    INTEGER,
    배정예산    INTEGER,
    발주처      TEXT,
    공고일      TEXT
);

-- 주간 보고서 스냅샷 (다음 보고서에서 바뀐 셀을 붉게 표시하는 기준)
CREATE TABLE IF NOT EXISTS report_snapshots (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    생성일시  TEXT DEFAULT (datetime('now', 'localtime')),
    구분      TEXT DEFAULT '주간',
    파일경로  TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS snapshot_rows (
    snapshot_id INTEGER NOT NULL REFERENCES report_snapshots(id) ON DELETE CASCADE,
    project_id  INTEGER NOT NULL,
    공고번호    TEXT,
    "values"    TEXT,                      -- 보고서 15개 열 값 (JSON)
    PRIMARY KEY (snapshot_id, project_id)
);
"""


# ──────────────────────────────────────────────────────────────
# 연결
# ──────────────────────────────────────────────────────────────
def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)          # data 폴더가 없으면 자동 생성
    # timeout: Streamlit은 여러 세션이 스레드로 동시에 접근하므로 잠금 대기 시간을 넉넉히
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _check_writable(path: Path) -> None:
    """실제로 쓰기가 되는지 확인. SQLite는 connect 때가 아니라 첫 쓰기 때 파일을 만들므로
    (그래서 오류가 executescript 줄에서 났음) 쓰기 트랜잭션을 직접 시작해 확인 → 실패 시 OSError·OperationalError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")      # 쓰기 잠금 획득 = 파일·저널 생성 권한 확인
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.commit()
    finally:
        conn.close()


def _usable_db_path() -> Path:
    """기본 DB 경로를 쓸 수 없으면 임시 경로(/tmp/g2b_tracker.db)로 바꿈."""
    global DB_PATH, DB_FALLBACK_REASON
    try:
        _check_writable(DB_PATH)
        return DB_PATH
    except (OSError, sqlite3.OperationalError, sqlite3.DatabaseError) as e:
        if DB_PATH == FALLBACK_DB_PATH:
            raise
        reason = f"{DB_PATH} 에 쓸 수 없음 ({type(e).__name__}: {e})"
        log.warning("DB 경로 전환: %s → %s", reason, FALLBACK_DB_PATH)
        _check_writable(FALLBACK_DB_PATH)   # 임시 경로마저 안 되면 원래 오류 대신 이 오류를 그대로 알림
        DB_PATH, DB_FALLBACK_REASON = FALLBACK_DB_PATH, reason
        return DB_PATH


def init_db(db_path: Path | str | None = None) -> Path | None:
    """테이블 생성. 이전 스키마 버전의 DB 파일은 data/backup/으로 옮기고 새로 만듦.
    db_path를 주지 않으면 기본 경로 → (쓸 수 없으면) 임시 경로 순으로 사용. 프로세스당 경로별 1회만 실행.

    반환: 백업한 파일 경로 (초기화하지 않았으면 None)
    """
    with _INIT_LOCK:
        path = Path(db_path) if db_path else _usable_db_path()
        key = str(path.resolve())
        if key in _INITIALIZED and path.exists():
            return None
        backup = _init_db(path)
        _INITIALIZED.add(key)
        return backup


def _init_db(path: Path) -> Path | None:
    backup = None
    version = SCHEMA_VERSION
    if path.exists():
        with closing(sqlite3.connect(path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < MIN_COMPATIBLE_VERSION:
            backup = path.parent / "backup" / f"{path.stem}_v{version}_{datetime.now():%Y%m%d_%H%M%S}{path.suffix}"
            backup.parent.mkdir(parents=True, exist_ok=True)
            path.replace(backup)
            version = SCHEMA_VERSION
    with closing(get_connection(path)) as conn, conn:
        if version < 3 and _has_table(conn, "history"):
            _migrate_v2_to_v3(conn)
        if _has_table(conn, "projects"):     # v4 열 추가 (이미 있으면 건너뜀, 사용자 입력 보존)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
            for col, decl in V4_PROJECT_COLUMNS.items():
                if col not in cols:
                    conn.execute(f"ALTER TABLE projects ADD COLUMN {col} {decl}")
        conn.executescript(SCHEMA)
        if version < 4:   # v3 이전에 따로 생긴 같은 사업 행(취소↔재공고, 사전규격↔본공고) 병합 + 타임라인 재작성
            consolidate_duplicates(conn=conn)
            for (pid,) in conn.execute("SELECT id FROM projects").fetchall():
                _refresh_progress(conn, pid)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        # 과거 예시(Mock) 데이터는 실행할 때마다 영구 삭제 (단계 이력은 FK CASCADE로 함께 삭제)
        purged = conn.execute(f"DELETE FROM projects WHERE {_MOCK_WHERE}").rowcount
        conn.execute("DELETE FROM history WHERE 공고번호 LIKE 'MOCK%'")
        if purged:   # 예시 데이터로 최신화했던 기록도 함께 정리
            conn.execute("DELETE FROM meta WHERE key IN ('last_collected', 'last_window')")
            log.info("예시(MOCK) 데이터 %d건 영구 삭제", purged)
    return backup


# 과거 예시 데이터 판별 조건 (공고번호·사전규격번호가 'MOCK'으로 시작)
_MOCK_WHERE = "공고번호 LIKE 'MOCK%' OR IFNULL(사전규격번호, '') LIKE 'MOCK%'"


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """v2 → v3: history.기준일 추가 후, 진행상황의 옛 자동 기록 줄을 단계 타임라인 1줄로 교체.
    사용자가 직접 쓴 메모 줄은 그대로 둠."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(history)")}
    if "기준일" not in cols:
        conn.execute("ALTER TABLE history ADD COLUMN 기준일 TEXT")
    # 신규 등록은 공고일(발주시기), 그 밖의 변경은 기록된 날짜를 기준일로
    conn.execute("""
        UPDATE history SET 기준일 = COALESCE(
            CASE WHEN 내용 = '신규 등록' THEN
                (SELECT NULLIF(substr(p.공고일시, 1, 10), '') FROM projects p WHERE p.id = history.project_id)
            END, substr(변경일시, 1, 10))
        WHERE 기준일 IS NULL
    """)
    for (pid,) in conn.execute("SELECT id FROM projects").fetchall():
        _refresh_progress(conn, pid)
    log.info("DB를 v3(진행상황 단계 타임라인)으로 이전했습니다.")


# ──────────────────────────────────────────────────────────────
# 진행상황 = [단계 타임라인 1줄] + 사용자 메모
#   예) [12/05 사전규격공개] → [12/08 입찰공고] → [12/10 PQ제출]
# ──────────────────────────────────────────────────────────────
_TOKEN = r"\[\d{2}/\d{2} [^\[\]]+\]"
TIMELINE_RE = re.compile(rf"^\s*{_TOKEN}(\s*→\s*{_TOKEN})*\s*$")
# v2까지 자동으로 덧붙이던 줄 ('[2026-12-10] 신규 등록: …', '[…] 단계변경: …', '[…] 사전규격(…) → 본공고(…) 전환')
_OLD_AUTO_RE = re.compile(r"^\s*\[\d{4}-\d{2}-\d{2}\] (신규 등록:|단계변경:|사전규격\()")


def stage_timeline(conn: sqlite3.Connection, project_id: int) -> str:
    """history → '[12/05 사전규격공개] → [12/08 입찰공고]' (같은 단계 연속은 한 번만)."""
    tokens, last = [], None
    for day, stage in conn.execute(
        "SELECT COALESCE(기준일, substr(변경일시, 1, 10)), 신규단계 FROM history "
        "WHERE project_id = ? ORDER BY COALESCE(기준일, substr(변경일시, 1, 10)), id", (project_id,)
    ):
        if not stage or stage == last:
            continue
        tokens.append(f"[{day[5:7]}/{day[8:10]} {stage}]" if day and len(day) >= 10 else f"[--/-- {stage}]")
        last = stage
    return " → ".join(tokens)


def stage_timeline_text(progress: str | None) -> str:
    """진행상황에서 단계 타임라인 줄만 꺼냄 (없으면 빈 문자열)."""
    return next((ln.strip() for ln in (progress or "").splitlines() if TIMELINE_RE.match(ln)), "")


def strip_timeline(progress: str | None) -> str:
    """진행상황에서 자동 타임라인·옛 자동 기록 줄을 뺀 사용자 메모만."""
    lines = [ln for ln in (progress or "").splitlines()
             if not TIMELINE_RE.match(ln) and not _OLD_AUTO_RE.match(ln)]
    return "\n".join(lines).strip("\n")


def merge_progress(timeline: str, progress: str | None) -> str:
    memo = strip_timeline(progress)
    return "\n".join(x for x in (timeline, memo) if x)


def _refresh_progress(conn: sqlite3.Connection, project_id: int) -> None:
    row = conn.execute("SELECT 진행상황 FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        return
    new = merge_progress(stage_timeline(conn, project_id), row[0])
    if new != (row[0] or ""):
        conn.execute("UPDATE projects SET 진행상황 = ? WHERE id = ?", (new, project_id))


# ──────────────────────────────────────────────────────────────
# 포맷 도우미
# ──────────────────────────────────────────────────────────────
def format_amount(won: int | float | None, unit: str = "백만원") -> str:
    """금액 표시: unit='원' → '935,000,000', unit='백만원' → '935' (소수 첫째 자리까지)."""
    if won is None or (isinstance(won, float) and pd.isna(won)):
        return ""
    if unit == "원":
        return f"{int(won):,}"
    mil = won / 1_000_000
    return f"{mil:,.0f}" if mil == int(mil) else f"{mil:,.1f}"


CONTACT_ROLES = ["과장", "팀장", "담당"]


def split_contact(text: str | None) -> dict[str, str]:
    """'과장: A\\n팀장: B\\n담당: C' → {'과장': 'A', '팀장': 'B', '담당': 'C'}.
    형식에 맞지 않는 줄은 '담당' 뒤에 덧붙여 내용이 사라지지 않게 함."""
    parts = dict.fromkeys(CONTACT_ROLES, "")
    extra = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*(과장|팀장|담당)\s*:?\s*(.*)$", line)
        if m:
            parts[m.group(1)] = m.group(2).strip()
        elif line.strip():
            extra.append(line.strip())
    if extra:
        parts["담당"] = " / ".join(x for x in [parts["담당"], *extra] if x)
    return parts


def join_contact(parts: dict[str, str]) -> str:
    """{'과장': 'A', ...} → '과장: A\\n팀장:\\n담당: C' (항상 3줄, 빈 값이면 '과장:'만)."""
    return "\n".join(f"{r}: {v}" if (v := (parts.get(r) or "").strip()) else f"{r}:" for r in CONTACT_ROLES)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _stage_rank(stage: str) -> int:
    return STAGE_ORDER.index(stage) if stage in STAGE_ORDER else -1


def _resolve_stage(old: str, new: str) -> str:
    """단계 역행 방지. 공고취소는 항상 반영."""
    if not old or new == STAGE_CANCEL:
        return new or old
    if old == STAGE_CANCEL:          # 취소 후 재공고 등은 새 단계로
        return new or old
    return new if _stage_rank(new) >= _stage_rank(old) else old


def _record_values(r: ProjectRecord) -> dict:
    """ProjectRecord → DB 열 값."""
    is_bid = bool(r.notice_no)
    key = r.record_key if is_bid else r.pre_spec_no
    posted = _fmt_dt(r.raw.get("bidNtceDt") or r.raw.get("rcptDt") or r.raw.get("rgstDt")) or r.order_date
    return {
        "공고번호": key,
        "사전규격번호": r.pre_spec_no or None,
        "추정가격_부가세제외": r.presumed_price,
        "공고일시": posted,
        "상세링크": r.detail_url or "",
        "발주처": r.demand_agency,
        "사업명": r.title,
        "부가세포함금액": r.amount_vat_incl,
        "발주단계": r.stage,
        "발주시기": r.order_date or (r.opening_dt[:10] if r.opening_dt else ""),
        "해당부서": r.department or "",
        # 기본 3줄. API 응답에 실제 담당자(공고기관=수요기관)가 있을 때만 '담당:' 줄이 채워져 옴 (임의 이름 금지)
        "발주청담당": r.agency_contact or DEFAULT_CONTACT,
        "PQ마감일시": r.pq_deadline or "",
        "입찰개시일시": r.bid_begin or "",
        "입찰마감일시": r.bid_close or "",
        "개찰일시": r.opening_dt or "",
        "공고차수": r.bid_ord or "",
        "_is_bid": is_bid,
        "_kind": r.notice_kind or "",
    }


# ──────────────────────────────────────────────────────────────
# 수집 결과 반영 (사전규격 ↔ 입찰공고 ↔ 재공고 연결)
# ──────────────────────────────────────────────────────────────
LINK_NONE, LINK_SAME, LINK_TRANSITION, LINK_REANNOUNCE, LINK_OLD_NOTICE = "", "same", "transition", "reannounce", "old"


def _digits(text: str) -> list[str]:
    return re.findall(r"\d+", text or "")


def same_project_title(a: str, b: str) -> float:
    """핵심 사업명 유사도. 숫자(권역·지구 번호·연도 등)가 다르면 다른 사업으로 보고 0 반환."""
    if _digits(core_title(a)) != _digits(core_title(b)):
        return 0.0
    return title_similarity(a, b)


def _best_title_match(conn: sqlite3.Connection, v: dict, where: str) -> sqlite3.Row | None:
    """같은 발주처의 후보 행 중 핵심 사업명 유사도가 가장 높은 행 (기준 이상, 1위가 유일할 때만).
    입찰공고의 사전규격번호와 후보 행의 사전규격번호가 둘 다 있고 서로 다르면 다른 사업으로 봄."""
    spec = v["사전규격번호"] or ""
    scored = []
    for row in conn.execute(f"SELECT * FROM projects WHERE 발주처 = ? AND ({where})", (v["발주처"],)):
        if spec and row["사전규격번호"] and row["사전규격번호"] != spec:
            continue
        s = same_project_title(v["사업명"], row["사업명"])
        if s >= TITLE_MATCH_THRESHOLD:
            scored.append((s, row))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 1e-9:
        log.info("사업명 연결 후보가 둘 이상이라 연결하지 않음: %s", v["사업명"])
        return None
    return scored[0][1]


def _find_existing(conn: sqlite3.Connection, v: dict) -> tuple[sqlite3.Row | None, str]:
    """기존 행 검색 → (행, 연결 종류).

    1) 같은 공고번호                                   → same
    2) 재공고로 연결된 옛 공고번호(이전공고번호)       → old (옛 공고의 재수집: 갱신하지 않음)
    3) 사전규격번호 일치 (입찰공고 bfSpecRgstNo)       → transition (사전규격 행이면) / same
    4) 같은 발주처 + 핵심 사업명 유사도 85% 이상
       - 본공고가 아직 없는 사전규격 행               → transition
       - 공고취소된 행 (재공고)                        → reannounce
    """
    row = conn.execute("SELECT * FROM projects WHERE 공고번호 = ?", (v["공고번호"],)).fetchone()
    if row:
        return row, LINK_SAME
    row = conn.execute("SELECT * FROM projects WHERE ',' || 이전공고번호 || ',' LIKE ?",
                       (f"%,{v['공고번호']},%",)).fetchone()
    if row:
        return row, LINK_OLD_NOTICE

    spec = v["사전규격번호"]
    if spec:
        row = conn.execute(
            "SELECT * FROM projects WHERE 공고번호 = ? OR 사전규격번호 = ? ORDER BY id LIMIT 1", (spec, spec),
        ).fetchone()
        if row:
            if v["_is_bid"] and row["공고번호"] == row["사전규격번호"]:
                return row, LINK_TRANSITION
            if v["_is_bid"] and row["발주단계"] == STAGE_CANCEL:
                return row, LINK_REANNOUNCE
            return row, LINK_SAME

    if v["_is_bid"]:
        row = _best_title_match(conn, v, "공고번호 = 사전규격번호")
        if row:
            return row, LINK_TRANSITION
        row = _best_title_match(conn, v, f"발주단계 = '{STAGE_CANCEL}' AND 공고번호 <> 사전규격번호")
        if row:
            return row, LINK_REANNOUNCE
    return None, LINK_NONE


def _log_history(conn, project_id: int, notice_no: str, old: str | None, new: str, note: str,
                 event_date: str = "") -> None:
    conn.execute(
        "INSERT INTO history (project_id, 공고번호, 변경일시, 기준일, 이전단계, 신규단계, 내용) VALUES (?,?,?,?,?,?,?)",
        (project_id, notice_no, _now(), (event_date or _now())[:10], old, new, note),
    )


def _event_date(r: ProjectRecord, stage: str, linked: bool) -> str:
    """단계가 실제로 바뀐 날: 본공고 전환·재공고는 공고일, 개찰·낙찰은 개찰일, 그 밖은 수집일."""
    if (linked or stage == STAGE_CANCEL) and r.order_date:
        return r.order_date[:10]
    if stage in (STAGE_OPENED, STAGE_AWARD) and r.opening_dt:
        return r.opening_dt[:10]
    return datetime.now().strftime("%Y-%m-%d")


def _record_order(r: ProjectRecord) -> int:
    """처리 순서: 취소공고 → 사전규격 → 그 밖의 공고. 취소가 먼저 반영돼야 같은 회차의 재공고가 연결됨."""
    if r.stage == STAGE_CANCEL:
        return 0
    return 1 if not r.notice_no else 2


def upsert_records(records: list[ProjectRecord], db_path: Path | str | None = None) -> dict:
    """수집 결과를 DB에 반영. 처리 건수 요약을 반환."""
    stats = {"inserted": 0, "updated": 0, "stage_changed": 0, "transitioned": 0, "reannounced": 0, "canceled": 0}
    today = datetime.now().strftime("%Y-%m-%d")

    with closing(get_connection(db_path)) as conn, conn:
        for r in sorted(records, key=_record_order):
            if is_mock_notice(r.notice_no) or is_mock_notice(r.pre_spec_no):
                log.warning("예시 데이터는 저장하지 않습니다: %s", r.notice_no or r.pre_spec_no)
                continue
            v = _record_values(r)
            row, link = _find_existing(conn, v)

            if row is None:
                cols = [c for c in v if not c.startswith("_")]
                if not v["_is_bid"]:
                    v["사전규격번호"] = v["공고번호"]
                cur = conn.execute(
                    f"INSERT INTO projects ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    [v[c] for c in cols],
                )
                # 신규 등록 기준일 = 공고일(사전규격은 공개일), 없으면 수집일
                _log_history(conn, cur.lastrowid, v["공고번호"], None, v["발주단계"], "신규 등록",
                             (v["발주시기"] or today)[:10])
                _refresh_progress(conn, cur.lastrowid)
                stats["inserted"] += 1
                continue

            if link == LINK_OLD_NOTICE:      # 재공고로 대체된 옛 공고가 다시 수집됨 → 무시
                continue

            transition, reannounce = link == LINK_TRANSITION, link == LINK_REANNOUNCE
            old_stage = row["발주단계"] or ""
            new_stage = v["발주단계"] if reannounce else _resolve_stage(old_stage, v["발주단계"])
            notice_no = v["공고번호"] if (transition or reannounce or v["_is_bid"]) else row["공고번호"]

            # 이미 더 진행된 행에 과거 단계 데이터(예: 본공고 전환 후 재수집된 사전규격)가 들어오면
            # 금액·발주시기·일정 등도 갱신하지 않음 (빈 값은 아래 SQL에서 기존 값 유지)
            is_stale = (new_stage != v["발주단계"]) or (not v["_is_bid"] and row["공고번호"] != row["사전규격번호"])
            if new_stage == STAGE_CANCEL:    # 취소공고는 단계·이력만 반영 (발주시기·금액은 원공고 값 유지)
                v.update({"부가세포함금액": None, "발주시기": "", "추정가격_부가세제외": None})
            if is_stale:
                v.update({"부가세포함금액": None, "발주시기": "", "추정가격_부가세제외": None, "공고일시": "",
                          "상세링크": "", "PQ마감일시": "", "입찰개시일시": "", "입찰마감일시": "", "개찰일시": "",
                          "공고차수": ""})

            notes = []
            if transition:
                notes.append(f"사전규격({row['공고번호']}) → 본공고({v['공고번호']}) 전환")
                stats["transitioned"] += 1
            if reannounce:
                notes.append(f"재공고 연결: {row['공고번호']} → {v['공고번호']}")
                stats["reannounced"] += 1
            if new_stage != old_stage:
                if new_stage == STAGE_CANCEL:
                    notes.append(f"공고취소 ({v['공고번호']}-{v['공고차수'] or '?'}차)")
                    stats["canceled"] += 1
                else:
                    notes.append(f"단계변경: {old_stage or '-'} → {new_stage}")
                stats["stage_changed"] += 1
            if notes:
                _log_history(conn, row["id"], notice_no, old_stage, new_stage, ", ".join(notes),
                             _event_date(r, new_stage, transition or reannounce))

            prev_nos = row["이전공고번호"] or ""
            if reannounce:
                prev_nos = ",".join(x for x in [prev_nos, row["공고번호"]] if x)

            conn.execute(
                """
                UPDATE projects SET
                    공고번호 = ?,
                    사전규격번호 = COALESCE(사전규격번호, ?),
                    추정가격_부가세제외 = COALESCE(?, 추정가격_부가세제외),
                    공고일시 = CASE WHEN ? > IFNULL(공고일시, '') THEN ? ELSE 공고일시 END,
                    상세링크 = CASE WHEN ? <> '' THEN ? ELSE 상세링크 END,
                    발주단계 = ?,
                    부가세포함금액 = COALESCE(?, 부가세포함금액),
                    발주시기 = CASE WHEN ? <> '' THEN ? ELSE 발주시기 END,
                    해당부서 = CASE WHEN IFNULL(해당부서, '') = '' THEN ? ELSE 해당부서 END,
                    발주청담당 = CASE WHEN 발주청담당 = ? THEN ? ELSE 발주청담당 END,
                    PQ마감일시 = CASE WHEN ? <> '' THEN ? ELSE PQ마감일시 END,
                    입찰개시일시 = CASE WHEN ? <> '' THEN ? ELSE 입찰개시일시 END,
                    입찰마감일시 = CASE WHEN ? <> '' THEN ? ELSE 입찰마감일시 END,
                    개찰일시 = CASE WHEN ? <> '' THEN ? ELSE 개찰일시 END,
                    공고차수 = CASE WHEN ? <> '' THEN ? ELSE 공고차수 END,
                    이전공고번호 = ?,
                    수정일시 = ?
                WHERE id = ?
                """,
                (
                    notice_no,
                    v["사전규격번호"],
                    v["추정가격_부가세제외"],
                    v["공고일시"], v["공고일시"],
                    v["상세링크"], v["상세링크"],
                    new_stage,
                    v["부가세포함금액"],
                    v["발주시기"], v["발주시기"],
                    v["해당부서"],
                    DEFAULT_CONTACT, v["발주청담당"],   # 아직 빈 기본 3줄일 때만 API 실제 담당자로 채움
                    v["PQ마감일시"], v["PQ마감일시"],
                    v["입찰개시일시"], v["입찰개시일시"],
                    v["입찰마감일시"], v["입찰마감일시"],
                    v["개찰일시"], v["개찰일시"],
                    v["공고차수"], v["공고차수"],
                    prev_nos,
                    _now(),
                    row["id"],
                ),
            )
            _refresh_progress(conn, row["id"])   # 진행상황 첫 줄 타임라인만 갱신, 사용자 메모 보존
            stats["updated"] += 1
    return stats


def _is_live_bid(row: sqlite3.Row) -> bool:
    return row["공고번호"] != row["사전규격번호"] and row["발주단계"] != STAGE_CANCEL


def _mergeable(a: sqlite3.Row, b: sqlite3.Row) -> bool:
    """같은 사업의 다른 행인지: 같은 발주처 + 핵심 사업명 85% 이상, 사전규격번호 충돌 없음,
    그리고 둘 다 살아 있는 본공고는 아님 (한 사업에 진행 중 공고는 하나)."""
    if a["발주처"] != b["발주처"] or (_is_live_bid(a) and _is_live_bid(b)):
        return False
    if a["사전규격번호"] and b["사전규격번호"] and a["사전규격번호"] != b["사전규격번호"] \
            and a["사전규격번호"] != a["공고번호"] and b["사전규격번호"] != b["공고번호"]:
        return False
    # 사전규격 행끼리는 병합하지 않음 (취소·본공고와 엮일 때만)
    if a["공고번호"] == a["사전규격번호"] and b["공고번호"] == b["사전규격번호"]:
        return False
    if STAGE_CANCEL not in (a["발주단계"], b["발주단계"]) and not (
            (a["공고번호"] == a["사전규격번호"]) ^ (b["공고번호"] == b["사전규격번호"])):
        return False
    return same_project_title(a["사업명"], b["사업명"]) >= TITLE_MATCH_THRESHOLD


def _merge_contact(a, b) -> str:
    """발주청담당 3줄을 역할별로 합침 (한쪽만 있으면 그 값, 둘 다 다르면 'A / B')."""
    pa, pb = split_contact(a or ""), split_contact(b or "")
    return join_contact({r: _merge_text(pa[r], pb[r]) for r in CONTACT_ROLES})


def _merge_text(a, b) -> str:
    a, b = (a or "").strip(), (b or "").strip()
    if not a or a == DEFAULT_CONTACT.strip():
        return b or a
    if not b or b == DEFAULT_CONTACT.strip() or b in a:
        return a
    return f"{a} / {b}"


def consolidate_duplicates(db_path: Path | str | None = None, conn: sqlite3.Connection | None = None) -> int:
    """이전 버전에서 따로 생긴 같은 사업의 행(공고취소 ↔ 재공고, 사전규격 ↔ 본공고)을 한 행으로 합침.
    남는 행: 진행 중 본공고 → 없으면 가장 최근 공고. 수기 영업정보·이력·출력선택은 모두 보존. 합친 행 수 반환."""
    if conn is None:
        with closing(get_connection(db_path)) as c, c:
            return consolidate_duplicates(conn=c)
    rows = conn.execute("SELECT * FROM projects").fetchall()
    parent = {r["id"]: r["id"] for r in rows}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_agency: dict[str, list] = {}
    for r in rows:
        by_agency.setdefault(r["발주처"], []).append(r)
    for group in by_agency.values():
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                if _mergeable(a, b):
                    parent[find(a["id"])] = find(b["id"])
    comps: dict[int, list] = {}
    for r in rows:
        comps.setdefault(find(r["id"]), []).append(r)

    merged = 0
    for members in comps.values():
        if len(members) < 2 or sum(_is_live_bid(m) for m in members) > 1:
            continue
        members.sort(key=lambda m: (_is_live_bid(m), m["공고번호"] != m["사전규격번호"], m["공고일시"] or "", m["id"]))
        keep, others = members[-1], members[:-1]
        upd = {c: keep[c] for c in USER_COLUMNS if c not in ("진행상황", "보고서출력체크")}
        keep_hist = [r[0] for r in conn.execute("SELECT id FROM history WHERE project_id = ?", (keep["id"],))]
        memo = strip_timeline(keep["진행상황"])
        check = keep["보고서출력체크"]
        prev = [x for x in (keep["이전공고번호"] or "").split(",") if x]
        spec = keep["사전규격번호"] if keep["사전규격번호"] != keep["공고번호"] else None
        for o in others:
            for c in upd:
                if c == "수주여부":
                    upd[c] = upd[c] if upd[c] not in ("", None, "검토중") else (o[c] or upd[c])
                elif c == "발주청담당":
                    upd[c] = _merge_contact(upd[c], o[c])
                else:
                    upd[c] = _merge_text(upd[c], o[c])
            om = strip_timeline(o["진행상황"])
            if om and om not in memo:
                memo = "\n".join(x for x in (memo, om) if x)
            check = check or o["보고서출력체크"]
            if o["공고번호"] != o["사전규격번호"]:
                prev += [n for n in (o["이전공고번호"] or "").split(",") if n] + [o["공고번호"]]
            spec = spec or o["사전규격번호"]
            conn.execute("UPDATE history SET project_id = ? WHERE project_id = ?", (keep["id"], o["id"]))
            conn.execute("UPDATE snapshot_rows SET project_id = ? WHERE project_id = ? AND NOT EXISTS "
                         "(SELECT 1 FROM snapshot_rows s WHERE s.snapshot_id = snapshot_rows.snapshot_id "
                         "AND s.project_id = ?)", (keep["id"], o["id"], keep["id"]))
            conn.execute("DELETE FROM projects WHERE id = ?", (o["id"],))
            merged += 1
        # 남는 행(진행 중 공고)의 이력을 뒤로 다시 넣어, 같은 날짜면 취소 → 재공고 순으로 타임라인이 그려지게 함
        if keep_hist:
            marks = ",".join("?" * len(keep_hist))
            hcols = "project_id, 공고번호, 변경일시, 기준일, 이전단계, 신규단계, 내용"
            conn.execute(f"INSERT INTO history ({hcols}) SELECT {hcols} FROM history WHERE id IN ({marks}) ORDER BY id",
                         keep_hist)
            conn.execute(f"DELETE FROM history WHERE id IN ({marks})", keep_hist)
        prev = list(dict.fromkeys(x for x in prev if x != keep["공고번호"]))
        conn.execute(
            f"UPDATE projects SET {', '.join(f'{c} = ?' for c in upd)}, 진행상황 = ?, 보고서출력체크 = ?, "
            "이전공고번호 = ?, 사전규격번호 = COALESCE(사전규격번호, ?), 수정일시 = ? WHERE id = ?",
            [*upd.values(), memo, int(bool(check)), ",".join(prev), spec, _now(), keep["id"]],
        )
        _log_history(conn, keep["id"], keep["공고번호"], keep["발주단계"], "",     # 단계 변화 없음 → 타임라인 제외
                     f"같은 사업 행 병합: {', '.join(o['공고번호'] for o in others)} → {keep['공고번호']}",
                     (keep["공고일시"] or _now())[:10])
        _refresh_progress(conn, keep["id"])
        log.info("같은 사업 %d행 병합 → %s", len(others), keep["공고번호"])
    return merged


def refresh_time_stages(now: datetime | None = None, db_path: Path | str | None = None) -> int:
    """다시 수집되지 않은 진행 중 사업도 저장된 일정(PQ마감·입찰개시·입찰마감·개찰)이 지나면 단계를 앞으로 갱신.
    (예: 3주 전 공고된 PQ제출 건 → PQ 마감 후 '입찰', 개찰일 후 '개찰'). 갱신 건수 반환."""
    now = now or datetime.now()
    changed = 0
    placeholders = ",".join("?" * len(CLOSED_STATUSES))
    with closing(get_connection(db_path)) as conn, conn:
        rows = conn.execute(
            f"SELECT * FROM projects WHERE 발주단계 IN (?, ?, ?) AND IFNULL(수주여부, '') NOT IN ({placeholders}) "
            "AND (IFNULL(PQ마감일시,'') <> '' OR IFNULL(입찰마감일시,'') <> '' OR IFNULL(개찰일시,'') <> '')",
            [STAGE_NOTICE, STAGE_PQ, STAGE_BID, *CLOSED_STATUSES],
        ).fetchall()
        for row in rows:
            new = stage_from_schedule(row["PQ마감일시"], row["입찰개시일시"], row["입찰마감일시"], row["개찰일시"], now)
            new = _resolve_stage(row["발주단계"], new)
            if new == row["발주단계"]:
                continue
            # 기준일: 입찰은 PQ 마감일, 개찰은 개찰일
            day = (row["개찰일시"] if new == STAGE_OPENED else row["PQ마감일시"] or row["입찰개시일시"]) or ""
            conn.execute("UPDATE projects SET 발주단계 = ?, 수정일시 = ? WHERE id = ?", (new, _now(), row["id"]))
            _log_history(conn, row["id"], row["공고번호"], row["발주단계"], new,
                         f"일정 경과: {row['발주단계']} → {new}", day[:10] or now.strftime("%Y-%m-%d"))
            _refresh_progress(conn, row["id"])
            changed += 1
    return changed


def close_finished(db_path: Path | str | None = None) -> int:
    """낙찰자결정 단계 사업을 '종결' 처리 (수주여부가 '낙찰'인 당사 수주 건은 그대로 둠). 처리 건수 반환."""
    with closing(get_connection(db_path)) as conn, conn:
        return conn.execute(
            "UPDATE projects SET 수주여부 = '종결', 수정일시 = ? "
            f"WHERE 발주단계 = '{STAGE_AWARD}' AND IFNULL(수주여부, '') NOT IN ('낙찰', '미참여', '종결')",
            (_now(),),
        ).rowcount


# ──────────────────────────────────────────────────────────────
# 조회 / 사용자 편집 저장
# ──────────────────────────────────────────────────────────────
def load_projects(only_checked: bool = False, include_closed: bool = False,
                  db_path: Path | str | None = None) -> pd.DataFrame:
    """시스템 열 + 보고서 15개 열. 공고일시 최신순.
    기본은 진행 중 사업만 (수주여부 '미참여'/'종결' 제외). 수집 기간(7일)과 무관하게 누적 전체."""
    cols = ["id", "공고번호", "사전규격번호", "추정가격_부가세제외", "공고일시", "보고서출력체크", "상세링크"] + REPORT_COLUMNS
    sql = f"SELECT {', '.join(cols)} FROM projects WHERE 1 = 1"
    params: list = []
    if only_checked:
        sql += " AND 보고서출력체크 = 1"
    if not include_closed:
        sql += f" AND IFNULL(수주여부, '') NOT IN ({','.join('?' * len(CLOSED_STATUSES))})"
        params += CLOSED_STATUSES
    sql += " ORDER BY 공고일시 DESC, id DESC"
    with closing(get_connection(db_path)) as conn:
        df = pd.read_sql_query(sql, conn, params=params)
    df["보고서출력체크"] = df["보고서출력체크"].astype(bool)
    return df


def count_closed(db_path: Path | str | None = None) -> int:
    with closing(get_connection(db_path)) as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM projects WHERE IFNULL(수주여부, '') IN ({','.join('?' * len(CLOSED_STATUSES))})",
            CLOSED_STATUSES,
        ).fetchone()[0]


def save_user_edits(df: pd.DataFrame, db_path: Path | str | None = None) -> int:
    """편집 테이블의 사용자 입력 열만 id 기준으로 저장. 실제 변경된 행 수 반환."""
    cols = [c for c in USER_COLUMNS if c in df.columns]
    if "id" not in df.columns or not cols:
        return 0
    changed = 0
    with closing(get_connection(db_path)) as conn, conn:
        for rec in df[["id"] + cols].to_dict("records"):
            values = []
            for c in cols:
                val = rec[c]
                if c == "보고서출력체크":
                    val = int(bool(val))
                elif val is None or (isinstance(val, float) and pd.isna(val)):
                    val = ""
                values.append(val)
            where = " OR ".join(f"{c} IS NOT ?" for c in cols)
            cur = conn.execute(
                f"UPDATE projects SET {', '.join(f'{c} = ?' for c in cols)}, 수정일시 = ? "
                f"WHERE id = ? AND ({where})",
                values + [_now(), int(rec["id"])] + values,
            )
            changed += cur.rowcount
    return changed


def set_report_check(ids: list[int], checked: bool, db_path: Path | str | None = None) -> None:
    with closing(get_connection(db_path)) as conn, conn:
        conn.executemany(
            "UPDATE projects SET 보고서출력체크 = ?, 수정일시 = ? WHERE id = ?",
            [(int(checked), _now(), i) for i in ids],
        )


def get_history(notice_no: str | None = None, db_path: Path | str | None = None) -> pd.DataFrame:
    sql = """
        SELECT h.변경일시, h.공고번호, p.사업명, h.이전단계, h.신규단계, h.내용
        FROM history h JOIN projects p ON p.id = h.project_id
    """
    params: tuple = ()
    if notice_no:
        sql += " WHERE h.공고번호 = ? OR p.공고번호 = ?"
        params = (notice_no, notice_no)
    sql += " ORDER BY h.변경일시 DESC, h.id DESC"
    with closing(get_connection(db_path)) as conn:
        return pd.read_sql_query(sql, conn, params=params)


def get_meta(key: str, default: str = "", db_path: Path | str | None = None) -> str:
    with closing(get_connection(db_path)) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key: str, value: str, db_path: Path | str | None = None) -> None:
    with closing(get_connection(db_path)) as conn, conn:
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def delete_project(project_id: int, db_path: Path | str | None = None) -> None:
    with closing(get_connection(db_path)) as conn, conn:
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))


# ──────────────────────────────────────────────────────────────
# 개찰결과 누적 (복수예가 사정률 분석)
# ──────────────────────────────────────────────────────────────
BID_RESULT_COLUMNS = [
    "공고번호", "공고차수", "분류번호", "재입찰번호", "사업명", "발주처", "권역", "세부기관", "개찰일시",
    "참가업체수", "기초금액", "예정가격", "예가개수", "사정률", "1순위업체", "1순위투찰금액", "1순위투찰률",
]


def upsert_notice_meta(rows: list[dict], db_path: Path | str | None = None) -> int:
    """입찰공고 메타(낙찰하한율·업무구분) 누적. 저장 건수 반환."""
    if not rows:
        return 0
    cols = ["공고번호", "업무구분", "낙찰하한율", "추정가격", "배정예산", "발주처", "공고일"]
    with closing(get_connection(db_path)) as conn, conn:
        conn.executemany(
            f"INSERT INTO notice_meta ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            "ON CONFLICT(공고번호) DO UPDATE SET "
            + ", ".join(f"{c} = COALESCE(excluded.{c}, {c})" for c in cols[1:]),
            [[r.get(c) for c in cols] for r in rows],
        )
        _apply_notice_meta(conn)
    return len(rows)


def _apply_notice_meta(conn: sqlite3.Connection) -> None:
    """notice_meta의 낙찰하한율·업무구분을 bid_results에 채움 (비어 있는 것만)."""
    conn.execute(
        """UPDATE bid_results SET
             낙찰하한율 = COALESCE(낙찰하한율, (SELECT m.낙찰하한율 FROM notice_meta m WHERE m.공고번호 = bid_results.공고번호)),
             업무구분 = COALESCE(업무구분, (SELECT m.업무구분 FROM notice_meta m WHERE m.공고번호 = bid_results.공고번호))
           WHERE 낙찰하한율 IS NULL OR 업무구분 IS NULL"""
    )


def upsert_bid_results(rows: list[dict], db_path: Path | str | None = None) -> dict:
    """개찰결과 누적 저장 (같은 공고·차수·분류·재입찰은 갱신). {'inserted', 'updated'} 반환."""
    stats = {"inserted": 0, "updated": 0}
    q = [f'"{c}"' for c in BID_RESULT_COLUMNS]
    with closing(get_connection(db_path)) as conn, conn:
        for r in rows:
            if is_mock_notice(r.get("공고번호", "")):
                continue
            key = [r.get(c, "") or "" for c in BID_RESULT_COLUMNS[:4]]
            exists = conn.execute(
                "SELECT 1 FROM bid_results WHERE 공고번호 = ? AND 공고차수 = ? AND 분류번호 = ? AND 재입찰번호 = ?", key,
            ).fetchone()
            vals = key + [r.get(c) for c in BID_RESULT_COLUMNS[4:]]
            conn.execute(
                f"INSERT INTO bid_results ({', '.join(q)}) VALUES ({', '.join('?' * len(q))}) "
                "ON CONFLICT(공고번호, 공고차수, 분류번호, 재입찰번호) DO UPDATE SET "
                + ", ".join(f"{c} = COALESCE(excluded.{c}, {c})" for c in q[4:]),
                vals,
            )
            stats["updated" if exists else "inserted"] += 1
        _apply_notice_meta(conn)
    return stats


def missing_floor_notice_nos(limit: int = 300, db_path: Path | str | None = None) -> list[str]:
    """낙찰하한율이 비어 있는 개찰결과의 공고번호 (공고번호 조회로 보충할 대상)."""
    with closing(get_connection(db_path)) as conn:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT 공고번호 FROM bid_results WHERE 낙찰하한율 IS NULL "
            "AND 공고번호 NOT IN (SELECT 공고번호 FROM notice_meta) ORDER BY 개찰일시 DESC LIMIT ?", (limit,))]


def load_bid_results(db_path: Path | str | None = None) -> pd.DataFrame:
    with closing(get_connection(db_path)) as conn:
        return pd.read_sql_query("SELECT * FROM bid_results ORDER BY 개찰일시 DESC", conn)


# ── 복수예가 사정률 분석 표본: 기술용역 전용 + PQ 대상 여부 ─────────────
RATE_KIND = "기술용역"                  # 분석 대상 업무구분 (일반용역·미확인은 제외)
RATE_VALID_RANGE = (90.0, 110.0)        # 사정률 이상치 제외 범위 (입력 오류 등)
PQ_ESTIMATE_MIN = PQ_PRESUMED_PRICE_MIN  # 2.3억 원 (추정가격, 부가세 제외)
VAT_FACTOR = 1.1
PQ_ALL, PQ_TARGET, PQ_NON = "전체 기술용역", "PQ 대상", "PQ 비대상"
PQ_FILTERS = [PQ_ALL, PQ_TARGET, PQ_NON]
PQ_FILTER_LABELS = {
    PQ_ALL: "① 전체 기술용역",
    PQ_TARGET: "② PQ 대상 (추정가격 2.3억 원 이상)",
    PQ_NON: "③ PQ 비대상 (2.3억 원 미만 일반입찰)",
}


def _estimate_price(presumed, base, budget) -> tuple[int | None, str]:
    """PQ 판정용 추정가격(부가세 제외)과 산정 근거.
    원공고 추정가격 → 기초금액 ÷ 1.1 → 배정예산 ÷ 1.1 순."""
    def ok(v):
        return v is not None and not (isinstance(v, float) and math.isnan(v)) and v > 0
    if ok(presumed):
        return int(presumed), "공고 추정가격"
    if ok(base):
        return round(base / VAT_FACTOR), "기초금액÷1.1"
    if ok(budget):
        return round(budget / VAT_FACTOR), "배정예산÷1.1"
    return None, ""


def load_rate_samples(pq: str = PQ_ALL, db_path: Path | str | None = None) -> pd.DataFrame:
    """사정률 분석 표본: 기술용역 개찰결과 중 사정률이 정상 범위인 건.
    열 추가: 추정가격(산정), 추정가격근거, PQ구분('PQ 대상' / 'PQ 비대상')."""
    with closing(get_connection(db_path)) as conn:
        df = pd.read_sql_query(
            """SELECT b.*, m.추정가격 AS 공고추정가격, m.배정예산 AS 공고배정예산
                 FROM bid_results b LEFT JOIN notice_meta m ON m.공고번호 = b.공고번호
                WHERE COALESCE(b.업무구분, m.업무구분) = ?
                  AND b.사정률 IS NOT NULL AND b.사정률 BETWEEN ? AND ?
                ORDER BY b.개찰일시 DESC""",
            conn, params=(RATE_KIND, *RATE_VALID_RANGE))
    est = [_estimate_price(p, b, g) for p, b, g in zip(df["공고추정가격"], df["기초금액"], df["공고배정예산"])]
    df["추정가격(산정)"] = pd.array([e[0] for e in est], dtype="Int64")
    df["추정가격근거"] = [e[1] for e in est]
    df["PQ구분"] = [("" if e[0] is None else PQ_TARGET if e[0] >= PQ_ESTIMATE_MIN else PQ_NON) for e in est]
    if pq in (PQ_TARGET, PQ_NON):
        df = df[df["PQ구분"] == pq]
    return df.reset_index(drop=True)


def rate_sample_exclusions(db_path: Path | str | None = None) -> dict:
    """사정률이 있지만 분석에서 빠진 건수: 일반용역 등 다른 업무구분 / 업무구분 미확인."""
    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            """SELECT SUM(k IS NOT NULL AND k <> ?), SUM(k IS NULL)
                 FROM (SELECT COALESCE(b.업무구분, m.업무구분) AS k
                         FROM bid_results b LEFT JOIN notice_meta m ON m.공고번호 = b.공고번호
                        WHERE b.사정률 BETWEEN ? AND ?)""", (RATE_KIND, *RATE_VALID_RANGE)).fetchone()
    return {"other_kind": int(row[0] or 0), "unknown_kind": int(row[1] or 0)}


RATE_SUMMARY_REGIONS = [("경기", "경기도"), ("경북", "경상북도"), ("대구", "대구광역시"), ("부산국토청", "국토교통부 부산청")]
RATE_SUMMARY_COLUMNS = ["광역 권역", "표본 수 n", "평균 사정률 μ(%)", "표준편차 σ(%p)",
                        "PQ 대상 n", "PQ 대상 μ(%)", "PQ 비대상 n", "PQ 비대상 μ(%)", "개찰 기간"]


def rate_summary(samples: pd.DataFrame) -> pd.DataFrame:
    """4개 광역 권역별 기술용역 사정률 요약 (+ 4개 권역 합계 행). 표본이 없으면 빈칸(None)."""
    def stats(d: pd.DataFrame) -> tuple:
        r = d["사정률"].astype(float)
        mu = round(float(r.mean()), 4) if len(r) else None
        sd = round(float(r.std(ddof=1)), 4) if len(r) > 1 else None
        return len(r), mu, sd

    def row(name: str, d: pd.DataFrame) -> list:
        n, mu, sd = stats(d)
        tn, tmu, _ = stats(d[d["PQ구분"] == PQ_TARGET])
        nn, nmu, _ = stats(d[d["PQ구분"] == PQ_NON])
        dates = d["개찰일시"].dropna().astype(str).str[:10]
        period = f"{dates.min()} ~ {dates.max()}" if len(dates) else ""
        return [name, n, mu, sd, tn, tmu, nn, nmu, period]

    regions = [r for r, _ in RATE_SUMMARY_REGIONS]
    rows = [row(full, samples[samples["권역"] == r]) for r, full in RATE_SUMMARY_REGIONS]
    rows.append(row("4개 권역 합계", samples[samples["권역"].isin(regions)]))
    return pd.DataFrame(rows, columns=RATE_SUMMARY_COLUMNS)


# ──────────────────────────────────────────────────────────────
# 주간 보고서 스냅샷 (변동분 붉은색 강조 기준)
# ──────────────────────────────────────────────────────────────
def _snapshot_value(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def save_snapshot(df: pd.DataFrame, kind: str = "주간", file_path: str = "",
                  db_path: Path | str | None = None) -> int:
    """보고서에 출력한 행들의 15개 열 값을 스냅샷으로 저장. snapshot id 반환."""
    import json
    with closing(get_connection(db_path)) as conn, conn:
        sid = conn.execute("INSERT INTO report_snapshots (생성일시, 구분, 파일경로) VALUES (?, ?, ?)",
                           (_now(), kind, file_path)).lastrowid
        conn.executemany(
            'INSERT INTO snapshot_rows (snapshot_id, project_id, 공고번호, "values") VALUES (?, ?, ?, ?)',
            [(sid, int(r["id"]), r.get("공고번호", ""),
              json.dumps({c: _snapshot_value(r.get(c)) for c in REPORT_COLUMNS}, ensure_ascii=False))
             for r in df.to_dict("records")],
        )
    return sid


def latest_snapshot(kind: str = "주간", db_path: Path | str | None = None) -> tuple[dict | None, dict[int, dict]]:
    """직전 스냅샷 (정보, {project_id: {열: 값}}). 없으면 (None, {})."""
    import json
    with closing(get_connection(db_path)) as conn:
        info = conn.execute("SELECT * FROM report_snapshots WHERE 구분 = ? ORDER BY id DESC LIMIT 1",
                            (kind,)).fetchone()
        if not info:
            return None, {}
        rows = conn.execute('SELECT project_id, "values" FROM snapshot_rows WHERE snapshot_id = ?',
                            (info["id"],)).fetchall()
    return dict(info), {r["project_id"]: json.loads(r["values"]) for r in rows}


def diff_against_snapshot(df: pd.DataFrame, prev: dict[int, dict], has_snapshot: bool) -> dict[int, set[str]]:
    """{project_id: 바뀐 열 이름 집합}. 직전 스냅샷에 없던 행(이번 주 신규)은 모든 열.
    스냅샷이 아예 없으면(첫 보고서) 빈 dict → 전부 검정."""
    if not has_snapshot:
        return {}
    out: dict[int, set[str]] = {}
    for r in df.to_dict("records"):
        pid = int(r["id"])
        old = prev.get(pid)
        if old is None:
            out[pid] = set(REPORT_COLUMNS)
            continue
        changed = {c for c in REPORT_COLUMNS if _snapshot_value(r.get(c)) != old.get(c, "")}
        if changed:
            out[pid] = changed
    return out
