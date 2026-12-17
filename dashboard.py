"""발주·수주 시뮬레이션 대시보드 탭 (plotly).

  ① 광역 권역별 발주액 점유율
     하위 시·군·구, 사업소, 산하기관, 국토관리사무소를 합산해 경기도 / 경상북도 / 대구광역시 / 국토교통부 부산청
     4개 광역 단위로 총 발주액과 건수를 막대그래프·도넛 차트로 비교합니다.
  ② 발주처별 복수예가(예정가격 사정률) 누적 분석 + 정규분포 기반 투찰률 시뮬레이터
     bid_results(개찰결과 누적)의 사정률 = 예정가격 / 기초금액 × 100
     → 기술용역 개찰결과만 사용 (일반용역·업무구분 미확인 제외)
     → 전체 / PQ 대상(추정가격 2.3억 원 이상) / PQ 비대상(2.3억 원 미만) 선택·비교
        추정가격 = 원공고 추정가격, 없으면 기초금액(또는 배정예산) ÷ 1.1
     → 평균 μ, 표준편차 σ, 히스토그램 + 정규분포 PDF, 68·90·95% 구간
     → 낙찰하한율 f, 목표 확률 p 입력 시
        하한 통과 조건: 투찰금액 ≥ 예정가격 × f  ⇔  사정률 R ≤ 100·t / f   (t = 투찰금액 / 기초금액 × 100)
        P(하한 통과) = Φ((100·t / f − μ) / σ)   →   목표 확률 p 의 투찰률 t_p = f · (μ + z_p·σ) / 100
        통계적 최적 투찰률(예상 낙찰하한선) t* = f · μ / 100  (p = 50%)

복수예가 방식은 15개 예비가격 중 4개를 추첨해 평균하므로, 중심극한정리에 따라 사정률이
정규분포에 가깝다고 보고 분석합니다. 금액은 부가세 포함 기준입니다.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from statistics import NormalDist

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import database as db
import pipeline
from api_client import REGIONS, NaraApiError, classify_agency

# 권역 색: 고정 순서의 범주 팔레트 (필터로 권역 수가 바뀌어도 색이 바뀌지 않음)
REGION_COLORS = {"대구": "#257de0", "경북": "#f47230", "경기": "#00b894", "부산국토청": "#f2a600", "기타": "#8c8c8c"}
# 광역 단위 표기 (요청 순서)
SHARE_ORDER = ["경기", "경북", "대구", "부산국토청"]
REGION_FULL = {"경기": "경기도", "경북": "경상북도", "대구": "대구광역시", "부산국토청": "국토교통부 부산청"}
# 정규분포 분석 색: 한 색상(파랑)의 밝기 단계
HIST_COLOR = "#84b9f3"
PDF_COLOR = "#0f4a96"
BAND_COLORS = {95: "rgba(37,125,224,0.08)", 90: "rgba(37,125,224,0.14)", 68: "rgba(37,125,224,0.22)"}
MARK_COLOR = "#DC2626"
CONFIDENCE = [68, 90, 95]
RATE_RANGE = db.RATE_VALID_RANGE    # 사정률 이상치 제외 범위 (입력 오류 등)
MIN_SAMPLES = 5
CHART_CONFIG = {"displayModeBar": False}
N = NormalDist()


def _mil(won: pd.Series) -> pd.Series:
    return pd.to_numeric(won, errors="coerce").fillna(0) / 1_000_000


def _layout(fig: go.Figure, height: int) -> go.Figure:
    fig.update_layout(height=height, margin=dict(l=10, r=10, t=10, b=10), font=dict(size=13),
                      plot_bgcolor="rgba(0,0,0,0)")
    return fig


def _z(conf: int) -> float:
    """양측 신뢰구간 conf% 의 z 값 (68 → 0.994, 90 → 1.645, 95 → 1.960)."""
    return N.inv_cdf(0.5 + conf / 200)


# ──────────────────────────────────────────────────────────────
# ① 광역 권역별 발주액 점유율
# ──────────────────────────────────────────────────────────────
def region_share(df: pd.DataFrame) -> pd.DataFrame:
    d = df.assign(_r=df["발주처"].fillna("").map(lambda a: classify_agency(a)[0]),
                  _mil=_mil(df["부가세포함금액"]))
    agg = (d[d["_r"].isin(SHARE_ORDER)].groupby("_r")
           .agg(건수=("id", "size"), 발주액=("_mil", "sum"))
           .reindex(SHARE_ORDER, fill_value=0))
    agg["광역"] = [REGION_FULL[r] for r in agg.index]
    agg["발주액비중"] = agg["발주액"] / agg["발주액"].sum() * 100 if agg["발주액"].sum() else 0.0
    agg["건수비중"] = agg["건수"] / agg["건수"].sum() * 100 if agg["건수"].sum() else 0.0
    return agg


def _donut(agg: pd.DataFrame, measure: str, unit: str, center: str) -> go.Figure:
    shown = agg[agg[measure] > 0]
    fig = go.Figure(go.Pie(
        labels=shown["광역"], values=shown[measure], hole=0.5, sort=False, direction="clockwise",
        marker=dict(colors=[REGION_COLORS[r] for r in shown.index], line=dict(color="white", width=2)),
        textinfo="percent", textposition="inside", insidetextorientation="horizontal",
        texttemplate="%{percent:.1%}", textfont=dict(color="white", size=13),
        hovertemplate=f"<b>%{{label}}</b><br>%{{value:,.0f}}{unit} (%{{percent:.1%}})<extra></extra>",
    ))
    fig.update_layout(showlegend=True, legend=dict(orientation="h", y=-0.08, x=0.5, xanchor="center"),
                      annotations=[dict(text=center, showarrow=False, font=dict(size=14))])
    return _layout(fig, 320)


def render_region_share(df: pd.DataFrame) -> None:
    st.markdown("#### ① 광역 권역별 발주액 점유율")
    st.caption("시·군·구, 건설본부·사업소, 산하 공기업, 국토관리사무소를 상위 광역 단위로 합산했습니다. "
               "대상: 현재 목록(사이드바 필터 적용, 진행 중 누적 사업). 금액은 부가세 포함 예산(백만원)입니다.")
    if df.empty:
        st.info("표시할 사업이 없습니다.")
        return
    agg = region_share(df)
    total_amt, total_cnt = agg["발주액"].sum(), int(agg["건수"].sum())

    k = st.columns(4)
    for col, r in zip(k, SHARE_ORDER):
        col.metric(REGION_FULL[r], f"{agg.at[r, '발주액']:,.0f}백만원",
                   f"{int(agg.at[r, '건수'])}건 · 점유율 {agg.at[r, '발주액비중']:.1f}%", delta_color="off",
                   delta_arrow="off", border=True)

    c1, c2, c3 = st.columns([1.5, 1, 1])
    with c1:
        st.markdown("**총 발주액 (백만원)**")
        fig = go.Figure(go.Bar(
            y=agg["광역"], x=agg["발주액"], orientation="h", width=0.55,
            marker=dict(color=[REGION_COLORS[r] for r in agg.index], cornerradius=4),
            text=[f"{v:,.0f} · {int(n)}건" for v, n in zip(agg["발주액"], agg["건수"])],
            textposition="outside", cliponaxis=False,
            customdata=agg[["건수", "발주액비중", "건수비중"]].to_numpy(),
            hovertemplate="<b>%{y}</b><br>발주액 %{x:,.0f}백만원 (%{customdata[1]:.1f}%)"
                          "<br>%{customdata[0]:,.0f}건 (%{customdata[2]:.1f}%)<extra></extra>",
        ))
        fig.update_yaxes(autorange="reversed", showgrid=False)
        fig.update_xaxes(range=[0, max(agg["발주액"].max(), 1) * 1.45], showgrid=True,
                         gridcolor="rgba(128,128,128,0.15)", tickformat=",")
        st.plotly_chart(_layout(fig, 300), config=CHART_CONFIG, key="share_bar",
                        alt="광역 권역별 총 발주액 가로 막대그래프")
    with c2:
        st.markdown("**발주액 점유율**")
        st.plotly_chart(_donut(agg, "발주액", "백만원", f"{total_amt:,.0f}<br>백만원"), config=CHART_CONFIG,
                        key="share_amt", alt="광역 권역별 발주액 점유율 도넛 차트")
    with c3:
        st.markdown("**건수 점유율**")
        st.plotly_chart(_donut(agg, "건수", "건", f"{total_cnt}건"), config=CHART_CONFIG,
                        key="share_cnt", alt="광역 권역별 발주 건수 점유율 도넛 차트")

    with st.expander("표로 보기"):
        st.dataframe(
            agg[["광역", "건수", "건수비중", "발주액", "발주액비중"]].reset_index(drop=True),
            hide_index=True, width="stretch",
            column_config={
                "건수비중": st.column_config.NumberColumn("건수 점유율(%)", format="%.1f"),
                "발주액": st.column_config.NumberColumn("발주액(백만원)", format="localized"),
                "발주액비중": st.column_config.NumberColumn("발주액 점유율(%)", format="%.1f"),
            },
        )


# ──────────────────────────────────────────────────────────────
# ② 복수예가 사정률 분석 · 투찰률 시뮬레이터
# ──────────────────────────────────────────────────────────────
def render_bulk_collect(client_factory) -> None:
    """초기 분석용 과거 개찰 데이터 일괄 수집."""
    with st.expander(":material/cloud_download: 과거 개찰결과 일괄 수집 (초기 분석용)", expanded=False):
        st.caption("4개 권역 수요기관의 용역 개찰결과(개찰완료)와 복수예비가격 상세(예정가격·기초금액)를 하루 단위로 "
                   "조회해 누적합니다. 하루치에 약 10~12회 호출·10~15초가 걸려 1개월이면 약 300회·5~7분입니다. "
                   "개발계정은 서비스별 일일 호출 한도(약 1,000회)가 있으니 한 번에 1개월 이내로 나눠 수집하세요. "
                   "이미 쌓인 공고는 갱신만 하므로 기간이 겹쳐도 중복되지 않습니다.")
        today = date.today()
        c1, c2, c3 = st.columns([1, 1, 1], vertical_alignment="bottom")
        start = c1.date_input("시작일", today - timedelta(days=30), max_value=today - timedelta(days=1), key="bulk_start")
        end = c2.date_input("종료일", today - timedelta(days=1), max_value=today - timedelta(days=1), key="bulk_end")
        go_ = c3.button("일괄 수집 시작", type="primary", width="stretch", icon=":material/play_arrow:")
        if not go_:
            return
        if start > end:
            st.error("시작일이 종료일보다 늦습니다.")
            return
        bar = st.progress(0.0, text="준비 중…")

        def progress(i, n, msg):
            bar.progress(min(i / max(n, 1), 1.0), text=msg)

        try:
            stats = pipeline.collect_bid_results(
                client_factory(), datetime.combine(start, time(0, 0)), datetime.combine(end, time(23, 59)), progress,
                floor_limit=pipeline.FLOOR_LOOKUP_LIMIT_BULK)
        except NaraApiError as e:
            bar.empty()
            st.error(f"수집 실패: {e}")
            return
        bar.progress(1.0, text="완료")
        st.success(f"개찰결과 {stats['fetched']}건 (신규 {stats['inserted']} · 갱신 {stats['updated']}), "
                   f"사정률 산출 {stats['with_rate']}건, 낙찰하한율 보충 {stats.get('floor_filled', 0)}건")


def _target_options(br: pd.DataFrame, by: str) -> dict[str, str]:
    """선택 목록 {값: 표시}. 표본 많은 순."""
    if by == "광역 권역":
        counts = br["권역"].value_counts()
        return {r: f"{REGION_FULL.get(r, r)} ({counts.get(r, 0)}건)" for r in SHARE_ORDER if counts.get(r, 0)}
    counts = br["발주처"].value_counts()
    return {a: f"{a} ({c}건)" for a, c in counts.items()}


def _distribution_chart(rates: pd.Series, mu: float, sigma: float, mark: float | None) -> go.Figure:
    lo = min(rates.min(), mu - 3.2 * sigma)
    hi = max(rates.max(), mu + 3.2 * sigma)
    fig = go.Figure()
    for conf in sorted(CONFIDENCE, reverse=True):      # 넓은 구간부터 깔기
        z = _z(conf)
        fig.add_vrect(x0=mu - z * sigma, x1=mu + z * sigma, fillcolor=BAND_COLORS[conf], line_width=0, layer="below")
        fig.add_annotation(x=mu + z * sigma, y={95: 1.0, 90: 0.94, 68: 0.88}[conf], yref="paper",
                           text=f"{conf}%", showarrow=False, xanchor="right", yanchor="top",
                           font=dict(size=11, color="#555"))
    bin_w = max(sigma / 3, 0.05)
    fig.add_trace(go.Histogram(
        x=rates, histnorm="probability density", xbins=dict(start=lo, end=hi, size=bin_w),
        marker=dict(color=HIST_COLOR, line=dict(color="white", width=1)), name="실측 사정률",
        hovertemplate="사정률 %{x:.2f}%<br>밀도 %{y:.3f}<extra></extra>",
    ))
    xs = np.linspace(lo, hi, 300)
    ys = [NormalDist(mu, sigma).pdf(x) for x in xs]
    fig.add_trace(go.Scatter(x=xs, y=ys, mode="lines", line=dict(color=PDF_COLOR, width=2),
                             name=f"정규분포 N({mu:.3f}, {sigma:.3f}²)",
                             hovertemplate="사정률 %{x:.3f}%<br>PDF %{y:.3f}<extra></extra>"))
    fig.add_vline(x=mu, line=dict(color=PDF_COLOR, width=1, dash="dot"))
    if mark is not None:
        fig.add_vline(x=mark, line=dict(color=MARK_COLOR, width=2, dash="dash"))
        fig.add_annotation(x=mark, y=0.72, yref="paper", text=f"통과 한계 {mark:.3f}%", showarrow=False,
                           xanchor="left", font=dict(size=11, color=MARK_COLOR), bgcolor="rgba(255,255,255,0.8)")
    fig.update_xaxes(title="예가 사정률 (예정가격 / 기초금액, %)", ticksuffix="%", showgrid=False)
    fig.update_yaxes(title="확률밀도", showgrid=True, gridcolor="rgba(128,128,128,0.15)")
    fig.update_layout(legend=dict(orientation="h", y=1.12, x=0), bargap=0.02)
    return _layout(fig, 380)


def _pass_curve(mu: float, sigma: float, floor: float, mark_t: float) -> go.Figure:
    """투찰률(기초금액 대비) → 낙찰하한 통과 확률 곡선."""
    ts = np.linspace(floor * (mu - 3 * sigma) / 100, floor * (mu + 3 * sigma) / 100, 200)
    ps = [NormalDist(mu, sigma).cdf(100 * t / floor) * 100 for t in ts]
    fig = go.Figure(go.Scatter(x=ts, y=ps, mode="lines", line=dict(color=PDF_COLOR, width=2),
                               hovertemplate="투찰률 %{x:.3f}%<br>하한 통과 확률 %{y:.1f}%<extra></extra>"))
    p_mark = NormalDist(mu, sigma).cdf(100 * mark_t / floor) * 100
    fig.add_trace(go.Scatter(x=[mark_t], y=[p_mark], mode="markers",
                             marker=dict(size=11, color=MARK_COLOR, line=dict(color="white", width=2)),
                             hovertemplate="선택 투찰률 %{x:.3f}%<br>통과 확률 %{y:.1f}%<extra></extra>"))
    fig.update_xaxes(title="투찰률 (투찰금액 / 기초금액, %)", ticksuffix="%", showgrid=False)
    fig.update_yaxes(title="낙찰하한 통과 확률", ticksuffix="%", range=[0, 100], showgrid=True,
                     gridcolor="rgba(128,128,128,0.15)")
    fig.update_layout(showlegend=False)
    return _layout(fig, 300)


def _render_pq_compare(unit_sample: pd.DataFrame, selected: str) -> None:
    """선택한 발주처·권역의 전체 / PQ 대상 / PQ 비대상 사정률 비교 (선택 중인 대상은 ◀ 표시)."""
    rows = []
    for k in db.PQ_FILTERS:
        d = unit_sample if k == db.PQ_ALL else unit_sample[unit_sample["PQ구분"] == k]
        r = d["사정률"].astype(float)
        rows.append({"분석 대상": db.PQ_FILTER_LABELS[k] + (" ◀" if k == selected else ""), "표본 수 n": len(r),
                     "평균 사정률 μ(%)": r.mean() if len(r) else None,
                     "표준편차 σ(%p)": r.std(ddof=1) if len(r) > 1 else None,
                     "최소(%)": r.min() if len(r) else None, "최대(%)": r.max() if len(r) else None})
    with st.expander("PQ 대상·비대상 비교 (선택한 발주처·권역)", expanded=True):
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", column_config={
            "평균 사정률 μ(%)": st.column_config.NumberColumn(format="%.3f"),
            "표준편차 σ(%p)": st.column_config.NumberColumn(format="%.3f"),
            "최소(%)": st.column_config.NumberColumn(format="%.3f"),
            "최대(%)": st.column_config.NumberColumn(format="%.3f"),
        })


def render_rate_simulator(client_factory) -> None:
    st.markdown("#### ② 기술용역 복수예가 사정률 분석 · 정규분포 투찰률 시뮬레이터")
    render_bulk_collect(client_factory)

    br = db.load_bid_results()
    if br.empty:
        st.info("누적된 개찰결과가 없습니다. 사이드바 [데이터 최신화]를 하면 최근 7일 개찰결과가 함께 쌓이고, "
                "위 '과거 개찰결과 일괄 수집'으로 분석용 과거 데이터를 한 번에 모을 수 있습니다.")
        return

    # ── 분석 대상: 기술용역 전용 + PQ 대상 여부 ─────────────
    tech = db.load_rate_samples(db.PQ_ALL)            # 기술용역 · 사정률 정상 범위
    excl = db.rate_sample_exclusions()
    counts = {db.PQ_ALL: len(tech), db.PQ_TARGET: int((tech["PQ구분"] == db.PQ_TARGET).sum()),
              db.PQ_NON: int((tech["PQ구분"] == db.PQ_NON).sum())}
    pq = st.radio("분석 대상 (기술용역)", db.PQ_FILTERS, horizontal=True, key="rs_pq",
                  format_func=lambda k: f"{db.PQ_FILTER_LABELS[k]} · {counts[k]}건",
                  help="PQ 대상 여부는 원공고 추정가격(부가세 제외)으로 판정하고, 추정가격이 없으면 "
                       "기초금액 또는 배정예산을 1.1로 나눈 값이 2.3억 원 이상인지로 자동 분류합니다.")
    rated = tech if pq == db.PQ_ALL else tech[tech["PQ구분"] == pq]
    st.caption(
        f"기술용역 개찰결과 {len(tech):,}건 (발주처 {tech['발주처'].nunique()}곳"
        + (f" · 개찰일 {str(tech['개찰일시'].min())[:10]} ~ {str(tech['개찰일시'].max())[:10]}" if len(tech) else "")
        + f") · 분석 제외: 일반용역 등 {excl['other_kind']:,}건, 업무구분 미확인 {excl['unknown_kind']:,}건"
        + " (미확인 건은 공고 정보가 보충되면 자동 포함)")
    if rated.empty:
        st.info(f"'{db.PQ_FILTER_LABELS[pq]}'에 해당하는 사정률 표본이 아직 없습니다. "
                "과거 개찰결과를 더 수집하거나 다른 분석 대상을 선택하세요.")
        return

    c1, c2 = st.columns([1, 2.2], vertical_alignment="bottom")
    by = c1.radio("분석 단위", ["발주처", "광역 권역"], horizontal=True, key="rs_by")
    options = _target_options(rated, by)
    target = c2.selectbox(f"{by} 선택 (괄호: 사정률 표본 수)", list(options), format_func=options.get, key=f"rs_target_{by}")
    unit_col = "권역" if by == "광역 권역" else "발주처"
    sample = rated[rated[unit_col] == target]
    _render_pq_compare(tech[tech[unit_col] == target], pq)
    rates = sample["사정률"].astype(float)
    if len(rates) < MIN_SAMPLES:
        st.warning(f"표본이 {len(rates)}건뿐이라 분포를 추정하기 어렵습니다 (최소 {MIN_SAMPLES}건). "
                   "광역 권역 단위로 보거나 과거 개찰결과를 더 수집하세요.")
        if rates.empty:
            return
    mu = float(rates.mean())
    sigma = float(rates.std(ddof=1)) if len(rates) > 1 else 0.0
    sigma = max(sigma, 0.01)

    # ── 입력 ─────────────────────────────────────────────
    floors = sample["낙찰하한율"].dropna()
    default_floor = float(floors.median()) if not floors.empty else 87.745
    i1, i2, i3 = st.columns(3)
    floor = i1.number_input("낙찰하한율 (%)", 50.0, 100.0, round(default_floor, 3), step=0.005, format="%.3f",
                            key="rs_floor", help="공고문의 낙찰하한율. 기본값은 선택 표본 공고들의 중앙값입니다.")
    prob = i2.slider("목표 하한 통과 확률 (%)", 5, 99, 50, key="rs_prob",
                     help="투찰금액이 낙찰하한선(예정가격 × 낙찰하한율) 이상이 될 확률. "
                          "높일수록 안전하지만 투찰금액이 커져 순위 경쟁력은 떨어집니다.")
    base_default = int(sample["기초금액"].median()) if sample["기초금액"].notna().any() else 500_000_000
    base = i3.number_input("대상 사업 기초금액 (원, 부가세 포함)", 1_000_000, 100_000_000_000, base_default,
                           step=1_000_000, format="%d", key="rs_base")

    t_opt = floor * mu / 100                                  # 예상 낙찰하한선 (p = 50%)
    t_target = floor * (mu + N.inv_cdf(prob / 100) * sigma) / 100
    mark_rate = 100 * t_target / floor                        # 이 사정률 이하이면 하한 통과

    # ── 통계 요약 ────────────────────────────────────────
    k = st.columns(5)
    k[0].metric("표본 수 n", f"{len(rates)}건")
    k[1].metric("평균 사정률 μ", f"{mu:.3f}%")
    k[2].metric("표준편차 σ", f"{sigma:.3f}%p")
    k[3].metric("통계적 최적 투찰률", f"{t_opt:.3f}%", help="예상 낙찰하한선 = 낙찰하한율 × μ (통과 확률 50%)")
    k[4].metric(f"목표 {prob}% 투찰률", f"{t_target:.3f}%", f"{base * t_target / 100:,.0f}원", delta_color="off",
                delta_arrow="off")

    g1, g2 = st.columns([1.5, 1])
    with g1:
        st.markdown("**사정률 분포 · 정규분포 PDF · 신뢰구간**")
        st.plotly_chart(_distribution_chart(rates, mu, sigma, mark_rate), config=CHART_CONFIG, key="rs_dist",
                        alt=f"{target} 예가 사정률 히스토그램과 정규분포 곡선")
    with g2:
        st.markdown("**투찰률별 낙찰하한 통과 확률**")
        st.plotly_chart(_pass_curve(mu, sigma, floor, t_target), config=CHART_CONFIG, key="rs_curve",
                        alt="투찰률에 따른 낙찰하한 통과 확률 곡선")

    # ── 구간별 투찰률·투찰금액 ───────────────────────────
    rows = [{"구분": "통계적 최적 (μ, 통과 50%)", "사정률 범위(%)": f"{mu:.3f}",
             "투찰률 범위(%)": f"{t_opt:.3f}", "투찰금액 범위(원)": f"{base * t_opt / 100:,.0f}"}]
    for conf in CONFIDENCE:
        z = _z(conf)
        r_lo, r_hi = mu - z * sigma, mu + z * sigma
        t_lo, t_hi = floor * r_lo / 100, floor * r_hi / 100
        rows.append({"구분": f"{conf}% 신뢰구간 (μ ± {z:.3f}σ)", "사정률 범위(%)": f"{r_lo:.3f} ~ {r_hi:.3f}",
                     "투찰률 범위(%)": f"{t_lo:.3f} ~ {t_hi:.3f}",
                     "투찰금액 범위(원)": f"{base * t_lo / 100:,.0f} ~ {base * t_hi / 100:,.0f}"})
    rows.append({"구분": f"목표 통과 확률 {prob}%", "사정률 범위(%)": f"≤ {mark_rate:.3f}",
                 "투찰률 범위(%)": f"{t_target:.3f}", "투찰금액 범위(원)": f"{base * t_target / 100:,.0f}"})
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    first = sample["1순위투찰률"].dropna()
    floors_s = sample.loc[first.index, "낙찰하한율"]
    gap = (first - floors_s).dropna()
    note = (f"과거 1순위 투찰률(예정가격 대비) 평균 {first.mean():.3f}%"
            + (f", 낙찰하한율 대비 평균 +{gap.mean():.3f}%p (n={len(gap)})" if not gap.empty else "")
            if not first.empty else "1순위 투찰률 자료 없음")
    st.caption(f"{note}. 투찰률은 기초금액 대비 비율입니다. 하한 통과 조건: 투찰금액 ≥ 예정가격 × 낙찰하한율 ⇔ "
               "사정률 ≤ 100 × 투찰률 ÷ 낙찰하한율. 정규분포 가정에 따른 통계적 추정치이므로 실제 투찰 시 "
               "적격심사 기준·감액 조건 등 공고문을 반드시 확인하세요.")

    with st.expander(f"표본 개찰결과 {len(sample)}건 보기"):
        st.dataframe(
            sample[["개찰일시", "발주처", "사업명", "PQ구분", "추정가격(산정)", "추정가격근거", "기초금액", "예정가격",
                    "사정률", "낙찰하한율", "1순위투찰률", "참가업체수", "공고번호"]],
            hide_index=True, width="stretch",
            column_config={
                "추정가격(산정)": st.column_config.NumberColumn("추정가격(원, VAT 제외)", format="localized"),
                "기초금액": st.column_config.NumberColumn(format="localized"),
                "예정가격": st.column_config.NumberColumn(format="localized"),
                "사정률": st.column_config.NumberColumn("사정률(%)", format="%.4f"),
                "낙찰하한율": st.column_config.NumberColumn("낙찰하한율(%)", format="%.3f"),
                "1순위투찰률": st.column_config.NumberColumn("1순위투찰률(%)", format="%.3f"),
            },
        )


# ──────────────────────────────────────────────────────────────
def render_dashboard(current: pd.DataFrame, client_factory) -> None:
    render_region_share(current)
    st.divider()
    render_rate_simulator(client_factory)
