# state 최초 초기화(자동 T=0 부트스트랩) 정책 — 코드 상수 (환경변수·repository variable 없음).
#
# 기본값은 모두 exempt(현행 동작 유지)입니다. required 로 바꾸는 것은 **브로커별 별도 PR +
# 사용자 승인**으로만 합니다. exempt 상태의 병합은 위험이 해소된 것이 아닙니다.
#
#   exempt        현행 그대로 (state 없음 + 보유 0 + 이력 0 이면 LIVE 부트스트랩 허용)
#   required      자동 부트스트랩·저장으로 state 생성 금지, 손상 레코드 거부 (이 PR 의 신규 동작)
#   manual_only   Kiwoom Demo — 기존 엄격 검증/no-mint/수동 설치 구조가 담당 (이 모듈은 관여 안 함)
#   exempt-legacy Meritz Real — 별도 Topic 에서 다룸, 현행 유지
EXEMPT = "exempt"
REQUIRED = "required"
MANUAL_ONLY = "manual_only"
EXEMPT_LEGACY = "exempt-legacy"

VALID_POLICIES = (EXEMPT, REQUIRED, MANUAL_ONLY, EXEMPT_LEGACY)

# (broker, broker_mode) → 정책. 표에 없는 조합은 exempt.
STATE_INIT_POLICY = {
    ("kis", "demo"): REQUIRED,
    ("kis", "real"): EXEMPT,
    ("kiwoom", "demo"): MANUAL_ONLY,
    ("kiwoom", "real"): EXEMPT,
    ("ls", "demo"): EXEMPT,
    ("ls", "real"): EXEMPT,
    ("toss", "demo"): EXEMPT,
    ("toss", "real"): EXEMPT,
    ("nhplug", "demo"): REQUIRED,
    ("nhplug", "real"): EXEMPT,
    ("meritz", "real"): EXEMPT_LEGACY,
}


def init_policy(broker, broker_mode):
    """브로커/모드의 state 초기화 정책을 돌려줍니다 (대소문자·공백 무시, 미등록은 exempt)."""
    key = (str(broker or "").strip().lower(), str(broker_mode or "").strip().lower())
    policy = STATE_INIT_POLICY.get(key, EXEMPT)
    if policy not in VALID_POLICIES:
        # 잘못된 값은 완화 방향으로 해석하지 않고 오류로 드러냅니다.
        raise ValueError(f"알 수 없는 STATE_INIT_POLICY 값: {key} → {policy!r}")
    return policy
