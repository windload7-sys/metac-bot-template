# Claude 클라우드 예약 작업 구성 (2026-12-21~)

PC가 꺼져 있어도 Anthropic 클라우드에서 매시간 돌면서, Claude 구독 한도로 예측·제출합니다. 별도 API 결제는 없습니다.

## 구성
- **예약 작업:** `Metaculus FutureEval 예측 봇` (`trig_012u7TFLdzpMUxd1EtvVVU34`)
  - 관리 화면: https://claude.ai/code/routines/trig_012u7TFLdzpMUxd1EtvVVU34
  - 일정: 매시 07분 (`7 * * * *`, UTC 기준이지만 분 단위라 한국 시간도 같음), 진행 모델 Sonnet 5.6, 커넥터 없음
  - 저장소: `windload7-sys/metac-bot-template` (실행마다 새로 받아옴 → 이 저장소에 push하면 다음 실행부터 반영)
- **클라우드 환경:** `metaculus-bot` (`env_01DWqhsTmToT9rrKC3iW6L8c`)
  - 네트워크: 전체 (2026-12-28에 "제한됨"에서 바꿈. 제한됨이면 예측 에이전트가 통계 발표 같은 원문을 열지 못함)
  - 네트워크 시크릿: `www.metaculus.com`에 `Authorization: Token <봇 토큰>` 헤더를 프록시가 붙임 (세션 안에서는 토큰이 보이지 않음)
- **동작:** `claude_bot.py fetch`가 먼저 `/api/users/me/`로 인증을 확인하고(실패 시 종료 코드 3), 미예측 오픈 문제를 가져옵니다.
  - 0개면 바로 종료 → 빈 실행은 명령 1회
  - 있으면 `CLAUDE_ROUTINE_PROMPT.md` 절차대로 진행 (2026-12-28 강화)
- **예측 절차:** 조사와 판단은 Opus 5.6 전담 에이전트(`.claude/agents/`)가 하고, 진행 모델은 시작·합치기·제출만 맡음
  1. `forecaster`가 문제마다 따로 조사해 `forecast_<n>.json`을 씀. 시즌 문제는 3개, MiniBench는 1개 (`claude_bot.py`의 `SEASON_FORECASTERS`, `MINIBENCH_FORECASTERS`)
  2. 진행 모델은 `wait`를 되풀이해 에이전트를 기다림. 2분 넘게 일하는 에이전트는 백그라운드로 넘어가므로, `ALL DONE`이 나올 때까지 실행을 끝내지 않음
  3. `combine`이 합침. 예/아니오와 객관식은 가운데 값, 숫자와 날짜는 분포의 평균
  4. 시즌 문제는 `critic`이 오류를 찾아 유지하거나 고침 (`review.json`)
  5. `finish`가 검사하고 제출. 검토가 없거나 깨져도 합친 예측은 제출됨
- 시즌 자동 탐지: 이름에 "FutureEval Bot Tournament"가 들어간 진행 중 토너먼트 + 목록에 아직 없는 시즌(`spring-futureeval-2027` 같은 이름으로 직접 확인) + `minibench`
- 대회 하나를 읽지 못해도 나머지는 계속 진행함. 전부 실패할 때만 오류로 끝남

## 문제 패턴 (2026-12 실측)
- Fall 2026 (33121, 2027-03-05 마감): 하루 약 3개(최대 8개), 각 문제 정확히 3시간 오픈
- MiniBench: 격주 월요일부터 사흘쯤에 60개가 하나씩 나옴 (12-14 하루 31개), 각 3시간 오픈. 12-14 회차는 2주 안에 57개가 결과까지 나옴
- Spring 2027: 문제는 2027-01-25부터
- 매시간 확인하면 모든 문제를 2~3번 잡을 수 있음

## 쓰지 않는 예전 경로
- `.github/workflows/check_and_fire_claude.yaml`(GitHub 0-토큰 감시기 → `/fire`)과 `fire_claude_routine.py`는 남겨 두었지만 워크플로는 꺼져 있습니다(`disabled_manually`).
  - 빈 실행 비용이 부담되면 다시 켤 수 있습니다. 그때는 예약 작업 화면에서 API 트리거 토큰을 만들고, GitHub Secrets `CLAUDE_ROUTINE_FIRE_URL`/`CLAUDE_ROUTINE_TOKEN`과 외부 cron(cron-job.org 등)이 필요합니다.

## 점검
- 실행 기록: 위 관리 화면, 또는 Claude Code에서 `/schedule`로 목록·실행 로그 확인
- 수동 테스트: 프롬프트를 `--mode test_questions`(bot-testing-area)로 바꿔 "지금 실행"
