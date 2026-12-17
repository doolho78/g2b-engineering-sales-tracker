# 주간 정기 보고서 자동 생성 — 작업 스케줄러 등록 안내

매주 **수요일 오전 9시**에 `weekly_auto_report.bat`이 실행되어, 목요일 임원회의용 보고서를 만듭니다.

## 1. 실행 내용
1. 조달청 API에서 **전일 기준 최근 7일**의 입찰공고, 사전규격, 낙찰, 개찰결과를 수집합니다.
2. DB에 병합합니다.
   - 사전규격과 본공고를 연결합니다.
   - 공고취소와 재공고를 연결합니다.
   - 일정이 지난 사업은 단계를 갱신합니다.
   - 낙찰자결정 사업은 종결 처리합니다.
3. **진행 중인 전체 누적 사업**(종결 제외)을 직전 주간 보고서와 비교한 뒤 Excel(.xlsx)과 PDF로 저장합니다.
   - 이번 주 신규 등록 사업과 변경된 셀(발주단계, 금액, 발주시기, 진행상황 등)은 **붉은색(#DC2626) 굵은 글씨**로 표시합니다.
   - 변동이 없는 셀은 검정 글씨로 둡니다.
4. 이번 보고서를 스냅샷으로 저장해, 다음 주 비교 기준으로 씁니다.

| 항목 | 위치 |
|---|---|
| 보고서 | `output\weekly_reports\YYYY-MM-DD\주간_수주영업현황_YYYYMMDD_HHMMSS.xlsx / .pdf` |
| 실행 로그 | `logs\weekly_auto_report.log` |
| 저장 폴더 변경 | 웹앱 사이드바 → **주간 정기 보고서** → 저장 폴더 |

## 2. 등록 방법 (권장): 더블클릭 한 번
`register_weekly_task.bat`을 더블클릭합니다. 작업 이름은 `KPRP_WeeklySalesReport`입니다.

PowerShell로 직접 등록할 수도 있습니다.

```powershell
schtasks /Create /TN "KPRP_WeeklySalesReport" /TR "\"C:\KPRP_WebApp\sales_manager\weekly_auto_report.bat\"" /SC WEEKLY /D WED /ST 09:00 /F
```

## 3. 수동 등록 (작업 스케줄러 화면)
1. `Win + R`을 누르고 `taskschd.msc`를 실행합니다. 오른쪽에서 **기본 작업 만들기**를 고릅니다.
2. 이름에 `KPRP_WeeklySalesReport`를 입력합니다.
3. 트리거는 **매주**, 시작 시간은 **오전 9:00**, 요일은 **수요일**로 설정합니다.
4. 동작은 **프로그램 시작**으로 고릅니다.
   - 프로그램: `C:\KPRP_WebApp\sales_manager\weekly_auto_report.bat`
   - 시작 위치: `C:\KPRP_WebApp\sales_manager`
5. 마침을 누른 뒤 작업 속성에서 다음 두 가지를 설정하는 것을 권장합니다.
   - 조건: **"컴퓨터의 AC 전원이 켜져 있는 경우에만 작업 시작" 해제**
   - 설정: **"예약된 시작 시간을 놓친 경우 가능한 대로 빨리 작업 시작" 체크** (09:00에 PC가 꺼져 있었을 때 대비)

## 4. 확인과 테스트
- 즉시 실행: `schtasks /Run /TN "KPRP_WeeklySalesReport"`
- 등록 확인: `schtasks /Query /TN "KPRP_WeeklySalesReport" /V /FO LIST`
- 웹앱에서 확인: 사이드바의 **[주간 정기 보고서 즉시 생성 테스트]** 버튼을 누르면 같은 절차를 바로 실행하고, 결과 파일을 내려받을 수 있습니다.
- 수집 없이 보고서만 만들기: `weekly_auto_report.bat --no-collect`
- 등록 해제: `schtasks /Delete /TN "KPRP_WeeklySalesReport" /F`

## 5. 참고
- 인증키는 `.env`의 `DATA_GO_KR_SERVICE_KEY`에서 읽습니다. 인증키는 로그와 화면에 출력하지 않습니다.
- **첫 보고서**는 비교할 기준이 없으므로 모두 검정 글씨로 나옵니다. 두 번째 주부터 변동분이 붉게 표시됩니다.
- 웹앱의 일반 [Excel]/[PDF] 다운로드는 스냅샷을 바꾸지 않습니다. 주간 비교 기준은 주간 보고서를 만들 때만 갱신됩니다.
