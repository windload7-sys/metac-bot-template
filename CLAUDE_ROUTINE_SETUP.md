# Claude Cloud Routine + 0-Token Watcher 세팅 가이드

이 구조는 **PC가 꺼져 있어도 24시간 동작**하면서, 새 문제가 떴을 때만 **Claude Pro 구독 한도**를 사용해 예측·제출합니다 (별도 OpenRouter/Anthropic API 결제 `$0`).

## 동작 구조
1. **`cron-job.org` (무료, 20분마다)** → GitHub Actions `Watch Metaculus and fire Claude Routine` 실행
2. **GitHub Actions (순수 Python, ~4초, LLM 호출 0회)** → Metaculus 현재 시즌(`*FutureEval Bot Tournament*` 자동 탐지) + `minibench`에 **미예측 오픈 문제**가 있는지 확인
   - 0개면 즉시 종료 (**Claude 한도 0 소모**)
   - 1개 이상이면 (45분 중복 방지 통과 후) **Claude Cloud Routine `/fire` API** 호출
3. **Claude Cloud Routine (Anthropic 서버, Claude Pro 구독)** → `CLAUDE_ROUTINE_PROMPT.md`에 따라 `claude_bot.py fetch` → 웹 검색 + 슈퍼포캐스팅 추론 → `claude_bot.py validate` → `claude_bot.py submit` 실행

---

## 1회만 해두면 되는 외부 설정 3단계 (약 5분)

### 단계 1: `claude.ai/code/routines` 에서 Routine 생성
1. [https://claude.ai/code/routines](https://claude.ai/code/routines) 접속 → **New routine** 클릭
2. **Repository:** `windload7-sys/metac-bot-template` 연결
3. **Model:** `Sonnet` 선택 (Pro 한도 효율 최적)
4. **Prompt:** 아래 3줄 그대로 입력 (프롬프트 본문은 레포의 `CLAUDE_ROUTINE_PROMPT.md`에서 자동 읽음):
   ```text
   Read and follow CLAUDE_ROUTINE_PROMPT.md strictly for all open unforecasted Metaculus questions specified in the trigger context (or tournament mode if none specified). Run validate before submit, and finish cleanly in one pass.
   ```
5. **Cloud Environment 설정:**
   - **Network access:** `Full` (웹 검색 + `www.metaculus.com` 호출 필수)
   - **Environment Variables** (또는 Network Secret):
     - `METACULUS_TOKEN` = (로컬 `.env`에 있는 40자 토큰값)
     - *(선택)* `ASKNEWS_API_KEY` = (로컬 `.env`에 있는 AskNews 키)
     - *(참고: Anthropic Network Secrets로 `www.metaculus.com` 헤더 주입을 쓰시는 경우 `METACULUS_PROXY_AUTH=1`을 환경변수로 넣으면 됩니다.)*
6. **Trigger:** **API trigger** 활성화 → 생성된 **`/fire` URL**과 **Bearer Token** 복사
   - *(Schedule 트리거는 꺼 두세요! GitHub 0-토큰 감시기가 새 문제 있을 때만 API로 깨워야 Pro 한도가 안 샙니다.)*

### 단계 2: GitHub Repository Secrets에 2개 등록
저장소 `windload7-sys/metac-bot-template` → **Settings → Secrets and variables → Actions** (또는 로컬 터미널에서 `gh secret set`):
- `CLAUDE_ROUTINE_FIRE_URL` = 단계 1에서 복사한 `/fire` URL
- `CLAUDE_ROUTINE_TOKEN` = 단계 1에서 복사한 Bearer Token

*(이미 `METACULUS_TOKEN`은 등록되어 있습니다.)*

### 단계 3: `cron-job.org` 무료 20분 트리거 등록 (PC 꺼져도 24시간 감시)
1. GitHub에서 Fine-grained PAT 1개 발급 (`windload7-sys/metac-bot-template` 레포만 선택, 권한: **Actions = Read and write**).
2. [https://cron-job.org](https://cron-job.org) 무료 가입 → **Create Cronjob**:
   - **URL:** `https://api.github.com/repos/windload7-sys/metac-bot-template/actions/workflows/check_and_fire_claude.yaml/dispatches`
   - **Schedule:** Every **20 minutes** (예: `7, 27, 47`분)
   - **Request Method:** `POST`
   - **Headers:**
     - `Authorization: Bearer <GitHub Fine-grained PAT>`
     - `Accept: application/vnd.github+json`
     - `X-GitHub-Api-Version: 2022-11-28`
     - `Content-Type: application/json`
     - `User-Agent: metac-cron-trigger`
   - **Request Body:** `{"ref":"main","inputs":{"mode":"tournament"}}`

---

## 검증 방법
- GitHub Actions → `Watch Metaculus and fire Claude Routine` → **Run workflow** → `mode=test_questions`, `dry_run_bot=true`, `force_fire=true`로 실행하면 `bot-testing-area` 문제로 Claude Cloud Routine이 실제 깨어나서 조사·검증·`submit --dry-run`까지 전 과정을 리허설합니다.
