# Claude 클라우드 예약 작업 구성 (2026-12-21~)

PC가 꺼져 있어도 Anthropic 클라우드에서 매시간 돌면서, Claude 구독 한도로 예측·제출합니다. 별도 API 결제는 없습니다.

## 구성
- **예약 작업:** `Metaculus FutureEval 예측 봇` (`trig_012u7TFLdzpMUxd1EtvVVU34`)
  - 관리 화면: https://claude.ai/code/routines/trig_012u7TFLdzpMUxd1EtvVVU34
  - 일정: 매시 07분 (`7 * * * *`, UTC 기준이지만 분 단위라 한국 시간도 같음), 모델 Sonnet 5.5, 커넥터 없음
  - 저장소: `windload7-sys/metac-bot-template` (실행마다 새로 받아옴 → 이 저장소에 push하면 다음 실행부터 반영)
- **클라우드 환경:** `metaculus-bot` (`env_01DWqhsTmToT9rrKC3iW6L8c`)
  - 네트워크: 제한됨 + 허용 도메인 `www.metaculus.com`
  - 네트워크 시크릿: `www.metaculus.com`에 `Authorization: Token <봇 토큰>` 헤더를 프록시가 붙임 (세션 안에서는 토큰이 보이지 않음)
- **동작:** `claude_bot.py fetch`가 먼저 `/api/users/me/`로 인증을 확인하고(실패 시 종료 코드 3), 미예측 오픈 문제를 가져옵니다.
  - 0개면 바로 종료 → 빈 실행은 몇 초, 명령 1~2회
  - 있으면 `CLAUDE_ROUTINE_PROMPT.md` 절차대로 웹 조사 → 예측 → `validate` → `submit`
- 시즌 자동 탐지: 이름에 "FutureEval Bot Tournament"가 들어간 진행 중 토너먼트 + `minibench`

## 문제 패턴 (2026-12 실측)
- Fall 2026 (33121, 2027-03-05 마감): 하루 약 3개(최대 8개), 각 문제 정확히 3시간 오픈
- MiniBench: 몰아서 나옴 (12-14 하루 31개), 각 3시간 오픈
- 매시간 확인하면 모든 문제를 2~3번 잡을 수 있음

## 쓰지 않는 예전 경로
- `.github/workflows/check_and_fire_claude.yaml`(GitHub 0-토큰 감시기 → `/fire`)과 `fire_claude_routine.py`는 남겨 두었지만 워크플로는 꺼져 있습니다(`disabled_manually`).
  - 빈 실행 비용이 부담되면 다시 켤 수 있습니다. 그때는 예약 작업 화면에서 API 트리거 토큰을 만들고, GitHub Secrets `CLAUDE_ROUTINE_FIRE_URL`/`CLAUDE_ROUTINE_TOKEN`과 외부 cron(cron-job.org 등)이 필요합니다.

## 점검
- 실행 기록: 위 관리 화면, 또는 Claude Code에서 `/schedule`로 목록·실행 로그 확인
- 수동 테스트: 프롬프트를 `--mode test_questions`(bot-testing-area)로 바꿔 "지금 실행"
