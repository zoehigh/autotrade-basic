# NHPlug 12/20 I/O 변경 fixture 출처 (manifest)

> **실측 NH 응답은 한 건도 수집하지 않았습니다.** 이 디렉터리의 어떤 파일도 실제 브로커 응답이 아닙니다.
> 실제 응답의 숫자 표기(문자열/JSON 숫자, 소수 자릿수)는 UNKNOWN 이며, 이 fixture 로 실브로커 동작을 검증했다고 주장할 수 없습니다.

## 출처 등급

| 등급 | 의미 |
|------|------|
| `official-doc-derived` | **필드 이름·요청 키·자료형(전/후)** 만 공식 문서에서 가져옴. 값(주문번호·수량·가격·날짜)은 테스트용으로 지어낸 값 |
| `synthetic` | 공식 문서에 없는 시나리오(소수 체결, 음수, 비표준 표기, JSON 숫자 표기 등)를 테스트 목적으로 만든 값 |

## 공식 근거

1. NHPlug 12/14 공지 첨부 「잔고관련 API I/O 변경안내 (12월 20일 적용)」
   - URL: https://www.nhplug.com/files/download/e59a164a-1765-4d5b-96d7-276c751b26b3
   - 2026-12-22 내려받은 PDF SHA-256 `d1a87766166ba09b9bd2ad7eeb12cac969da74863d6f3a0a23bb460f21152af5`
   - 이 작업 환경에 PDF 렌더러가 없어 PDF 본문을 직접 읽지 못했습니다. 전/후 표는 같은 공지를 대조한
     설계 문서(`nhplug-compat-auth-design-20261222.md`, 저장소 밖)의 "공식 변경표 대조" 절을 따릅니다.
2. NHPlug 현재 공식 API 명세 (변경 **후** Input/Output 필드 목록)
   - URL: https://www.nhplug.com/llms-full.txt
   - 2026-12-22 내려받은 파일 SHA-256 `66e7c95beff4bd36987d0ef18933cf9162487f1e4db616430b36ef477d663f89`
   - GSB10030 `/gbstock/inquiry/v1/unexecuted` Input: `orr_dt`*, `act_no`*, `iem_cd`, `sby_dit_cd`*(0.전체 1.매도 2.매수),
     `sot_dit`*, `orr_no`, `ost_cns_dit`* — `oss_sby_dit_cd` 없음
   - GSB10020 `/gbstock/inquiry/v1/buyableAmount` Input 에 `orr_amt`(24.6) 있음, `oss_orr_knd_cd` **없음**
     (`oss_orr_knd_cd` 는 예약주문접수 API Input 에만 나옴)

## 사용 필드 전/후 (설계 문서 표 기준)

| API | 필드 | 변경 전 | 변경 후 |
|-----|------|---------|---------|
| GSB10030 요청 | 매매구분 | `oss_sby_dit_cd` | `sby_dit_cd` |
| GSB10030 응답 | `orr_qty`, `cns_qty`, `ny_cns_orr_qty` | long(18) | double(21,6) |
| GSB10030 응답 | `cns_pr` | double(15,6) | double(24,6) |
| GSB10030 응답 | `orr_no`, `orr_dt`, `orr_tm`, `sby_dit_nm`, `orr_sts_nm` | 유지 | 유지 |
| GSB10010 응답 | `cns_bse_bnc_qty` | 정수형 | double(21,6) |
| GSB10010 응답 | `iem_cd`, `fc_phs_uit_pr` | 유지 | 유지 |
| GSB10020 응답 | `orr_pbl_amt` | double(15,3) | double(24,6) |
| GSB10020 요청 | `orr_amt` | 없음 | 선택 (봇은 보내지 않음) |

## 파일

| 파일 | 등급 | 내용 |
|------|------|------|
| `gsb10030_pre_2026-12-20.json` | official-doc-derived (값은 합성) | 변경 전 요청 키·정수 수량 표기 |
| `gsb10030_post_2026-12-20.json` | official-doc-derived (값은 합성) | 변경 후 요청 키·double(21,6)/(24,6) 표기 |
| `gsb10010_post_2026-12-20.json` | official-doc-derived (값은 합성) | 변경 후 잔고 수량 double(21,6) 표기 |
| `gsb10020_pre_post_2026-12-20.json` | official-doc-derived (값은 합성) | 주문가능금액 전/후 자릿수 |
| `synthetic_quantity_cases.json` | synthetic | 정확한 정수 / 소수 / 형식 오류 수량 사례 |
| `synthetic_numeric_gsb10030_body.json` | synthetic | GSB10030 응답 본문 원문 — 수량·체결가를 **JSON 숫자 토큰**으로 (cns_pr 21자리, float 로는 손실) |
| `synthetic_numeric_gsb10010_body.json` | synthetic | GSB10010 응답 본문 원문 — 수량 `12.000000`·평단을 **JSON 숫자 토큰**으로 |

`official-doc-derived` 파일의 숫자는 모두 **문자열**로 적었습니다(기존 NHPlug 테스트·관측 관례).
JSON 숫자 표기는 `synthetic_*` 파일에서만 다룹니다. `synthetic_numeric_*_body.json` 은 테스트가 파일 원문을 그대로
응답 본문으로 디코드하므로(`parse_float=Decimal`) 숫자 토큰의 자릿수가 보존됩니다. **NH 가 숫자 토큰을 보낸다는 관측은 없습니다**
(`observed_nh_serialization=false`).
