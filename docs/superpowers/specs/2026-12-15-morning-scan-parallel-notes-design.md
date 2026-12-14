# 모닝스캔 → 병렬 노트 설계

2026-12-15 · 결정 과정 기록: `.work/morning-scan/open-decisions.html` (로컬, gitignore)

## 1. 의도

지금은 모닝스캔이 끝난 뒤 영상을 정리하려면 링크를 한 건씩 넘기거나 패널 버튼을 한 건씩 눌러야 한다. 버튼을 누르면 이 터미널 세션에 슬래시 커맨드가 **타이핑**되므로 결과적으로 **한 번에 한 건씩 순서대로** 처리되고, 진행 중인 작업에 끼어들 위험도 있다. 또 첫 건의 worktree 에 다음 건들이 섞여 같은 PR 에 쌓인다.

목표는 **고르기는 한 번에, 노트 작성은 병렬로, 진행 상황은 웹에서** 보는 것이다.

## 2. 목표 · 비목표 · 반목표

**목표**
- 모닝스캔이 끝나면 터미널에 **새 영상**과 **직전 업로드**를 나눠 번호 목록으로 보여 준다. 줄마다 기본 형식과 폴더를 함께 표시한다.
- 사용자는 한 줄 입력으로 여러 건을 한 번에 고른다.
- 고른 건(터미널이든 패널 버튼이든)은 영상마다 별도 `claude -p` 세션(워커)이 **병렬로** 처리한다. 동시 실행은 최대 3개다.
- 진행 상황은 로컬 웹 `http://127.0.0.1:47821/progress` 에서 건별로 본다.
- 돌고 있는 작업이 0이 되면 성공한 노트를 모아 **PR 1개**로 올린다.

**비목표**
- 상시 대기 서비스(launchd 상주) — runner 는 할 일이 없으면 스스로 종료한다.
- 슬랙 알림 — `daily-slack.yml` 은 비활성 상태로 보류한다.
- `self-study` 폴더 — 이 경로에서는 지원하지 않는다 (gitignore 라 worktree 와 함께 사라진다).
- 직전 업로드 범위를 넓히는 것 — 새 영상이 없는 채널의 직전 1건만 다룬다(지금과 같음).

**반목표 (기술적으로 돌아가도 실패인 것)**
- 브라우저/HTTP 요청이 **직접** 프로세스를 실행하는 통로가 생기는 것.
- 워커끼리 노트가 섞이거나, 다른 워커가 쓰다 만 노트가 커밋되는 것.
- 노트마다 푸시·PR 이 생겨 Pages 배포가 건수만큼 도는 것.
- 워커가 노트 규칙(자막에 없는 것 금지 등, `CLAUDE.md` "절대 지키는 것")을 벗어나는 것.

## 3. 구성 요소 (권한 분리)

| 구성 요소 | 파일 | 할 수 있는 것 | 할 수 없는 것 |
|---|---|---|---|
| **bridge** (기존, 수정) | `.claude/skills/morning-scan/scripts/bridge.py` | 127.0.0.1 HTTP: 패널 페이지 제공, 버튼 요청을 검증해 `.work/jobs/` 에 작업 파일 1개 기록, `/progress` 페이지 제공 | 프로세스 실행, 터미널 입력(`cmux send` 제거) |
| **runner** (신규) | `.claude/skills/morning-scan/scripts/runner.py` | 작업 파일 재검증, worktree 생성, 워커 실행·감시, 상태 기록, 묶음 완료 시 PR 생성, macOS 알림 | HTTP 수신 |
| **워커** | `claude -p` (runner 가 실행) | 노트 1건: 자막 받기 → 스킬대로 작성 → 커밋(훅) | 허용 목록 밖 툴, 푸시 |
| **메인 세션** | morning-scan 스킬 | 스캔, 번호 목록 표시, 입력 파싱, 확인 목록 표시, 작업 파일 기록, bridge·runner 기동 | 노트 작성 |

```
[패널 버튼]   ─┐
               ├─→ .work/jobs/pending/<seq>.json ─→ runner ─┬─ 워커 ms-261215-1
[터미널 번호] ─┘   (bridge 또는 메인 세션이 씀)    (실행·감시) ├─ 워커 ms-261215-2
                                                          └─ 워커 ms-261215-3
          bridge /progress ←── .work/jobs/state.json ←── runner
                                                          ↓ 실행 중 0
                                               PR 1개 (ms-261215-pr1)
```

### 3.1 작업 파일 (주문서)

`.work/jobs/pending/<seq>.json` — 쓰는 쪽은 bridge 와 메인 세션 둘이다. 형식:

```json
{"video_id": "j20BI5jMd7I", "skill": "youtube-study-note", "folder": "invest",
 "title": "엔비디아 자금줄 뚝 끊긴다? ...", "channel": "소수몽키",
 "source": "terminal|panel", "created": "2026-12-15T09:12:03+09:00"}
```

- 검증 화이트리스트 (bridge 와 runner 양쪽에서 **같은 함수**로 검증): `skill ∈ {youtube-study-note, news-briefing-digest}`, `video_id` 는 11자 `[A-Za-z0-9_-]`, `folder ∈ {invest, real-estate, morning-routine}`. `title`·`channel` 은 표시용 문자열일 뿐이며 명령 조립에 쓰지 않는다.
- 파일은 임시 이름으로 쓴 뒤 rename 해서 원자적으로 올린다.
- `<seq>` 와 워커 번호 `{#}` 는 같은 카운터다 (3.3).

### 3.2 runner

- **기동**: morning-scan 스킬이 cmux 안일 때 bridge 와 함께 띄운다. 세션과 **분리**(`nohup`/`start_new_session`)해서 터미널을 닫아도 살아 있다. PID 파일(`.work/jobs/runner.pid`)로 중복 기동을 막는다 — 이미 살아 있으면 띄우지 않는다.
- **루프**: `pending/` 을 주기적으로 본다(폴링, 간격은 구현 재량 — 1~2초 권장). 새 파일은 재검증하고, 실패하면 `failed` 로 기록하고 버린다.
- **동시 실행 상한 3**: 넘치는 작업은 상태 `대기` 로 두고 입력 순서대로 시작한다.
- **worktree**: `git worktree add -b ms-{yyMMdd}-{#} .claude/worktrees/ms-{yyMMdd}-{#} origin/main` (시작 전 `git fetch -q origin main`). 그다음 `.venv` 심볼릭 링크를 건다 — `ln -s <repo>/.venv .venv`.
- **워커 실행**: cwd = worktree, 셸을 거치지 않고 인자 리스트로 실행한다.

  | 스킬 | 모델 | effort |
  |---|---|---|
  | `news-briefing-digest` | `--model sonnet` | `--effort medium` |
  | `youtube-study-note` | `--model opus` | `--effort high` |

  공통: `-p <프롬프트> --output-format stream-json --verbose --allowedTools <목록>` (3.4).
- **제한 시간 20분**: 넘으면 프로세스 그룹을 종료하고 `실패 · 시간 초과 (20분)` 으로 기록한다. 마지막 단계도 같이 남긴다.
- **진행 판정**: stream-json 이벤트에서 단계를 정한다 — `transcript.py` 호출 → `자막 받는 중`, `notes/` 로 Write → `작성 중`, 워커 종료 후 worktree 브랜치에 origin/main 대비 커밋이 있으면 `커밋됨`. 종료 코드가 0이 아니거나 커밋이 없으면 `실패` 이고, 사유는 결과 텍스트의 마지막 줄을 쓴다. "자막 없음"은 `transcript.py` 실패 출력에서 잡는다.
- **로그**: 워커별 stream-json 원본은 `.work/jobs/logs/ms-{yyMMdd}-{#}.jsonl` 에 저장한다.
- **상태 파일**: `.work/jobs/state.json` 에 작업별 `{번호, 영상, 스킬, 폴더, 단계, 시작·종료 시각, 사유, 노트 경로}` 와 묶음 정보를 담는다. 원자적으로 쓴다.
- **묶음 완료 → PR**: 실행 중과 대기가 모두 0이 되고, 이번 묶음에 `커밋됨` 이 1건 이상이면:
  1. `git worktree add -b ms-{yyMMdd}-pr{n} .claude/worktrees/ms-{yyMMdd}-pr{n} origin/main`
  2. 성공 워커 브랜치를 입력 순서대로 `git cherry-pick` 한다 (노트마다 새 파일이라 충돌이 없다).
  3. `git push -u origin ms-{yyMMdd}-pr{n}`, 그리고 `gh pr create --base main` 으로 PR 을 연다. 제목은 `notes: 모닝스캔 {n}건 ({yyMMdd})`, 본문에는 워커 번호·노트 경로 목록, 실패 건과 사유를 넣는다.
  4. 성공한 워커의 worktree 와 로컬 브랜치를 삭제한다. 실패한 워커의 worktree 는 남긴다 (5. 정리).
  5. macOS 알림 1회 (`osascript -e 'display notification ...'`): `성공 3 · 실패 1 (시간 초과) · PR 링크`. 전부 실패면 PR 없이 실패 알림만 보낸다.
  - `{n}` 은 그날 이미 있는 `ms-{yyMMdd}-pr*` 로컬·리모트 브랜치 수 + 1이다.
  - cherry-pick·push·PR 이 실패하면 상태에 `PR 실패(사유)` 를 남기고 워커 브랜치는 지우지 않는다 (손으로 복구할 수 있게).
- **종료**: 작업이 없는 상태가 30분 이어지면 종료하고 PID 파일을 지운다.

### 3.3 번호 규칙

- 워커 브랜치: `ms-{yyMMdd}-{#}` — `{#}` 는 그날(KST) 들어온 순서대로 1부터 매기는 정수다. 버튼과 터미널 입력이 같은 카운터를 쓴다.
- 같은 날 묶음이 여러 번이어도 번호는 이어 간다(오전 1~3, 저녁 4~). 실패한 번호도 다시 쓰지 않는다.
- 카운터: `.work/jobs/counter.json` = `{"date": "261215", "next": 4}`. 날짜가 바뀌면 1부터 다시 시작한다. 쓰는 쪽이 bridge·메인 세션 둘이므로 파일 락(`fcntl.flock`)으로 보호한다.
- 번호 매기기는 **작업 파일을 쓰는 시점**에 한다 — 화면에 "ms-261215-4 접수"를 바로 보여 줄 수 있게.

### 3.4 워커 권한과 프롬프트

- `--allowedTools`: `Skill`, `Read`, `Write`, `Edit`, `Glob`, `Grep`, `Bash(.venv/bin/python scripts/transcript.py:*)`, `Bash(git status:*)`, `Bash(git log:*)`, `Bash(git diff:*)`. 목록 밖은 `-p` 모드에서 자동 거부된다. 정확한 패턴 문법은 구현 때 `claude -p` 로 실측해 확정한다.
- 커밋은 워커가 직접 하지 않는다 — Write 뒤 `PostToolUse` 훅(`scripts/commit-note.sh`, 커밋된 `.claude/settings.json` 에 배선됨)이 한다. worktree 에도 `settings.json` 이 있으므로 훅이 돈다. `skill-worktree.sh` 는 gitignore 된 `settings.local.json` 에만 배선돼 있어 워커 worktree 에서는 돌지 않는다 — 워커는 이미 격리돼 있으니 그게 맞다. **둘 다 구현 첫 단계에서 실측한다.**
- 프롬프트 (runner 가 고정 틀에 검증된 값만 끼워 넣는다):
  > `<skill>` 스킬을 Skill 툴로 불러 그대로 따라 https://www.youtube.com/watch?v=`<id>` 의 노트를 만들어라. 저장 폴더는 `notes/<folder>/` 로 이미 정해졌다 — 묻지 말고, 다른 폴더(특히 self-study)를 고르지 마라. 사용자에게 질문할 수 없는 무인 실행이다. 푸시하지 마라. 끝나면 만든 노트 파일 경로 한 줄만 출력하라.

### 3.5 commit-note.sh 변경

`case "$br" in worktree-agent-*) exit 0 ;; esac` 에 `ms-*` 를 추가해 워커 브랜치에서는 **커밋만** 한다. PR 브랜치(`ms-*-pr*`)에서는 노트를 Write 하지 않으므로 영향이 없다. `scripts/commit-note.test.sh` 에 `ms-261215-1` 케이스를 추가한다.

### 3.6 prune-note-worktrees.sh 변경

- PR 브랜치 `ms-*-pr*` 는 기존 로직(gh 로 MERGED 확인)을 그대로 탄다.
- 워커 브랜치 `ms-{yyMMdd}-{#}` 는 PR 이 없으므로, 브랜치 날짜가 **7일 이상** 지났으면 정리한다(커밋 안 한 변경분이 있으면 건너뛴다는 기존 규칙은 유지). 정상 흐름에서는 runner 가 이미 지웠고, 남은 건 실패분뿐이다.
- `prune-note-worktrees.test.sh` 에 케이스를 추가한다.

## 4. 사용자 화면

### 4.1 터미널 (morning-scan 스킬 3절 보고 뒤)

`scan.py` 가 stdout 에 직전 업로드 줄(`·` 접두어)을 추가로 내보낸다. 기본 스킬은 기존 `default_skill()` 이 정하고, 폴더는 스킬이 다이제스트이면서 제목이 모닝루틴이면 `morning-routine`, 그 밖에는 `invest` 다. 이미 정리한 영상은 `notes/**/*.html` 에서 영상 ID 를 찾아 `(정리됨)` 으로 표시한다.

```
1. 새 영상
  1) [브리핑 · morning-routine]  한경 코리아마켓: 한국경제신문 30분 만에 읽기 | 20261214
  2) [스터디 · invest]           소수몽키: 엔비디아 자금줄 뚝 끊긴다? ...
2. 직전 업로드
  3) [스터디 · invest]           박곰희TV: 부모님 노후준비, 어떻게 해야 할까요? ...   (정리됨)
  4) [스터디 · invest]           박종훈의 지식한방: 폭락한 주식, 팔아야 하나? ...
  5) [스터디 · invest]           수페TV: SCHD 배당성장 0.77% 역대급 하락 ...

번호를 고르세요. 형식·폴더를 바꿀 때만 적으면 됩니다 (예: 2, 4 브리핑, 5 real-estate)
```

- 입력 문법: 쉼표로 나눈 항목. 항목 = `번호 [브리핑|스터디] [invest|real-estate|morning-routine]`. 순서는 자유이고, 생략한 값은 [ ] 의 기본값을 쓴다.
- 파싱 후 **실행 전 확인 목록**을 찍고 바로 작업 파일을 쓴다(되묻지 않는다). 해석할 수 없는 항목은 건너뛰고 그 이유를 한 줄로 알린다.
- 빈 입력이거나 "없음"이면 아무것도 하지 않는다.
- 접수 후 한 줄: `ms-261215-1~3 접수 · 진행: http://127.0.0.1:47821/progress`.
- 파싱은 메인 세션(모델)이 아니라 스크립트가 한다: `runner.py enqueue "<입력>" --list <scan 목록 json>` 같은 하위 명령. 목록은 `scan.py` 가 `.work/morning-scan/candidates.json` 으로 남긴다.

### 4.2 패널 (`127.0.0.1:47821/`)

- 기존 카드 버튼은 그대로 두되, 동작만 "작업 파일 쓰기"로 바뀐다. 스터디 노트 버튼 옆에 폴더 드롭다운(invest / real-estate)을 둔다. 직전 업로드 줄에도 같은 버튼을 단다.
- 누르면 `접수 ms-261215-4 → 진행 보기` 로 바뀐다.
- `/progress`: 작업별 행 — 번호 · 채널 · 제목 · 형식 · 단계 · 경과 시간 · (실패면) 사유와 로그 경로 · (완료면) 노트 경로. 묶음이 끝나면 PR 링크를 보여 준다. 2초 간격으로 `state.json` 을 다시 읽는다.
- Artifact(claude.ai) 페이지에서는 지금처럼 버튼이 숨겨진다.

## 5. 정리 · 실패 처리 요약

| 상황 | 처리 |
|---|---|
| 자막 없음 | 그 건만 `실패 · 자막 없음`, 재시도하지 않음 |
| 20분 초과 | 프로세스 종료, `실패 · 시간 초과 (20분)` |
| 노트 커밋 없음/비정상 종료 | `실패 · <결과 마지막 줄>` |
| 묶음 결과 전부 실패 | PR 없음, 실패 알림만 |
| PR 단계 실패 | `PR 실패(사유)`, 워커 브랜치 보존 |
| 실패한 worktree | 7일 보관 후 prune |
| 이미 정리한 영상 | 표시만 하고 막지 않음 |

## 6. 문서 · 규칙 개정

- `CLAUDE.md`: "노트 한 건은 메인 세션이 한다"의 예외를 **slack-mention-notes · morning-scan 병렬 노트** 둘로 늘린다. 격리 이유(commit-note.sh)는 그대로 둔다. `commit-note.sh` 분기 설명에 `ms-*` 를 추가하고, morning-scan 행과 공용 스크립트 설명에 runner 를 추가한다.
- `morning-scan/SKILL.md`: 1½ 절(bridge + runner 기동), 3 절 뒤에 "4. 고르기" 절을 추가한다. `발행만`(무인) 모드에서는 고르기를 건너뛴다. `bridge.py` "지키는 것"의 화이트리스트 설명을 작업 파일 기준으로 바꾼다.
- 메모리 `morning-scan-bridge-approved`: 브리지 역할이 바뀌었음을 갱신한다 (cmux send 제거, 작업 파일만).

## 7. 테스트

- `scan.py --selftest`: 직전 업로드 stdout 줄, `candidates.json`, "정리됨" 판정.
- `bridge.py --selftest`: 검증 화이트리스트(거부 케이스 포함), 작업 파일 원자적 쓰기, `cmux send` 경로가 없음.
- `runner.py --selftest`: 입력 파싱(기본값·덮어쓰기·잘못된 항목), 카운터(날짜 변경·이어 가기·락), 동시 3 상한 스케줄링, stream-json → 단계 판정(기록된 샘플로), 시간 초과 처리, 묶음 완료 판정. git·claude 호출은 runner 함수 주입으로 가짜를 쓴다(기존 selftest 방식).
- 셸 테스트: `commit-note.test.sh`(ms-*), `prune-note-worktrees.test.sh`(7일 규칙).
- 실측 (구현 첫 단계): `claude -p` 를 worktree cwd 에서 돌렸을 때 ① `PostToolUse` 훅이 도는지 ② `skill-worktree.sh` 가 안 도는지 ③ `--allowedTools` Bash 패턴 문법 ④ `--effort` 와 `--model sonnet|opus` 동작 ⑤ stream-json 에서 툴 호출 이벤트의 모양.
- 마지막 통합: 실제 영상 2건(브리핑 1, 스터디 1)으로 끝까지 돌려 PR 1개가 열리는지 확인한다.

## 7⅛. 노트 파일명 날짜 = 방송일 (사용자 결정, 2026-12-15)

- 파일명 `notes/<폴더>/{yyMMdd}_<슬러그>.html` 의 `{yyMMdd}` 를 **노트 만든 날 → 영상 방송일(KST)** 로 바꾼다. 이 기능만이 아니라 두 노트 스킬 전체에 적용되는 규칙 변경이다.
- 방송일은 `transcript.py` 가 `meta.json` 에 넣는 `upload_date`(KST 변환됨)를 쓴다. 이 값이 비어 있으면 노트 만든 날로 쓰고, 노트 헤더에 `(방송일 미확인 — 작성일 기준 파일명)` 이라고 밝힌다.
- 목록(`notes/index.html`)은 파일명 앞 6자리에서 날짜를 읽어 표시·정렬·"최신" 판정을 하므로, 고치지 않아도 방송일 기준으로 바뀐다. `daily-slack` 은 커밋 기준이라 영향이 없다.
- **기존 노트는 그대로 둔다.** 슬랙·Pages 에 공유된 링크를 깨지 않기 위해서다. 그래서 목록에서 옛 노트는 작성일 기준, 새 노트는 방송일 기준으로 섞인다 — 알고 받아들인 결과다.
- 고칠 곳: `youtube-study-note` · `news-briefing-digest` 의 `SKILL.md` 파일명 절(및 `references/rules.md` 에 같은 문장이 있으면 그것도), `CLAUDE.md` 첫 문단의 "날짜는 노트를 만든 날" 문장, 워커 프롬프트.
- 이 변경으로 모닝루틴 파일명 충돌은 대부분 사라진다(하루 방송 하나). 그래도 같은 영상을 다시 정리하면 이름이 겹치므로 7½ 의 덮어쓰기 차단은 그대로 둔다.

## 7¼. 수명 규칙 (사용자 결정, 2026-12-15)

- **bridge 와 runner 둘 다** 세션과 분리(`start_new_session`)해서 띄운다. 터미널을 닫아도 `/progress` 를 볼 수 있다. 각각 PID 파일(`.work/jobs/bridge.pid`, `runner.pid`)로 중복 기동을 막는다.
- runner 는 30분 동안 할 일이 없으면 종료한다(3.2 그대로).
- bridge 는 `/health` 에서 runner 의 생존(PID 파일 + 프로세스 존재)을 확인한다. runner 가 꺼져 있으면 `/health` 가 `ok runner-down` 을 돌려주고, 패널은 버튼 대신 **"runner 꺼짐 · 모닝스캔을 다시 돌리세요"** 를 표시한다. bridge 의 `/note` 도 runner 가 꺼져 있으면 접수를 거부한다 — 접수됐다고 표시만 되고 실제로는 아무것도 돌지 않는 상태를 만들지 않는다.
- 터미널 경로(`runner.py enqueue`)는 runner 가 꺼져 있으면 **스스로 다시 띄운 뒤** 접수한다. 메인 세션 쪽 실행이라 권한 분리에 걸리지 않는다.
- bridge 의 종료 조건: runner 가 꺼져 있고 HTTP 요청도 없는 상태가 30분 이어지면 종료한다. 진행 페이지를 열어 두면 계속 살아 있다.

## 7½. 빌더 검토 후 정한 것 (내 판단, 사용자 확인 전)

- **cmux 조건**: `cmux send` 를 없애면 bridge 가 cmux 에 기댈 이유도 없어진다. 그래서 bridge·runner·터미널 고르기는 **어느 터미널에서나** 동작하고, 오른쪽 패널을 여는 것만 cmux 안일 때 한다. `bridge.py` 의 `CMUX_SURFACE_ID` 검사와 `bridge-target` 파일은 지운다.
- **같은 영상 중복 접수**: 같은 `video_id` 가 대기·실행 중이면 접수를 **거부**한다. 응답은 `이미 진행 중 · ms-261215-2` 다. 검증 함수가 `state.json` 을 보고 판정한다. 이미 커밋된 영상은 지금처럼 막지 않는다.
- **다른 영상인데 파일명이 겹치는 경우** — 실제로 일어난다. 파일명은 `{노트 만든 날}_<슬러그>` 이고, 모닝루틴 다이제스트의 슬러그는 사실상 `한경-모닝루틴` 으로 고정이다(`notes/morning-routine/` 실측). 그래서 같은 날 어제 방송분과 오늘 방송분을 정리하면 둘 다 `261215_한경-모닝루틴.html` 이 된다. 세 겹으로 막는다:
  1. **덮어쓰기 방지 (가장 위험한 경우)**: 워커 worktree 는 origin/main 에서 시작하므로, 오늘 이미 main 에 같은 이름이 있으면 워커가 **남의 노트를 덮어쓴다**. 충돌 없이 조용히 바뀐다. 그래서 runner 는 워커 커밋이 노트를 **추가(A)만** 했는지 `git diff --name-status origin/main..` 로 확인하고, 수정(M)이나 삭제(D)가 있으면 `실패 · 기존 노트를 덮어씀` 으로 처리하고 PR 에 넣지 않는다.
  2. **프롬프트**: "같은 경로에 파일이 이미 있으면 슬러그 끝에 `-2`, `-3` 을 붙여 새 파일로 써라"를 워커 프롬프트에 넣는다.
  3. **같은 묶음 안의 충돌**: 두 워커가 동시에 같은 새 이름을 만들면, 각자의 worktree 에서는 둘 다 정상이고 cherry-pick 단계에서 add/add 충돌이 난다. 이때 runner 가 뒤 건의 파일을 `-2` 를 붙인 이름으로 바꿔 커밋한다(`cherry-pick --no-commit` → `git mv` → commit). 내용은 건드리지 않고 파일명만 바꾸는 기계적인 처리다. 그래도 실패하면 그 건만 건너뛰고 PR 본문의 실패 목록에 넣는다.
- **터미널 입력 경로**: 모닝스캔 보고 끝에 번호 목록과 안내를 찍고 턴을 끝낸다. 다음 사용자 메시지가 번호로 시작하는 선택 입력이면, 메인 세션은 그 **원문을 그대로** `runner.py enqueue "<원문>"` 에 넘긴다. 해석은 모델이 하지 않는다. 이 규칙은 SKILL.md "4. 고르기" 절에 적는다. `candidates.json` 에는 `scan_id`(생성 시각)를 넣고, **24시간이 지났으면 enqueue 가 거부**하며 "모닝스캔을 다시 돌려라"라고 안내한다. 번호는 항상 가장 최근 스캔 목록을 가리킨다.
- **워커 Bash 경로**: 허용 목록에 상대경로(`.venv/bin/python scripts/transcript.py:*`)와 리포 루트 절대경로(`/Users/.../rich-to-be/.venv/bin/python scripts/transcript.py:*`) **둘 다** 넣는다. 프롬프트에는 상대경로를 쓰라고 적는다(worktree 에 `.venv` 링크를 걸어 두므로 상대경로가 맞다).
- **실측 항목 추가**: ⑥ 사용자 단위 `~/.claude/settings.json` 훅(SessionStart·UserPromptSubmit 등)이 `-p` 워커에 끼어드는지. 끼어들어 방해가 되면 워커를 `--setting-sources project` 로 띄우는 것을 검토한다.

## 8. 빌더 재량 (내가 정한 것, 사용자 확인 전)

- 폴링 주기, 상태 파일 스키마의 세부 필드명.
- 진행 페이지의 디자인 — 기존 `template.html` 의 토큰·톤을 따른다.
- PR 제목/본문 문구.
- 다이제스트 스킬의 폴더 기본값: 모닝루틴 제목이면 `morning-routine`, 그 밖에는 `invest`.
- 패널 버튼을 직전 업로드 줄에도 다는 것 (터미널 목록과 대칭).

## 9. 실측 결과 (2026-12-15)

`origin/main` 에서 판 worktree(`ms-spike-1`)를 cwd 로 `claude -p` 를 돌려 잰 값이다. 원본 이벤트는 `.superpowers/sdd/2026-12-15-morning-scan-parallel-notes/spike*.jsonl`. (worktree 는 origin/main 기준이라 `commit-note.sh` 가 옛 버전이었다 — 푸시를 막으려고 feature 브랜치의 `ms-*` 분기 버전을 덮어씌워 돌렸다.)

- ① **PostToolUse 훅은 돈다.** Write 한 번에 worktree 에서 `invest: 000000_spike.html` 커밋이 생겼다. `ms-*` 분기로 푸시·PR 은 없었고 `git ls-remote origin ms-spike-1` 은 비었다.
- ② **`skill-worktree.sh` 는 안 돈다.** 출력 어디에도 "main 워크트리" 지시가 없고, Skill 툴로 `youtube-study-note` 를 부르면 그대로 로드된다 (배선이 gitignore 된 `settings.local.json` 이라 worktree 에 없다).
- ③ **Bash 패턴.** `Bash(.venv/bin/python scripts/transcript.py:*)` 는 상대경로 명령만 허용한다. `--permission-mode dontAsk` 에서 절대경로 명령은 `Permission to use Bash has been denied ...` 로 거부되고 result 의 `permission_denials` 에 남는다. 절대경로를 허용하려면 **패턴 자체를 절대경로로** 따로 적는다: `Bash(/Users/ymac/IdeaProjects/ai-projects/rich-to-be/.venv/bin/python scripts/transcript.py:*)` — 실측에서 통과했다. 주의: 사용자 설정이 `auto` 모드면 허용 목록 밖 명령도 분류기가 통과시키므로(첫 실행에서 절대경로가 그냥 돌았다) **워커는 `--permission-mode dontAsk` 를 명시**해야 목록이 실제 제한이 된다.
- ④ **`--model` 은 init 의 `model` 에 반영된다** (`claude-sonnet-5-5`, `claude-opus-5-5`). `--effort` 는 오류 없이 받아들여지지만 init 에 값으로 찍히지는 않는다(`per_turn_effort_active: true` 만).
- ⑤ **툴 호출 이벤트.** 한 줄이 JSON 하나. 호출: `type=="assistant"` → `message.content[]` 중 `type=="tool_use"` → `name`(`Write`/`Bash`/`Skill`/`Read`), `input.file_path`(Write), `input.command`(Bash), `input.skill`(Skill). 결과: `type=="user"` → `message.content[].type=="tool_result"`(`is_error`). 끝: `type=="result"` → `subtype`, `is_error`, `num_turns`, `duration_ms`, `total_cost_usd`, `permission_denials[]`. 그 밖에 `system`(`init`·`hook_started`·`hook_response`·`thinking_tokens`·`commands_changed`)과 `rate_limit_event` 가 섞여 나오므로 무시한다. Skill 호출은 `{"skill": "youtube-study-note"}` 로 오고 에러 없이 끝났다.
- ⑥ **사용자 SessionStart 훅이 끼어든다.** 기본 설정에서 `hook_response` 로 약 10KB(agent-skills) + 3.6KB(superpowers) 가 컨텍스트에 주입됐다. `--setting-sources project` 를 주면 둘 다 사라지고(SessionStart 응답 5건 → 2건, 남은 2건은 빈 값) 프로젝트 `PostToolUse` 훅은 그대로 돈다 — 재실측(`ms-spike-2`, sonnet, `--setting-sources project --permission-mode dontAsk`, `spike-project-hook.jsonl`)에서 Write 직후 Bash `git log -1 --oneline` 이 `48b3230 invest: 000000_spike2.html` 을 돌려줬고, 세션 뒤 워커 worktree 의 `git log -1` 도 같다(`spike-project-hook.gitlog.txt`). 훅의 커밋이 근거이고, stream-json 에는 PostToolUse 훅 이벤트가 따로 찍히지 않는다(`hook_event` 는 SessionStart 뿐) — 그러니 `stage_from_event` 로 훅 발화를 감지하려 하지 말고 worktree 의 `git log` 로 확인한다. 리모트 `ms-spike-2` 는 생기지 않았다. **워커에 `--setting-sources project` 를 쓴다.**

**확정 `ALLOWED_TOOLS`** (각각 `--allowedTools` 의 별도 인자):

```
Skill  Read  Write  Edit  Glob  Grep
Bash(.venv/bin/python scripts/transcript.py:*)
Bash(/Users/ymac/IdeaProjects/ai-projects/rich-to-be/.venv/bin/python scripts/transcript.py:*)
Bash(git status:*)  Bash(git log:*)  Bash(git diff:*)
```

(`Glob`·`Grep`·`git *` 항목은 이번에 호출해 보지 않았다 — 문법은 위 Bash 패턴과 같다.)

**확정 실행 인자**: `claude -p "<프롬프트>" --model <sonnet|opus> --effort <medium|high> --setting-sources project --permission-mode dontAsk --output-format stream-json --verbose --allowedTools <위 항목들>`, cwd 는 워커 worktree, stdin 은 `/dev/null`. `--verbose` 는 모든 실측에서 붙여 돌렸다(빼는 경우는 안 재봤다).

**`stage_from_event` 가 볼 경로**: `ev["type"]=="assistant"` → `ev["message"]["content"]` 순회 → `c["type"]=="tool_use"` → `c["name"]` 과 `c["input"].get("file_path"|"command"|"skill")`. 종료·실패 판정은 `ev["type"]=="result"` 의 `is_error` · `subtype` · `permission_denials`. 소요 시간은 sonnet 노트 한 줄 작업이 약 19초, 비용 약 $0.22 (SessionStart 주입 포함).
