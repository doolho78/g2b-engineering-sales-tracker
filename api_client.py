"""조달청 나라장터 Open API 연동 모듈 (공공데이터포털).

사용 서비스
  - 조달청_나라장터 입찰공고정보서비스 (용역)   : getBidPblancListInfoServc
  - 조달청_나라장터 사전규격정보서비스 (용역)   : getPublicPrcureThngInfoServc
  - 조달청_나라장터 낙찰정보서비스 (용역)       : getScsbidListSttusServc

수집 조건
  1. 기간 : 조회 시점 전일 기준 7일 전 00:00 ~ 전일 23:55 사이 게시·변경된 건
  2. 수요기관 : 대구광역시·경상북도 및 산하 구·군·시, 산하 공사·공단
  3. 금액 : 추정가격(VAT 제외) 2.3억 이상 (추정가격 없으면 배정예산 2.53억 이상)
  4. 공고명 : 타당성조사/타당성검토/기본설계/실시설계/기본계획/기본 및 실시설계 (OR)

※ 2026-12-11 실제 인증키로 3개 서비스 모두 확인 (엔드포인트·요청변수·응답 필드).
   입찰공고는 BidPublicInfoService02 / getBidPblancListInfoServc02, 1일 초과 조회 시 오류 07 → 하루 단위 분할.
   입찰공고 응답에는 수요기관 담당부서 필드가 없어 해당부서는 공란으로 둡니다.
※ 실제 조달청 Open API 응답만 사용합니다. 예시(Mock) 데이터 기능은 2026-12-15 제거했습니다.

인증키(DATA_GO_KR_SERVICE_KEY) 읽는 순서 — get_setting / resolve_service_key
  1) 웹앱 사이드바 입력값 (이번 접속에만 사용)
  2) st.secrets  : Streamlit Community Cloud의 Secrets 또는 로컬 .streamlit/secrets.toml
  3) 환경변수    : 로컬 .env 파일(python-dotenv) 또는 OS 환경변수
"""
from __future__ import annotations

import logging
import os
import random
import re
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta
from urllib.parse import unquote

import requests
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

SERVICE_KEY_NAME = "DATA_GO_KR_SERVICE_KEY"


def _from_secrets(name: str) -> str:
    """st.secrets 값 (Streamlit Cloud Secrets 또는 .streamlit/secrets.toml). 없거나 Streamlit 밖이면 ''."""
    try:
        import streamlit as st
        # secrets 파일이 없을 때 st.secrets 접근이 오류를 내지 않도록 먼저 확인 (Cloud Secrets도 이 파일로 제공됨)
        if not st.secrets.load_if_toml_exists():
            return ""
        value = st.secrets.get(name)
        if value is None:   # [data_go_kr] 같은 섹션 안에 넣은 경우도 허용
            for section in st.secrets.values():
                if hasattr(section, "get") and section.get(name) is not None:
                    value = section.get(name)
                    break
        return str(value or "").strip()
    except Exception:       # Streamlit 미설치·secrets 형식 오류 등 → 다음 순서(.env)로
        return ""


def get_setting(name: str, default: str = "") -> str:
    """설정값: st.secrets → 환경변수(.env) → 기본값 순."""
    return _from_secrets(name) or os.getenv(name, "").strip() or default


def resolve_service_key(explicit: str | None = None) -> tuple[str, str]:
    """(인증키, 출처). 출처: '사이드바 입력' / 'st.secrets' / '.env·환경변수' / ''. 키 값은 출력하지 말 것."""
    if explicit and explicit.strip():
        return explicit.strip(), "사이드바 입력"
    if key := _from_secrets(SERVICE_KEY_NAME):
        return key, "st.secrets"
    if key := os.getenv(SERVICE_KEY_NAME, "").strip():
        return key, ".env·환경변수"
    return "", ""

# ──────────────────────────────────────────────────────────────
# API 설정
# ──────────────────────────────────────────────────────────────
ENDPOINTS = {
    # 승인 서비스 End Point: .../ad/BidPublicInfoService02, 오퍼레이션도 ...Servc02 (2026-12-11 실호출 확인)
    # (02 없는 서비스 주소는 미등록 키 오류 30, 02 없는 오퍼레이션명은 서비스 없음 오류 12)
    "bid": "https://apis.data.go.kr/1230000/ad/BidPublicInfoService02/getBidPblancListInfoServc02",
    "prespec": "https://apis.data.go.kr/1230000/ao/HrcspSsstndrdInfoService/getPublicPrcureThngInfoServc",
    "award": "https://apis.data.go.kr/1230000/as/ScsbidInfoService/getScsbidListSttusServc",
    # 개찰결과(용역) 목록: 수요기관·개찰일시·1순위 업체 정보(opengCorpInfo = 업체^사업자번호^대표^투찰금액^투찰률)
    "openg": "https://apis.data.go.kr/1230000/as/ScsbidInfoService/getOpengResultListInfoServc",
    # 개찰결과(용역) 예비가격 상세: 공고당 복수예비가격 15행, 각 행에 예정가격(plnprc)·기초금액(bssamt)
    "prepar": "https://apis.data.go.kr/1230000/as/ScsbidInfoService/getOpengResultListInfoServcPreparPcDetail",
}

# 조회구분(inqryDiv) 코드
INQRY_DIV = {
    "bid": {"registered": "1", "by_no": "2", "changed": "3"},
    "prespec": {"registered": "1", "changed": "3"},
    "award": {"registered": "1"},
    "openg": {"registered": "1"},
    "prepar": {"registered": "1"},
}

SERVICE_NAMES = {
    "bid": "조달청_나라장터 입찰공고정보서비스",
    "prespec": "조달청_나라장터 사전규격정보서비스",
    "award": "조달청_나라장터 낙찰정보서비스",
    "openg": "조달청_나라장터 낙찰정보서비스(개찰결과)",
    "prepar": "조달청_나라장터 낙찰정보서비스(예비가격 상세)",
}
# 연결 점검 대상 (개찰결과·예가상세는 낙찰정보서비스와 같은 활용신청)
CHECK_SERVICES = ["bid", "prespec", "award"]

PAGE_SIZE = 999   # 한 페이지 최대 건수 (999까지 허용 확인, 2026-12 실측) — 호출 횟수 절감
PARALLEL_PAGES = 5   # 2페이지 이후 동시 조회 수
API_DT_FMT = "%Y%m%d%H%M"
# 조회기간이 길면 '07 입력범위값 초과'를 주는 서비스가 있어(낙찰정보는 1일 이내만 허용, 2026-12 실측)
# 해당 오류가 나면 하루 단위로 나눠 다시 조회
RANGE_ERROR_CODE = "07"
# 게이트웨이 '초당 서비스 요청제한 횟수 초과' → 잠시 후 재시도
RATE_LIMIT_CODE = "23"
RATE_LIMIT_RETRIES = 5
# 요청 시작 간격 하한 (초). 동시 조회 시 초당 제한(23)에 걸리지 않도록 모든 스레드가 공유
MIN_REQUEST_INTERVAL = 0.3
_THROTTLE_LOCK = threading.Lock()
_last_request_at = 0.0

# 오류 코드 → 사용자 안내
AUTH_ERROR_HINTS = {
    "30": "인증키가 이 서비스에 등록되지 않았습니다. 공공데이터포털에서 '{svc}' 활용신청을 하세요 "
          "(승인 직후에는 반영까지 1~2시간 걸릴 수 있습니다).",
    "31": "인증키 활용기간이 만료되었습니다. 공공데이터포털에서 연장 신청하세요.",
    "22": "일일 호출 한도를 초과했습니다. 내일 다시 시도하거나 운영계정으로 변경하세요.",
    "20": "서비스 접근이 거부되었습니다. 활용신청 승인 상태를 확인하세요.",
    "12": "해당 오픈API 서비스가 없거나 폐기되었습니다. 엔드포인트 주소를 확인하세요.",
}

# ──────────────────────────────────────────────────────────────
# 필터 기준
# ──────────────────────────────────────────────────────────────
PQ_PRESUMED_PRICE_MIN = 230_000_000   # 추정가격(VAT 제외) 2.3억
PQ_BUDGET_MIN = 253_000_000           # 배정예산(VAT 포함) 2.53억

TITLE_KEYWORDS = ["타당성조사", "타당성검토", "기본및실시설계", "기본설계", "실시설계", "기본계획"]

# ── 발주처(수요기관) 권역 ─────────────────────────────────────
# 대구광역시 / 경상북도 / 경기도 / 국토교통부 부산지방국토관리청, 각 산하 기관
REGION_DAEGU, REGION_GB, REGION_GG, REGION_BUSAN = "대구", "경북", "경기", "부산국토청"
REGIONS = [REGION_DAEGU, REGION_GB, REGION_GG, REGION_BUSAN]
REGION_LABELS = {
    REGION_DAEGU: "대구광역시 및 산하",
    REGION_GB: "경상북도 및 산하",
    REGION_GG: "경기도 및 산하",
    REGION_BUSAN: "부산지방국토관리청 및 산하",
}

# 경북 22개 시·군 (군위군은 2023.7 대구로 편입)
GYEONGBUK_SIGUNGU = [
    "포항시", "경주시", "김천시", "안동시", "구미시", "영주시", "영천시", "상주시",
    "문경시", "경산시", "의성군", "청송군", "영양군", "영덕군", "청도군", "고령군",
    "성주군", "칠곡군", "예천군", "봉화군", "울진군", "울릉군",
]
# 경기 31개 시·군 ('광주시'는 경기도 광주시. 광주광역시는 이름에 '광주시'가 들어가지 않음)
GYEONGGI_SIGUNGU = [
    "수원시", "성남시", "의정부시", "안양시", "부천시", "광명시", "평택시", "동두천시",
    "안산시", "고양시", "과천시", "구리시", "남양주시", "오산시", "시흥시", "군포시",
    "의왕시", "하남시", "용인시", "파주시", "이천시", "안성시", "김포시", "화성시",
    "광주시", "양주시", "포천시", "여주시", "연천군", "가평군", "양평군",
]
# 대구 구·군 중 이름만으로 구분되는 곳 (중구·동구·서구·남구·북구는 '대구' 포함 시에만 인정)
DAEGU_SIGUNGU = ["수성구", "달서구", "달성군", "군위군"]
# 부산지방국토관리청 산하 국토관리사무소 (나라장터 수요기관명 '국토교통부 부산지방국토관리청 ○○국토관리사무소')
BUSAN_RLMO_OFFICES = ["대구", "포항", "진영", "김해", "진주", "영주"]
# 다른 광역 지자체로 시작하는 이름은 대상 아님 (예: '부산광역시 해운대구'의 '대구'에 걸리지 않게)
OTHER_PROVINCE_PREFIX = re.compile(
    r"^(서울|부산광역시|부산시|인천|광주광역시|대전|울산|세종|강원|충청|충북|충남|전라|전북|전남|경상남도|경남|제주)")

# 이름만으로 권역을 알 수 있는 산하 공기업·사업소 (제외 규칙보다 먼저 인정)
AFFILIATED_AGENCIES = {
    "대구도시개발공사": REGION_DAEGU, "대구도시공사": REGION_DAEGU, "대구교통공사": REGION_DAEGU,
    "대구시설공단": REGION_DAEGU, "대구환경공단": REGION_DAEGU,
    "경북개발공사": REGION_GB, "경상북도개발공사": REGION_GB, "경북문화관광공사": REGION_GB,
    "경기주택도시공사": REGION_GG, "경기도시공사": REGION_GG, "경기교통공사": REGION_GG,
    "경기도건설본부": REGION_GG,
}

# 지역명이 들어가도 지자체·부산국토청 산하가 아닌 기관 (국가기관·국립대·교육청 등)
EXCLUDE_AGENCY_PATTERNS = [
    r"^(한국|국가|국립)", r"대학", r"병원", r"(대구|경북|경기|부산)지방", r"교육(지원)?청",
    r"경찰", r"우정청", r"병무청", r"세관", r"법원", r"검찰", r"국토관리", r"지방국토",
    # 중앙부처·국가기관 소속 (예: '법무부 대구소년원', '질병관리청 경북권질병대응센터')
    r"^(법무부|행정안전부|국방부|교육부|환경부|기획재정부|보건복지부|고용노동부|농림축산식품부|해양수산부|"
    r"문화체육관광부|산업통상자원부|과학기술정보통신부|중소벤처기업부|국토교통부|질병관리청|조달청|관세청|"
    r"국세청|산림청|기상청|소방청|해양경찰청|농촌진흥청|문화재청|국가유산청)",
    r"과학기술원", r"국가정보자원",
]

# ──────────────────────────────────────────────────────────────
# 응답 필드 후보 (서비스·버전에 따라 이름이 달라 앞에서부터 첫 값 사용)
# ──────────────────────────────────────────────────────────────
DEPT_KEYS = ["dminsttOfclDeptNm", "ntceInsttOfclDeptNm", "ofclDeptNm", "deptNm"]
OFCL_NAME_KEYS = ["dminsttOfclNm", "ntceInsttOfclNm", "ofclNm"]
OFCL_TEL_KEYS = ["dminsttOfclTelNo", "ntceInsttOfclTelNo", "ofclTelNo"]
PQ_DEADLINE_KEYS = ["pqApplDocRcptDt", "pqDocRcptClseDt", "pqApplDocRcptClseDt"]

# 발주청담당 기본값: 임의 이름·연락처를 넣지 않고 항상 이 3줄로 시작
DEFAULT_CONTACT = "과장:\n팀장:\n담당:"

# 공고 원문 링크 (나라장터 상세조회 페이지, 새 탭으로 열림)
G2B_MAIN_URL = "https://www.g2b.go.kr"
BID_URL_KEYS = ["bidNtceDtlUrl", "bidNtceUrl"]
# bidNtceDtlUrl이 비어 있을 때 쓰는 입찰공고 상세조회 URL (차세대 나라장터 링크 형식)
BID_DETAIL_URL_TEMPLATE = "https://www.g2b.go.kr/link/PNPE027_01/single/?bidPbancNo={no}&bidPbancOrd={ord}"
PRESPEC_URL_KEYS = ["bfSpecDtlUrl", "bfSpecRgstDtlUrl", "dtlUrl"]
# 사전규격 상세조회 URL (사전규격 API 응답에는 상세 URL 필드가 없어 등록번호로 조합)
PRESPEC_DETAIL_URL_TEMPLATE = "https://www.g2b.go.kr/link/PRVA004_02/single/?bfSpecRegNo={no}"
# 외부 링크가 막힐 때 공고번호로 직접 조회할 나라장터 화면
G2B_SEARCH_HINT = "나라장터(www.g2b.go.kr) → 입찰공고 / 사전규격 검색창에 공고번호 붙여넣기"


def is_mock_notice(no: str) -> bool:
    """과거 예시 데이터의 공고번호('MOCK…')인지. DB 정리·저장 차단에만 사용."""
    return str(no or "").startswith("MOCK")
VAT_INCL_AMOUNT_KEYS = ["asignBdgtAmt", "bssamt"]   # 배정예산 → 기초금액 순

# 발주단계
STAGE_PRESPEC = "사전규격공개"
STAGE_NOTICE = "입찰공고"
STAGE_PQ = "PQ제출"
STAGE_BID = "입찰"
STAGE_OPENED = "개찰"
STAGE_AWARD = "낙찰자결정"
STAGE_CANCEL = "공고취소"
STAGE_ORDER = [STAGE_PRESPEC, STAGE_NOTICE, STAGE_PQ, STAGE_BID, STAGE_OPENED, STAGE_AWARD, STAGE_CANCEL]


class NaraApiError(RuntimeError):
    def __init__(self, msg: str, code: str = ""):
        super().__init__(msg)
        self.code = code


# ──────────────────────────────────────────────────────────────
# 결과 레코드
# ──────────────────────────────────────────────────────────────
@dataclass
class ProjectRecord:
    record_key: str                  # 중복 판정 키 (입찰공고번호 또는 PRE-사전규격등록번호)
    source: str                      # 수집 출처: 사전규격 / 입찰공고 / 낙찰
    demand_agency: str               # 발주처(수요기관명)
    title: str                       # 사업명(용역명)
    amount_vat_incl: int | None      # 부가세포함금액(배정예산 또는 기초금액)
    presumed_price: int | None       # 추정가격(부가세 제외)
    notice_no: str                   # 입찰공고번호-차수
    pre_spec_no: str                 # 사전규격등록번호
    stage: str                       # 발주단계
    order_date: str                  # 발주시기: 공고일 YYYY-MM-DD
    opening_dt: str                  # 개찰일시 YYYY-MM-DD HH:MM
    department: str                  # 해당부서
    agency_contact: str              # 발주청담당 (과장/팀장/담당 3줄)
    contact_ref: str = ""            # API 담당자 원본 (참고용)
    matched_keyword: str = ""
    winner: str = ""                 # 낙찰업체
    award_amount: int | None = None  # 낙찰금액
    detail_url: str = ""
    # 장기 추적용 일정 (DB에 저장해 두고, 다시 수집되지 않아도 날짜가 지나면 단계를 갱신)
    pq_deadline: str = ""            # PQ 신청서 접수 마감 YYYY-MM-DD HH:MM
    bid_begin: str = ""              # 입찰 개시
    bid_close: str = ""              # 입찰 마감
    bid_ord: str = ""                # 공고 차수
    notice_kind: str = ""            # 등록공고 / 재공고 / 변경공고 / 취소공고
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def amount_mil(self) -> float | None:
        """부가세포함금액 백만원 단위."""
        return None if self.amount_vat_incl is None else round(self.amount_vat_incl / 1_000_000, 1)

    def to_dict(self, include_raw: bool = False) -> dict:
        d = asdict(self)
        if not include_raw:
            d.pop("raw")
        d["amount_mil"] = self.amount_mil
        return d


# 화면·보고서용 한글 컬럼명
DISPLAY_COLUMNS = {
    "demand_agency": "발주처",
    "title": "사업명",
    "amount_mil": "부가세포함금액(백만원)",
    "presumed_price": "추정가격(VAT제외)",
    "notice_no": "공고번호",
    "pre_spec_no": "사전규격번호",
    "stage": "발주단계",
    "order_date": "발주시기",
    "opening_dt": "개찰일시",
    "department": "해당부서",
    "agency_contact": "발주청담당",
    "winner": "낙찰업체",
}


# ──────────────────────────────────────────────────────────────
# 공통 유틸
# ──────────────────────────────────────────────────────────────
def query_window(ref: datetime | None = None) -> tuple[datetime, datetime]:
    """조회 시점 전일 기준 7일 전 00:00 ~ 전일 23:55."""
    yesterday = (ref or datetime.now()).date() - timedelta(days=1)
    return (
        datetime.combine(yesterday - timedelta(days=7), time(0, 0)),
        datetime.combine(yesterday, time(23, 55)),
    )


def _first(item: dict, keys: list[str]) -> str:
    for k in keys:
        v = item.get(k)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def _to_int(v) -> int | None:
    if v in (None, ""):
        return None
    try:
        n = int(float(str(v).replace(",", "")))
    except ValueError:
        return None
    return n or None   # 0은 '값 없음'으로 취급


_DT_FORMATS = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y%m%d%H%M%S", "%Y%m%d%H%M", "%Y-%m-%d", "%Y%m%d"]


def _to_float(v) -> float | None:
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def notice_meta_rows(items: list[dict]) -> list[dict]:
    """입찰공고 원본 → 대상 권역 공고의 낙찰하한율·업무구분 (개찰결과 분석에 붙이기 위해 누적)."""
    out = {}
    for it in items:
        agency = _demand_agency(it)
        if not it.get("bidNtceNo") or classify_agency(agency)[0] == "기타":
            continue
        out[it["bidNtceNo"]] = {
            "공고번호": it["bidNtceNo"], "업무구분": it.get("srvceDivNm", ""),
            "낙찰하한율": _to_float(it.get("sucsfbidLwltRate")), "추정가격": _to_int(it.get("presmptPrce")),
            "배정예산": _to_int(it.get("asignBdgtAmt")), "발주처": agency, "공고일": _fmt_date(it.get("bidNtceDt")),
        }
    return list(out.values())


def _parse_dt(v) -> datetime | None:
    if not v:
        return None
    s = str(v).strip()
    for fmt in _DT_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _fmt_date(v) -> str:
    dt = _parse_dt(v)
    return dt.strftime("%Y-%m-%d") if dt else ""


def _fmt_dt(v) -> str:
    dt = _parse_dt(v)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def stage_from_schedule(pq_deadline, bid_begin, bid_close, opening, now: datetime) -> str:
    """공고 일정(PQ 마감·입찰 개시·입찰 마감·개찰)과 기준 시점으로 발주단계 결정.
    수집 때와, 다시 수집되지 않은 진행 사업의 단계를 날짜 경과에 따라 갱신할 때 함께 사용."""
    pq_close = _parse_dt(pq_deadline)
    begin = _parse_dt(bid_begin)
    close = _parse_dt(bid_close)
    openg = _parse_dt(opening) or close
    if pq_close and now <= pq_close:
        return STAGE_PQ
    if begin and now < begin:
        return STAGE_NOTICE
    if not begin and not close:   # 설계공모·협상계약 등 입찰기간 미표기
        return STAGE_NOTICE if not openg or now < openg else STAGE_OPENED
    if openg and now < openg:
        return STAGE_BID
    if openg:
        return STAGE_OPENED
    return STAGE_NOTICE


# ── 사업명 정규화 (사전규격 ↔ 본공고 ↔ 재공고 연결용) ─────────────
# 대괄호 [..] 는 '[사업수행능력평가서 제출 안내]' 같은 안내문구라 통째로 제거.
# 소괄호는 안내성 문구만 제거하고 '(1권역)'처럼 사업을 구분하는 내용은 남김.
_BRACKET_RE = re.compile(r"\[[^\]]*\]|［[^］]*］|【[^】]*】|「|」")
_NOTICE_PAREN_RE = re.compile(r"\([^)]*(재공고|긴급|안내|협상|재입찰|변경|정정|취소|공고|전자시담|수의|PQ|적격|사전규격)[^)]*\)")
_COMMON_SUFFIX_RE = re.compile(
    r"(기본\s*및\s*실시\s*설계|기본\s*설계|실시\s*설계|타당성\s*(조사|검토)|기본\s*계획(\s*수립)?|"
    r"건설\s*엔지니어링|엔지니어링|학술|설계)?\s*(용역|건설엔지니어링)?\s*$")


def core_title(title: str) -> str:
    """사업명 핵심부: 안내문구·공통 접미사('기본 및 실시설계 용역' 등)·공백 제거."""
    t = _BRACKET_RE.sub(" ", title or "")
    t = _NOTICE_PAREN_RE.sub(" ", t)
    t = _COMMON_SUFFIX_RE.sub("", t.strip())
    return re.sub(r"[\s·ㆍ,\-_~]+", "", t)


def title_similarity(a: str, b: str) -> float:
    """핵심 사업명 유사도 (0~1, difflib)."""
    from difflib import SequenceMatcher
    ca, cb = core_title(a), core_title(b)
    if not ca or not cb:
        return 0.0
    return SequenceMatcher(None, ca, cb).ratio()


def match_title_keyword(title: str) -> str:
    """공고명에 포함된 첫 키워드 반환 (없으면 빈 문자열)."""
    t = _normalize(title)
    return next((kw for kw in TITLE_KEYWORDS if kw in t), "")


DAEGU_ALL_SIGUNGU = ["중구", "동구", "서구", "남구", "북구", "수성구", "달서구", "달성군", "군위군"]
DAEGU_HQ = "대구광역시(본청·산하기관)"
DAEGU_CONSTRUCTION = "대구광역시 도시건설본부"
GYEONGBUK_HQ = "경상북도(본청·산하기관)"
GB_NORTH, GB_SOUTH = "경상북도 북부건설사업소", "경상북도 남부건설사업소"
GYEONGGI_HQ = "경기도(본청·산하기관)"
GG_CONSTRUCTION = "경기도 건설본부·건설사업소"
BUSAN_HQ = "부산지방국토관리청(본청)"

# 권역별 세부 기관 선택지 (classify_agency가 돌려주는 unit 값과 동일)
REGION_UNITS = {
    REGION_DAEGU: [DAEGU_HQ, DAEGU_CONSTRUCTION] + [f"대구 {d}" for d in DAEGU_ALL_SIGUNGU],
    REGION_GB: [GYEONGBUK_HQ, GB_NORTH, GB_SOUTH] + GYEONGBUK_SIGUNGU,
    REGION_GG: [GYEONGGI_HQ, GG_CONSTRUCTION] + GYEONGGI_SIGUNGU,
    REGION_BUSAN: [BUSAN_HQ] + [f"{o}국토관리사무소" for o in BUSAN_RLMO_OFFICES],
}
UNIT_OPTIONS = [u for units in REGION_UNITS.values() for u in units]
UNIT_REGION = {u: r for r, units in REGION_UNITS.items() for u in units}


def classify_agency(name: str) -> tuple[str, str]:
    """수요기관명 → (권역: 대구/경북/경기/부산국토청/기타, 세부 기관 단위).

    예) '부산지방국토관리청 진주국토관리사무소' → ('부산국토청', '진주국토관리사무소')
        '경상북도 북부건설사업소' → ('경북', '경상북도 북부건설사업소'), '경기도 화성시' → ('경기', '화성시')
    """
    n = _normalize(name)
    if not n:
        return "기타", name
    # 1) 부산지방국토관리청 및 산하 국토관리사무소 (이름에 '대구'·'포항'이 있어도 지자체가 아님)
    if "부산지방국토관리청" in n or "부산국토청" in n:
        m = re.search(r"([가-힣]{2})국토관리사무소", n)    # 목록에 없는 사무소도 이름 그대로 분류
        return REGION_BUSAN, f"{m.group(1)}국토관리사무소" if m else BUSAN_HQ
    m = re.search(r"(" + "|".join(BUSAN_RLMO_OFFICES) + r")국토관리사무소", n)
    if m and "지방국토관리청" not in n:     # 소속청 표기 없이 사무소명만 있는 경우
        return REGION_BUSAN, f"{m.group(1)}국토관리사무소"
    if OTHER_PROVINCE_PREFIX.match(n):
        return "기타", name
    # 2) 산하 공기업 (제외 규칙보다 먼저)
    affiliated = next((r for a, r in AFFILIATED_AGENCIES.items() if a in n), None)
    # 3) 국가기관·대학·교육청·다른 지방국토청 등 제외
    if affiliated is None and any(re.search(p, n) for p in EXCLUDE_AGENCY_PATTERNS):
        return "기타", name
    # 4) 경북
    if affiliated == REGION_GB or "경상북도" in n or "경북" in n or any(s in n for s in GYEONGBUK_SIGUNGU):
        if "북부건설사업소" in n:
            return REGION_GB, GB_NORTH
        if "남부건설사업소" in n:
            return REGION_GB, GB_SOUTH
        return REGION_GB, next((s for s in GYEONGBUK_SIGUNGU if s in n), GYEONGBUK_HQ)
    # 5) 경기 ('경기장' 같은 단어에 걸리지 않도록 '경기도' 또는 이름 맨 앞 '경기'만 인정)
    if affiliated == REGION_GG or "경기도" in n or n.startswith("경기") or any(s in n for s in GYEONGGI_SIGUNGU):
        if re.search(r"건설(본부|사업소)", n) and not any(s in n for s in GYEONGGI_SIGUNGU):
            return REGION_GG, GG_CONSTRUCTION
        return REGION_GG, next((s for s in GYEONGGI_SIGUNGU if s in n), GYEONGGI_HQ)
    # 6) 대구
    if affiliated == REGION_DAEGU or re.search(r"(?<!해운)대구", n) or any(d in n for d in DAEGU_SIGUNGU):
        m = re.search(r"대구(?:광역시)?(" + "|".join(DAEGU_ALL_SIGUNGU) + ")", n)
        if m:
            return REGION_DAEGU, f"대구 {m.group(1)}"
        for d in DAEGU_SIGUNGU:
            if d in n:
                return REGION_DAEGU, f"대구 {d}"
        if "건설본부" in n:
            return REGION_DAEGU, DAEGU_CONSTRUCTION
        return REGION_DAEGU, DAEGU_HQ
    return "기타", name


def is_target_agency(name: str) -> bool:
    """대구·경북·경기·부산지방국토관리청 및 그 산하 기관 여부."""
    return classify_agency(name)[0] != "기타"


def passes_pq_threshold(presumed_price: int | None, budget: int | None) -> bool:
    if presumed_price:
        return presumed_price >= PQ_PRESUMED_PRICE_MIN
    if budget:
        return budget >= PQ_BUDGET_MIN
    return False


def vat_incl_amount(item: dict, presumed_price: int | None) -> int | None:
    """배정예산 → 기초금액 → 추정가격×1.1(환산) 순으로 부가세 포함 금액 결정."""
    amt = _to_int(_first(item, VAT_INCL_AMOUNT_KEYS))
    if amt:
        return amt
    return round(presumed_price * 1.1) if presumed_price else None


def _contact_fields(item: dict) -> tuple[str, str]:
    """발주청담당 3줄 생성. 임의 이름은 절대 만들지 않음.

    응답의 담당자는 '공고기관' 담당자(입찰공고: ntceInsttOfclNm, 사전규격: ofclNm)이므로
    공고기관과 수요기관이 같을 때만 '담당:' 줄에 실제 이름·전화번호를 넣음.
    (조달청 대행 공고 등 기관이 다르면 발주청 담당이 아니므로 기본 3줄 유지)
    """
    name, tel = _first(item, OFCL_NAME_KEYS), _first(item, OFCL_TEL_KEYS)
    ref = " / ".join(x for x in (name, tel) if x)
    notice_org = _normalize(_first(item, ["ntceInsttNm", "orderInsttNm"]))
    demand_org = _normalize(_demand_agency(item))
    if name and notice_org and notice_org == demand_org:
        return f"과장:\n팀장:\n담당: {name}" + (f" ({tel})" if tel else ""), ref
    return DEFAULT_CONTACT, ref


def bid_detail_url(item: dict) -> str:
    """입찰공고 원문 링크: 응답의 bidNtceDtlUrl(입찰공고상세URL) 최우선, 비어 있으면 공고번호·차수로 조합."""
    url = _first(item, BID_URL_KEYS)
    if url:
        return url
    no, ord_ = item.get("bidNtceNo", ""), item.get("bidNtceOrd", "") or "000"
    if not no or is_mock_notice(no):
        return G2B_MAIN_URL
    return BID_DETAIL_URL_TEMPLATE.format(no=no, ord=ord_)


def prespec_detail_url(item: dict) -> str:
    """사전규격 원문 링크: 응답의 상세 URL 필드 → 등록번호 조합 URL(설정 시) → 나라장터 메인."""
    url = _first(item, PRESPEC_URL_KEYS)
    if url:
        return url
    no = item.get("bfSpecRgstNo", "")
    if not no or is_mock_notice(no):      # 더미 번호는 실제 공고가 없으므로 메인으로
        return G2B_MAIN_URL
    return PRESPEC_DETAIL_URL_TEMPLATE.format(no=no)


def _demand_agency(item: dict) -> str:
    return _first(item, ["dminsttNm", "rlDminsttNm", "ntceInsttNm", "orderInsttNm"])


# ──────────────────────────────────────────────────────────────
# 클라이언트
# ──────────────────────────────────────────────────────────────
class NaraApiClient:
    """나라장터 Open API 수집 클라이언트 (실제 API만 호출, 예시 데이터 없음)."""

    def __init__(self, service_key: str | None = None, timeout: int = 30):
        key, self.key_source = resolve_service_key(service_key)
        key = key.strip().strip("'\"").strip()
        # Encoding 키(%2B 등 포함)를 넣은 경우 requests가 한 번 더 인코딩하지 않도록 디코딩
        self.service_key = unquote(key) if "%" in key else key
        self.timeout = timeout
        self.session = requests.Session()

    def is_configured(self) -> bool:
        return bool(self.service_key)

    def check_services(self) -> list[tuple[str, bool, str]]:
        """3개 서비스에 1건씩 시험 호출 → [(서비스명, 성공 여부, 안내)]. 연결 점검용."""
        end = datetime.now().replace(second=0, microsecond=0)
        start = end - timedelta(hours=23)
        out = []
        for kind in CHECK_SERVICES:
            params = {"inqryDiv": "1", "numOfRows": 1, "pageNo": 1,
                      "inqryBgnDt": start.strftime(API_DT_FMT), "inqryEndDt": end.strftime(API_DT_FMT)}
            try:
                body = self._get(kind, params)
                out.append((SERVICE_NAMES[kind], True, f"정상 (최근 23시간 {body.get('totalCount', 0)}건)"))
            except NaraApiError as e:
                out.append((SERVICE_NAMES[kind], False, str(e)))
        return out

    # ── 공개 함수 ────────────────────────────────────────────
    def collect(self, ref: datetime | None = None) -> list[ProjectRecord]:
        """3개 서비스를 조회·필터·병합한 최종 목록."""
        now = ref or datetime.now()
        start, end = query_window(now)
        log.info("수집 기간 %s ~ %s", start, end)

        bids = self.fetch_bid_notices(start, end, now)
        prespecs = self.fetch_pre_specs(start, end)
        awards = self.fetch_awards(start, end)

        records: dict[str, ProjectRecord] = {r.record_key: r for r in bids}

        # 사전규격: 연결된 입찰공고가 있으면 공고 레코드에 번호만 붙이고, 없으면 별도 행
        #   연결 근거 ① 사전규격 응답의 입찰공고번호 목록  ② 입찰공고 응답의 사전규격등록번호(bfSpecRgstNo)
        by_spec = {r.pre_spec_no: r.record_key for r in bids if r.pre_spec_no}
        for p in prespecs:
            linked = [n for n in p.raw.get("_linked_bid_nos", []) if n in records]
            if not linked and p.pre_spec_no in by_spec:
                linked = [by_spec[p.pre_spec_no]]
            if linked:
                records[linked[0]].pre_spec_no = p.pre_spec_no
            else:
                records[p.record_key] = p

        # 낙찰: 기존 공고 레코드의 단계·낙찰정보 갱신, 없으면 공고 원문을 찾아 새 행
        for a in awards:
            bid_no = a["bidNtceNo"]
            rec = records.get(bid_no)
            if rec is None:
                rec = self._lookup_bid_notice(bid_no, now)
                if rec is None:
                    continue
                records[bid_no] = rec
            rec.stage = STAGE_AWARD
            rec.winner = a.get("bidwinnrNm", "")
            rec.award_amount = _to_int(a.get("sucsfbidAmt"))
            rec.opening_dt = _fmt_dt(a.get("rlOpengDt")) or rec.opening_dt

        return sorted(records.values(), key=lambda r: (r.order_date, r.title), reverse=True)

    def fetch_bid_notices(self, start: datetime, end: datetime, now: datetime | None = None) -> list[ProjectRecord]:
        """입찰공고(용역) 게시·변경 건 → 필터 통과분만 ProjectRecord로."""
        now = now or datetime.now()
        items = self._fetch_all("bid", start, end, INQRY_DIV["bid"]["registered"])
        items += self._fetch_all("bid", start, end, INQRY_DIV["bid"]["changed"])
        self.last_bid_items = items      # 낙찰하한율·업무구분 누적(notice_meta)용 원본

        latest: dict[str, dict] = {}   # 같은 공고번호는 최종 차수만
        for it in items:
            no = it.get("bidNtceNo", "")
            if no and (no not in latest or it.get("bidNtceOrd", "") >= latest[no].get("bidNtceOrd", "")):
                latest[no] = it
        return [r for it in latest.values() if (r := self._bid_to_record(it, now))]

    def fetch_pre_specs(self, start: datetime, end: datetime) -> list[ProjectRecord]:
        """사전규격(용역) 공개·변경 건 → 필터 통과분만 ProjectRecord로."""
        items = self._fetch_all("prespec", start, end, INQRY_DIV["prespec"]["registered"])
        items += self._fetch_all("prespec", start, end, INQRY_DIV["prespec"]["changed"])

        out: dict[str, ProjectRecord] = {}
        for it in items:
            # 사전규격(용역) 응답의 업무구분: '기술용역' / '일반용역' 등 → 기술용역(엔지니어링)만
            if it.get("bsnsDivNm") and it["bsnsDivNm"] != "기술용역":
                continue
            title = it.get("prdctClsfcNoNm", "")
            agency = _demand_agency(it)
            kw = match_title_keyword(title)
            budget = _to_int(it.get("asignBdgtAmt"))
            if not (kw and is_target_agency(agency) and passes_pq_threshold(None, budget)):
                continue
            spec_no = it.get("bfSpecRgstNo", "")
            contact, ref = _contact_fields(it)
            raw = dict(it)
            raw["_linked_bid_nos"] = [n.strip().split("-")[0] for n in str(it.get("bidNtceNoList") or "").split(",") if n.strip()]
            out[spec_no] = ProjectRecord(
                record_key=f"PRE-{spec_no}",
                source="사전규격",
                demand_agency=agency,
                title=title,
                amount_vat_incl=budget,
                presumed_price=None,
                notice_no="",
                pre_spec_no=spec_no,
                stage=STAGE_PRESPEC,
                order_date=_fmt_date(it.get("rcptDt") or it.get("rgstDt")),
                opening_dt="",
                department=_first(it, DEPT_KEYS),
                agency_contact=contact,
                contact_ref=ref,
                matched_keyword=kw,
                detail_url=prespec_detail_url(it),
                raw=raw,
            )
        return list(out.values())

    def fetch_awards(self, start: datetime, end: datetime) -> list[dict]:
        """낙찰(용역) 등록 건 중 수요기관·키워드 조건을 만족하는 원본 목록.

        낙찰 응답에는 추정가격이 없어 금액 필터는 연결된 입찰공고 기준으로 collect()에서 처리.
        """
        items = self._fetch_all("award", start, end, INQRY_DIV["award"]["registered"])
        return [
            it for it in items
            if it.get("bidNtceNo") and is_target_agency(_demand_agency(it)) and match_title_keyword(it.get("bidNtceNm", ""))
        ]

    def fetch_bid_results(self, start: datetime, end: datetime, progress=None) -> list[dict]:
        """개찰결과(대상 권역 수요기관) + 예비가격 상세(예정가격·기초금액)를 하루 단위로 수집.

        반환: bid_results 테이블 행(dict) 목록. 사정률 = 예정가격 / 기초금액 × 100.
        progress(i, n, msg): 진행 상황 콜백 (선택).
        예가상세는 하루 약 9천 행(공고당 15행)이라, 대상 개찰이 있는 날만 조회해 호출 수를 줄임.
        """
        days = [start.date() + timedelta(days=i) for i in range((end.date() - start.date()).days + 1)]
        out: dict[tuple, dict] = {}
        pending: dict[tuple, dict] = {}     # 예가상세가 다음 날 등록되는 경우를 위해 이월
        for i, d in enumerate(days, 1):
            ds = max(datetime.combine(d, time(0, 0)), start)
            de = min(datetime.combine(d, time(23, 59)), end)
            if progress:
                progress(i, len(days), f"{d:%Y-%m-%d} 개찰결과 조회")
            for o in self._fetch_all("openg", ds, de, INQRY_DIV["openg"]["registered"]):
                agency = _demand_agency(o)
                region, unit = classify_agency(agency)
                if region == "기타" or o.get("progrsDivCdNm") != "개찰완료":
                    continue
                key = (o.get("bidNtceNo", ""), o.get("bidNtceOrd", ""), o.get("bidClsfcNo", ""), o.get("rbidNo", ""))
                corp = (o.get("opengCorpInfo") or "").split("^")
                pending[key] = {
                    "공고번호": key[0], "공고차수": key[1], "분류번호": key[2], "재입찰번호": key[3],
                    "사업명": o.get("bidNtceNm", ""), "발주처": agency, "권역": region, "세부기관": unit,
                    "개찰일시": _fmt_dt(o.get("opengDt")), "참가업체수": _to_int(o.get("prtcptCnum")),
                    "1순위업체": corp[0] if corp and corp[0] else "",
                    "1순위투찰금액": _to_int(corp[3]) if len(corp) > 3 else None,
                    "1순위투찰률": _to_float(corp[4]) if len(corp) > 4 else None,
                    "기초금액": None, "예정가격": None, "예가개수": None, "사정률": None,
                }
            if not pending:
                continue
            if progress:
                progress(i, len(days), f"{d:%Y-%m-%d} 예비가격 상세 조회 (대상 {len(pending)}건)")
            seen = set()
            for p in self._fetch_all("prepar", ds, de, INQRY_DIV["prepar"]["registered"]):
                key = (p.get("bidNtceNo", ""), p.get("bidNtceOrd", ""), p.get("bidClsfcNo", ""), p.get("rbidNo", ""))
                row = pending.get(key)
                if row is None or key in seen:
                    continue
                seen.add(key)
                bss, pln = _to_int(p.get("bssamt")), _to_int(p.get("plnprc"))
                row.update({"기초금액": bss, "예정가격": pln, "예가개수": _to_int(p.get("totRsrvtnPrceNum")),
                            "사정률": round(pln / bss * 100, 4) if bss and pln else None})
            for key in seen:
                out[key] = pending.pop(key)
            # 예가상세가 이틀 넘게 안 붙는 건(협상계약 등 단일 예가)은 사정률 없이 저장
            for key in [k for k, v in pending.items() if v.get("_age", 0) >= 1]:
                out[key] = pending.pop(key)
            for v in pending.values():
                v["_age"] = v.get("_age", 0) + 1
        out.update(pending)
        for v in out.values():
            v.pop("_age", None)
        return list(out.values())

    # ── 변환 ─────────────────────────────────────────────────
    def _bid_to_record(self, it: dict, now: datetime) -> ProjectRecord | None:
        srvce = it.get("srvceDivNm", "")
        if srvce and srvce != "기술용역":
            return None
        title = it.get("bidNtceNm", "")
        agency = _demand_agency(it)
        kw = match_title_keyword(title)
        presumed = _to_int(it.get("presmptPrce"))
        budget = _to_int(it.get("asignBdgtAmt"))
        if not (kw and is_target_agency(agency) and passes_pq_threshold(presumed, budget)):
            return None
        contact, ref = _contact_fields(it)
        no, ord_ = it.get("bidNtceNo", ""), it.get("bidNtceOrd", "")
        return ProjectRecord(
            record_key=no,
            source="입찰공고",
            demand_agency=agency,
            title=title,
            amount_vat_incl=vat_incl_amount(it, presumed),
            presumed_price=presumed,
            notice_no=f"{no}-{ord_}" if ord_ else no,
            # 입찰공고 응답의 사전규격등록번호 → 사전규격 행과 같은 사업으로 연결
            pre_spec_no=str(it.get("bfSpecRgstNo") or "").split(",")[0].strip(),
            stage=self._bid_stage(it, now),
            order_date=_fmt_date(it.get("bidNtceDt")),
            opening_dt=_fmt_dt(it.get("opengDt")),
            department=_first(it, DEPT_KEYS),
            agency_contact=contact,
            contact_ref=ref,
            matched_keyword=kw,
            detail_url=bid_detail_url(it),
            pq_deadline=_fmt_dt(_first(it, PQ_DEADLINE_KEYS)),
            bid_begin=_fmt_dt(it.get("bidBeginDt")),
            bid_close=_fmt_dt(it.get("bidClseDt")),
            bid_ord=ord_,
            notice_kind=it.get("ntceKindNm", ""),
            raw=dict(it),
        )

    @staticmethod
    def _bid_stage(it: dict, now: datetime) -> str:
        """입찰공고 일정과 조회 시점을 비교해 발주단계 결정."""
        if "취소" in (it.get("ntceKindNm") or ""):
            return STAGE_CANCEL
        return stage_from_schedule(_first(it, PQ_DEADLINE_KEYS), it.get("bidBeginDt"), it.get("bidClseDt"),
                                   it.get("opengDt"), now)

    def _lookup_bid_notice(self, bid_no: str, now: datetime) -> ProjectRecord | None:
        """입찰공고번호로 원 공고를 조회해 필터 적용 (조회 기간 밖에 게시된 공고의 낙찰 대응)."""
        try:
            items = self._fetch_all("bid", None, None, INQRY_DIV["bid"]["by_no"], {"bidNtceNo": bid_no})
        except NaraApiError as e:
            log.warning("공고번호 %s 조회 실패: %s", bid_no, e)
            return None
        if not items:
            return None
        latest = max(items, key=lambda x: x.get("bidNtceOrd", ""))
        return self._bid_to_record(latest, now)

    # ── HTTP ─────────────────────────────────────────────────
    def _fetch_all(self, kind: str, start: datetime | None, end: datetime | None,
                   inqry_div: str, extra: dict | None = None) -> list[dict]:
        """기간 조회. 서비스가 기간 초과(07)로 거부하면 하루 단위로 나눠 다시 조회."""
        try:
            return self._fetch_range(kind, start, end, inqry_div, extra)
        except NaraApiError as e:
            if e.code != RANGE_ERROR_CODE or not (start and end) or end - start <= timedelta(days=1):
                raise
        log.info("%s: 조회기간 초과 → 하루 단위로 분할 조회", SERVICE_NAMES[kind])
        items, s = [], start
        while s <= end:
            e_ = min(datetime.combine(s.date(), time(23, 59)), end)
            items += self._fetch_range(kind, s, e_, inqry_div, extra)
            s = datetime.combine(s.date() + timedelta(days=1), time(0, 0))
        return items

    def _fetch_range(self, kind: str, start: datetime | None, end: datetime | None,
                     inqry_div: str, extra: dict | None = None) -> list[dict]:
        params = {"inqryDiv": inqry_div, "numOfRows": PAGE_SIZE, **(extra or {})}
        if start and end:
            params["inqryBgnDt"] = start.strftime(API_DT_FMT)
            params["inqryEndDt"] = end.strftime(API_DT_FMT)
        def page_items(page: int) -> tuple[list[dict], int]:
            body = self._get(kind, {**params, "pageNo": page})
            batch = body.get("items") or []
            if isinstance(batch, dict):          # {"item": [...]} 또는 {"item": {...}}
                batch = batch.get("item") or []
            if isinstance(batch, dict):
                batch = [batch]
            return batch, int(body.get("totalCount") or 0)

        items, total = page_items(1)
        pages = -(-total // PAGE_SIZE)
        if not items or pages <= 1:
            return items
        # 나머지 페이지는 동시에 조회 (예비가격 상세는 하루 약 10페이지 × 4초 → 병렬로 단축). 순서는 페이지 순 유지
        with ThreadPoolExecutor(max_workers=PARALLEL_PAGES) as ex:
            for batch, _ in ex.map(page_items, range(2, pages + 1)):
                items.extend(batch)
        return items

    def _get(self, kind: str, params: dict) -> dict:
        """API 1회 호출 → response.body 반환. 초당 요청 제한(23)은 잠시 쉬었다가 다시 시도."""
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            try:
                data = self._http_get(kind, params)
                break
            except NaraApiError as e:
                if e.code != RATE_LIMIT_CODE or attempt == RATE_LIMIT_RETRIES:
                    raise
                _time.sleep(1.0 * (attempt + 1) + random.random() * 0.5)

        svc = SERVICE_NAMES.get(kind, kind)
        # 정상: {"response": {...}} / 조달청 오류: {"nkoneps.com.response.ResponseError": {"header": ...}}
        response = data.get("response")
        if response is None:
            response = next((v for v in data.values() if isinstance(v, dict) and "header" in v), {})
        header = response.get("header") or {}
        code = str(header.get("resultCode") or "")
        if code != "00":
            if not code:
                raise NaraApiError(f"[{svc}] 응답 형식을 알 수 없습니다: {str(data)[:200]}")
            raise NaraApiError(f"[{svc}] 오류 {code}: {header.get('resultMsg')}", code)
        return response.get("body") or {}

    def _http_get(self, kind: str, params: dict) -> dict:
        svc = SERVICE_NAMES.get(kind, kind)
        if not self.service_key:
            raise NaraApiError("인증키가 없습니다. 사이드바에 입력하거나, Streamlit Secrets 또는 .env의 "
                              "DATA_GO_KR_SERVICE_KEY에 설정하세요.")
        with _THROTTLE_LOCK:                     # 요청 시작 간격 유지 (여러 스레드 공통)
            global _last_request_at
            wait = _last_request_at + MIN_REQUEST_INTERVAL - _time.monotonic()
            if wait > 0:
                _time.sleep(wait)
            _last_request_at = _time.monotonic()
        try:
            resp = self.session.get(
                ENDPOINTS[kind],
                params={"serviceKey": self.service_key, "type": "json", **params},
                timeout=self.timeout,
            )
        except requests.RequestException as e:   # 오류 문구에 요청 URL(인증키 포함)이 들어갈 수 있어 가림
            raise NaraApiError(f"[{svc}] 네트워크 오류: {str(e).replace(self.service_key, '***')}") from e
        text = resp.text.strip()
        # 공공데이터포털 게이트웨이 인증 오류: XML 또는 {"OpenAPI_ServiceResponse": {"cmmMsgHeader": ...}}
        m = re.search(r"returnReasonCode\W+(\d+)", text)
        if m or "OpenAPI_ServiceResponse" in text:
            code = m.group(1) if m else ""
            msg = re.search(r"returnAuthMsg\W+([^\"<]+)", text)
            hint = AUTH_ERROR_HINTS.get(code, "").format(svc=svc)
            raise NaraApiError(f"[{svc}] 인증 오류 {code} {msg.group(1).strip() if msg else ''}. {hint}".strip(), code)
        if text.startswith("<"):
            msg = re.search(r"<(?:errMsg|resultMsg)>(.*?)<", text)
            raise NaraApiError(f"[{svc}] API 오류(HTTP {resp.status_code}): {msg.group(1) if msg else text[:200]}")
        if resp.status_code != 200:
            raise NaraApiError(f"[{svc}] HTTP {resp.status_code}: {text[:200]}")
        try:
            return resp.json()
        except ValueError as e:
            raise NaraApiError(f"[{svc}] JSON이 아닌 응답: {text[:200]}") from e


if __name__ == "__main__":
    # 빠른 확인용:  python api_client.py   (.env 인증키로 실제 API 수집)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for r in NaraApiClient().collect():
        print(f"[{r.stage:6}] {r.demand_agency} | {r.title} | {r.amount_mil}백만원 | "
              f"{r.notice_no or r.pre_spec_no} {('+' + r.pre_spec_no) if r.notice_no and r.pre_spec_no else ''} | {r.order_date}")
