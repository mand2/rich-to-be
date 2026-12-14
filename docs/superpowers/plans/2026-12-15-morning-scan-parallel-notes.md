# 모닝스캔 병렬 노트 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 모닝스캔 뒤 번호로 고른 영상(또는 패널 버튼)을 영상마다 `claude -p` 워커로 병렬 처리하고, 진행은 `127.0.0.1:47821/progress` 로 보며, 다 끝나면 PR 1개로 모은다. 노트 파일명 날짜는 방송일로 바꾼다.

**Architecture:** 작업 큐 계약(`jobs.py`)을 가운데 두고, 쓰는 쪽(bridge `/note`, `runner.py enqueue`)과 실행하는 쪽(`runner.py serve`)을 나눈다. bridge 는 HTTP 만 받고 파일만 쓴다. runner 는 세션과 분리된 프로세스로 worktree 를 만들고 `claude -p` 를 최대 3개 돌린다. 실행 중·대기가 0이 되면 `batch.py` 가 성공 건을 cherry-pick 해 PR 1개를 연다.

**Tech Stack:** Python 3 표준 라이브러리만 (기존 `scan.py`·`bridge.py` 와 같음), POSIX sh, git, gh, `claude` CLI, osascript.

**Spec:** `docs/superpowers/specs/2026-12-15-morning-scan-parallel-notes-design.md`

## Global Constraints

- Python 은 `.venv/bin/python`. 외부 패키지는 추가하지 않는다.
- 테스트는 각 스크립트의 `--selftest`(PASS/FAIL 줄 출력, 실패 시 exit 1)와 `scripts/*.test.sh`. 테스트 프레임워크는 두지 않는다 (CLAUDE.md).
- 새 스크립트는 `.claude/skills/morning-scan/scripts/` 에 둔다 (morning-scan 만 쓰므로).
- 포트 `47821` (`scan.BRIDGE_PORT`). 127.0.0.1 에만 묶는다.
- 작업 디렉토리: `.work/jobs/` — `pending/`, `logs/`, `state.json`, `counter.json`, `runner.pid`, `bridge.pid`.
- 화이트리스트: skill ∈ {`youtube-study-note`, `news-briefing-digest`}, video_id `^[A-Za-z0-9_-]{11}$`, folder ∈ {`invest`, `real-estate`, `morning-routine`}. `self-study` 는 거부한다.
- 워커 브랜치는 `ms-{yyMMdd}-{#}` (KST 날짜, 하루 안에서 이어지는 정수). PR 브랜치는 `ms-{yyMMdd}-pr{n}`. worktree 는 `.claude/worktrees/<브랜치>`.
- 동시 실행 3, 워커 제한 시간 1200초, runner 유휴 종료 1800초, bridge 유휴 종료 1800초(runner 가 꺼져 있고 요청이 없을 때), 후보 목록 유효기간 24시간, 실패한 worktree 보관 7일.
- 모델: `news-briefing-digest` → `--model sonnet --effort medium`, `youtube-study-note` → `--model opus --effort high`.
- 의도적으로 한계를 안고 가는 상수에는 `ponytail:` 주석(어디서 온 값인지, 언제 재조정하는지)을 붙인다.
- 외부에서 온 문자열(title, channel, 입력 원문)을 명령 인자나 셸에 넣지 않는다. 프로세스는 항상 인자 리스트로 실행한다 (`shell=False`).

## Review Focus

- runner 가 워커 실행 중에 죽은 경우(맥 재부팅, kill): 다음 기동 때 `state.json` 의 실행 중 항목이 영원히 "작성 중"으로 남으면 안 된다 → `실패 · runner 재시작` 으로 정리한다. (Task 7 테스트)
- 버튼과 터미널 입력이 동시에 들어오는 경우: 번호가 겹치거나 같은 영상이 두 번 접수되면 안 된다 → 카운터 flock + 대기 파일까지 보는 중복 검사. (Task 3 테스트)
- 범위 밖 번호, 모르는 단어, 이전 스캔의 후보 목록: 엉뚱한 영상이 돌면 안 된다 → 오류 줄을 내고 건너뛴다, 24시간이 지난 목록은 거부한다. (Task 5 테스트)
- 오프라인이거나 `git fetch`·`worktree add` 가 실패하는 경우: runner 가 죽지 않고 그 건만 `실패 · worktree 생성 실패` 로 처리한다. (Task 7 테스트)
- `gh` 인증 만료, 푸시 거부: 워커 브랜치를 지우지 않고 `PR 실패(사유)` 를 남겨 손으로 복구할 수 있어야 한다. (Task 8 테스트)

---

## File Structure

| 파일 | 책임 | 상태 |
|---|---|---|
| `.claude/skills/morning-scan/scripts/jobs.py` | 큐 계약: 경로 상수, 검증, 카운터, 원자적 쓰기, 접수(enqueue), 상태 읽기, PID 생존 확인 | 신규 |
| `.claude/skills/morning-scan/scripts/runner.py` | CLI `enqueue` / `start` / `serve`. 입력 파싱, 워커 실행·감시·단계 판정, 시간 초과, 유휴 종료 | 신규 |
| `.claude/skills/morning-scan/scripts/batch.py` | 묶음 완료 시 추가만 했는지 검사, cherry-pick(+파일명 `-2`), 푸시, PR, 정리, 알림 | 신규 |
| `.claude/skills/morning-scan/scripts/progress.html` | `/progress` 페이지(정적, `/state.json` 폴링) | 신규 |
| `.claude/skills/morning-scan/scripts/scan.py` | 후보 목록 `candidates.json`, 직전 업로드 stdout 줄, 번호 메뉴, 정리됨 판정, 직전 업로드 버튼 | 수정 |
| `.claude/skills/morning-scan/scripts/template.html` | 버튼 JS: `/note` 응답(접수 번호), 폴더 드롭다운, runner-down 문구 | 수정 |
| `.claude/skills/morning-scan/scripts/bridge.py` | `cmux send` 제거, `/note`→`jobs.enqueue`, `/progress`, `/state.json`, `/health` runner 상태, `--detach`, 유휴 종료 | 수정 |
| `scripts/commit-note.sh` (+`.test.sh`) | `ms-*` 브랜치는 커밋만 | 수정 |
| `scripts/prune-note-worktrees.sh` (+`.test.sh`) | `ms-{yyMMdd}-{#}` 는 7일 지나면 정리 | 수정 |
| `.claude/skills/{youtube-study-note,news-briefing-digest}/SKILL.md`, `CLAUDE.md` | 파일명 날짜 = 방송일, 에이전트 예외, ms-* 분기, runner 설명 | 수정 |
| `.claude/skills/morning-scan/SKILL.md` | 1½ 절 기동, 4 절 고르기, 지키는 것 | 수정 |

---

### Task 1: `claude -p` 워커 실측

코드 없이 설계 7절의 실측 ①~⑥ 을 확인하고 결과를 spec 에 적는다. 이후 Task 6 의 `ALLOWED_TOOLS` 와 실행 인자가 여기서 확정된다.

**Files:**
- Modify: `docs/superpowers/specs/2026-12-15-morning-scan-parallel-notes-design.md` (끝에 `## 9. 실측 결과` 추가)

**Interfaces:**
- Produces: 확정된 `ALLOWED_TOOLS` 목록 문자열, `claude -p` 인자 순서, stream-json 의 툴 호출 이벤트 모양(Task 6 의 `stage_from_event` 가 매칭할 필드 경로), 사용자 훅 간섭 여부와 필요 시 `--setting-sources project`.

- [ ] **Step 1: 임시 worktree 를 만든다**

Run: `git fetch -q origin main && git worktree add -b ms-spike-1 .claude/worktrees/ms-spike-1 origin/main && ln -s "$PWD/.venv" .claude/worktrees/ms-spike-1/.venv`
Expected: worktree 생성.

- [ ] **Step 2: 훅·권한·stream-json 을 한 번에 본다**

`.claude/worktrees/ms-spike-1` 을 cwd 로 두고 실행한다:
`claude -p "notes/invest/000000_spike.html 에 <h1>spike</h1> 한 줄을 Write 툴로 써라. 그다음 .venv/bin/python scripts/transcript.py --selftest 를 Bash 로 돌려라. 그다음 /Users/ymac/IdeaProjects/ai-projects/rich-to-be/.venv/bin/python scripts/transcript.py --selftest 도 돌려라." --model sonnet --effort medium --output-format stream-json --verbose --allowedTools "Write" "Bash(.venv/bin/python scripts/transcript.py:*)" > /tmp/spike.jsonl`
Expected 기록 항목: ① `git log -1` 에 `invest: 000000_spike.html` 커밋이 있는가(PostToolUse 훅) ② 출력에 "main 워크트리다" 지시가 없는가(skill-worktree 훅 미동작) ③ 상대경로 Bash 는 허용, 절대경로는 거부되는가 → 절대경로 패턴 형식 확정 ④ `--effort`·`--model` 이 init 이벤트에 반영되는가 ⑤ 툴 호출 이벤트의 JSON 경로(예: `type=="assistant"` → `message.content[].type=="tool_use"` → `name`, `input.command`/`input.file_path`) ⑥ SessionStart 사용자 훅 출력(superpowers 주입 등)이 끼어드는가. 아직 `ms-*` 분기가 없으므로 이 커밋은 푸시·PR 이 시도될 수 있다 — `PATH` 에서 `gh` 를 가리고 돌리거나 리모트에 `ms-spike-1` 이 생기면 지운다.

- [ ] **Step 3: Skill 툴이 `-p` 에서 도는지 본다**

같은 worktree 에서 `claude -p "Skill 툴로 youtube-study-note 를 불러 SKILL.md 첫 절 제목만 출력하고 멈춰라" --allowedTools "Skill" "Read" --output-format stream-json --verbose`.
Expected: Skill 호출 이벤트가 보이고 에러 없이 끝난다.

- [ ] **Step 4: 결과를 spec 에 적고 정리한다**

spec 끝에 `## 9. 실측 결과 (2026-12-15)` — ①~⑥ 각 한 줄, 확정 `ALLOWED_TOOLS`, `stage_from_event` 가 볼 필드 경로. 그다음 `git worktree remove --force .claude/worktrees/ms-spike-1 && git branch -D ms-spike-1` (리모트에 생겼으면 `git push origin :ms-spike-1`).

- [ ] **Step 5: Commit**

```bash
git add docs/superpowers/specs/2026-12-15-morning-scan-parallel-notes-design.md
git commit -m "docs: claude -p 워커 실측 결과"
```

---

### Task 2: 노트 파일명 날짜 = 방송일

**Files:**
- Modify: `.claude/skills/youtube-study-note/SKILL.md:117`
- Modify: `.claude/skills/news-briefing-digest/SKILL.md:90`
- Modify: `CLAUDE.md:3`, `CLAUDE.md:37`
- (확인) `.claude/skills/*/references/rules.md` — grep 결과 같은 문장 없음. 있으면 같이 고친다.

**Interfaces:**
- Produces: 두 스킬의 파일명 규칙 문장 (Task 6 워커 프롬프트가 의존하지 않음 — 스킬이 스스로 따름).

- [ ] **Step 1: 두 SKILL.md 의 파일명 문장을 바꾼다**

새 문장(두 파일 동일): `파일명은 `notes/<폴더>/{yyMMdd}_<슬러그>.html` 이다 — 날짜는 **영상 방송일(KST)** 이다. `.work/<video_id>/meta.json` 의 `upload_date` 를 쓴다. 비어 있으면 노트를 만드는 오늘 날짜를 쓰고 헤더에 `(방송일 미확인 — 작성일 기준 파일명)` 을 적는다. 같은 경로에 파일이 이미 있으면 슬러그 끝에 `-2`, `-3` 을 붙여 새 파일로 쓴다 — 기존 노트를 덮어쓰지 않는다. 2026-12-15 이전 노트는 작성일 기준 파일명 그대로 둔다.`

- [ ] **Step 2: CLAUDE.md 두 곳을 바꾼다**

`:3` 의 `(날짜는 노트를 만든 날, 영상 방송일이 아니다)` → `(날짜는 영상 방송일 KST — 2026-12-15 이전 노트는 작성일 기준으로 남아 있다)`. `:37` 파이프라인 블록은 그대로 둔다(형식만 표기).

- [ ] **Step 3: 확인**

Run: `grep -rn "노트를 만든 날\|노트를 만드는 오늘 날짜" CLAUDE.md .claude/skills/`
Expected: 방송일이 비었을 때의 폴백 문장 외에는 출력 없음.

- [ ] **Step 4: Commit**

```bash
git add CLAUDE.md .claude/skills/youtube-study-note/SKILL.md .claude/skills/news-briefing-digest/SKILL.md
git commit -m "docs: 노트 파일명 날짜를 방송일로 — 기존 노트는 그대로"
```

---

### Task 3: `jobs.py` — 큐 계약

**Files:**
- Create: `.claude/skills/morning-scan/scripts/jobs.py`

**Interfaces:**
- Consumes: `scan.ROOT`, `scan.KST`.
- Produces:
  - 상수 `JOBS_DIR, PENDING_DIR, LOGS_DIR, STATE_PATH, COUNTER_PATH, RUNNER_PID, BRIDGE_PID: Path`, `CANDIDATES_PATH = ROOT/".work/morning-scan/candidates.json"`, `SKILLS: tuple[str, ...]`, `FOLDERS: tuple[str, ...]`, `STAGES = ("대기", "자막 받는 중", "작성 중", "커밋됨", "실패", "PR 열림")`.
  - `class JobError(Exception)`
  - `validate(job: dict) -> dict` — 필수 키 `video_id, skill, folder`, 선택 `title, channel, source`. 화이트리스트를 벗어나면 `JobError`. 정규화된 새 dict 를 돌려준다.
  - `kst_today(now: datetime | None = None) -> str` — `yyMMdd`
  - `branch_name(today: str, n: int) -> str` — `f"ms-{today}-{n}"`
  - `next_number(today: str, path: Path = COUNTER_PATH) -> int` — `fcntl.flock` 아래에서 읽고 +1 후 쓴다. 날짜가 바뀌면 1.
  - `write_json_atomic(path: Path, obj) -> None` — 같은 디렉토리 임시 파일 + `os.replace`.
  - `read_json(path: Path, default)`
  - `in_flight(video_id: str, state: dict, pending_dir: Path = PENDING_DIR) -> str | None` — 대기 파일이나 state 의 `대기/자막 받는 중/작성 중` 항목에 같은 영상이 있으면 그 브랜치 이름.
  - `enqueue(job: dict, now: datetime | None = None, *, state_path=STATE_PATH, pending_dir=PENDING_DIR, counter_path=COUNTER_PATH) -> str` — validate → in_flight 면 `JobError(f"이미 진행 중 · {branch}")` → 번호 → `pending/<branch>.json` 원자적 쓰기(`branch`, `created` 포함) → 브랜치 이름 반환. 중복 검사와 번호 발급은 같은 flock 안에서 한다.
  - `pid_alive(pid_path: Path) -> bool` — 파일의 PID 에 `os.kill(pid, 0)`.

- [ ] **Step 1: selftest 를 먼저 쓴다** (`jobs.py --selftest`, 임시 디렉토리 사용)

```python
checks = [
  ("정상 검증", validate({"video_id": "j20BI5jMd7I", "skill": "youtube-study-note", "folder": "invest"})["folder"] == "invest"),
  ("self-study 거부", raises(lambda: validate({..., "folder": "self-study"}))),
  ("모르는 스킬 거부", raises(lambda: validate({..., "skill": "rm -rf"}))),
  ("셸 메타문자 videoId 거부", raises(lambda: validate({..., "video_id": "a;b$(x)`c`"}))),
  ("브랜치 이름", branch_name("261215", 4) == "ms-261215-4"),
  ("카운터 이어 가기", [next_number("261215", c) for _ in range(3)] == [1, 2, 3]),
  ("날짜 바뀌면 1", next_number("261216", c) == 1),
  ("KST 날짜", kst_today(datetime(2026, 12, 14, 15, 30, tzinfo=timezone.utc)) == "261215"),
  ("접수 → 대기 파일", (pend / "ms-261215-1.json").exists() after enqueue),
  ("대기 중 같은 영상 거부", "이미 진행 중 · ms-261215-1" in error_of(enqueue(same video))),
  ("state 의 작성 중 영상 거부", ...),
  ("커밋됨 영상은 다시 접수 허용", ...),
  ("동시 접수 8회 → 번호 중복 없음", len(set(results)) == 8),   # threading 으로 8개 동시 enqueue (영상 ID 서로 다름)
  ("죽은 PID", pid_alive(path with 999999) is False),
]
```

- [ ] **Step 2: 실패 확인** — Run: `.venv/bin/python .claude/skills/morning-scan/scripts/jobs.py --selftest` / Expected: 파일이나 함수가 없어 실패.

- [ ] **Step 3: 위 Interfaces 의 함수들을 구현한다.** flock 은 `COUNTER_PATH.with_suffix(".lock")` 하나를 enqueue 전체에 건다.

- [ ] **Step 4: 통과 확인** — 같은 명령 / Expected: 모든 줄 PASS, exit 0.

- [ ] **Step 5: Commit** — `git add .claude/skills/morning-scan/scripts/jobs.py && git commit -m "feat(morning-scan): jobs.py 작업 큐 계약"`

---

### Task 4: `scan.py` — 후보 목록 · 직전 업로드 줄 · 번호 메뉴

**Files:**
- Modify: `.claude/skills/morning-scan/scripts/scan.py` (`run()`, `render_quiet()`, selftest)

**Interfaces:**
- Consumes: 없음. scan.py 는 jobs 를 import 하지 않는다 (jobs 가 scan 을 import 하므로 순환을 피한다). 후보 목록은 `out_path.parent / "candidates.json"` 에 쓰고, 기본 경로에서는 이것이 `jobs.CANDIDATES_PATH`(`.work/morning-scan/candidates.json`)와 같은 파일이다.
- Produces:
  - `default_folder(skill: str, title: str) -> str` — 다이제스트이면서 `DIGEST_TITLE_KEYWORDS` 가 제목에 있으면 `"morning-routine"`, 아니면 `"invest"`.
  - `noted_ids(notes_dir: Path = ROOT / "notes") -> set[str]` — `notes/*/*.html` 에서 `watch?v=([A-Za-z0-9_-]{11})` 와 `youtu.be/(...)` 를 모은다.
  - `build_candidates(fresh: list, quiet: list, noted: set[str], now: datetime) -> dict` — `{"scan_id": now ISO, "items": [{"n", "section": "new"|"prev", "video_id", "title", "channel", "skill", "folder", "done": bool}]}`. 번호는 새 영상(최신순) 다음 직전 업로드(최신순).
  - `format_menu(cands: dict) -> str` — 설계 4.1 의 메뉴 그대로 (`1. 새 영상` / `2. 직전 업로드` / `  {n}) [브리핑|스터디 · 폴더]  채널: 제목   (정리됨)` / 마지막 안내 줄). 항목이 없으면 빈 문자열.
  - stdout: 기존 `x` 줄 뒤에 직전 업로드 `    · {채널} · {제목} · {ago} · {URL}` 줄들, 그다음 빈 줄과 `format_menu` 출력.
  - `run()` 이 `candidates.json` 을 `CANDIDATES_PATH`(또는 `--out` 옆)에 쓴다.
  - `render_quiet()` 의 행에 카드와 같은 `.actions` 블록과 `data-v` 를 추가한다 (Task 10 JS 가 같은 셀렉터로 잡는다).

- [ ] **Step 1: selftest 체크 추가 (실패하는 상태로)**

```python
("default_folder 모닝루틴", default_folder("news-briefing-digest", "… #모닝루틴") == "morning-routine"),
("default_folder 그 외", default_folder("youtube-study-note", "이란 전쟁") == "invest"),
("후보 번호: 새 영상 먼저", [i["video_id"] for i in cands["items"]][:1] == ["GqTNwCSiS_k"]),
("후보: 직전 업로드 4건 section=prev", sum(i["section"] == "prev" for i in cands["items"]) == 4),
("정리됨 판정", next(i for i in cands["items"] if i["video_id"] == "qXuK203LR5Y")["done"] is True),  # 임시 notes 에 qXuK203LR5Y 링크를 둔다
("메뉴 형식", "  1) [브리핑 · morning-routine]  한경 코리아마켓:" in menu and "(정리됨)" in menu),
("stdout 직전 업로드 줄", "    · 박종훈의 지식한방 · 이란 전쟁이 끝날 3가지 신호" in captured_stdout),
("candidates.json 기록", json.loads((tmp / "candidates.json").read_text())["items"]),
("조용한 채널 행에도 버튼", 'class="qrow" data-v="e3jLOQUfkyI"' in html and html.count('class="actions"') == 5),
```

- [ ] **Step 2: 실패 확인** — `.venv/bin/python .claude/skills/morning-scan/scripts/scan.py --selftest` / Expected: 새 체크 FAIL.

- [ ] **Step 3: 구현.** `run(key, out_path, now=None, notes_dir=ROOT/"notes")` 로 notes_dir 를 주입 가능하게 하고, candidates 는 `out_path.parent / "candidates.json"` 에 쓴다(selftest 가 tmp 로 받게). `render_quiet` 의 행은 `<a>` 전체 링크 대신 카드와 같은 오버레이 구조로 바꾼다 — 버튼이 링크 안에 중첩되면 안 되기 때문이다.

- [ ] **Step 4: 통과 확인** — 같은 명령 / Expected: 전부 PASS.

- [ ] **Step 5: Commit** — `git commit -am "feat(morning-scan): 후보 목록·직전 업로드 줄·번호 메뉴"`

---

### Task 5: `runner.py enqueue` — 터미널 입력 접수

**Files:**
- Create: `.claude/skills/morning-scan/scripts/runner.py` (이번 태스크는 `enqueue`·`start` 하위 명령과 파싱만)

**Interfaces:**
- Consumes: `jobs.enqueue`, `jobs.JobError`, `jobs.CANDIDATES_PATH`, `jobs.RUNNER_PID`, `jobs.pid_alive`.
- Produces:
  - `SKILL_WORDS = {"브리핑": "news-briefing-digest", "다이제스트": "news-briefing-digest", "스터디": "youtube-study-note"}`
  - `parse_selection(text: str, cands: dict) -> tuple[list[dict], list[str]]` — 쉼표로 나눈 항목마다 `번호 [형식] [폴더]` (순서 자유). 반환은 (job 목록, 오류 줄 목록). 빈 입력 / `없음` → `([], [])`. 같은 번호가 두 번 나오면 첫 항목만 쓴다.
  - `load_candidates(path: Path, now: datetime) -> dict` — 없거나 `scan_id` 가 24시간을 넘었으면 `JobError("후보 목록이 24시간을 넘었다 — 모닝스캔을 다시 돌려라")`.
  - `start_runner(spawn=subprocess.Popen) -> bool` — `pid_alive(RUNNER_PID)` 면 False. 아니면 `[sys.executable, __file__, "serve"]` 를 `start_new_session=True`, stdout/stderr → `.work/jobs/logs/runner.log` 로 띄우고 True.
  - CLI: `runner.py enqueue "<원문>"` → 확인 목록 출력(`  ms-261215-1  [스터디 · invest]  소수몽키: …`), 오류 줄(`  건너뜀: 7 — 목록에 없는 번호`), 끝줄 `접수 ms-261215-1~3 · 진행: http://127.0.0.1:47821/progress`. runner 가 꺼져 있으면 먼저 `start_runner()`. 접수 0건이면 `접수 없음`.
  - CLI: `runner.py start` → `start_runner()` 결과를 `OK  runner 시작` / `OK  runner 이미 실행 중` 으로 출력.

- [ ] **Step 1: selftest (실패 상태로)**

```python
c = {"scan_id": now_iso, "items": [ {n:1, skill:"news-briefing-digest", folder:"morning-routine", ...}, {n:2, skill:"youtube-study-note", folder:"invest", ...}, ... n:5 ]}
("번호만 → 기본값", parse_selection("2", c)[0][0]["skill"] == "youtube-study-note"),
("형식 덮어쓰기", parse_selection("4 브리핑", c)[0][0]["skill"] == "news-briefing-digest"),
("폴더 덮어쓰기", parse_selection("5 real-estate", c)[0][0]["folder"] == "real-estate"),
("순서 자유", parse_selection("real-estate 스터디 5", c)[0][0]["folder"] == "real-estate"),
("여러 건", [j["video_id"] for j in parse_selection("2, 4 브리핑, 5 real-estate", c)[0]] == [v2, v4, v5]),
("범위 밖 번호", parse_selection("7", c) == ([], ["7 — 목록에 없는 번호"])),
("모르는 단어", parse_selection("2 요약", c)[1] == ["2 요약 — 모르는 단어: 요약"]),
("self-study 거부", parse_selection("2 self-study", c)[1][0].endswith("self-study 는 이 경로에서 못 쓴다")),
("빈 입력·없음", parse_selection("", c) == ([], []) and parse_selection("없음", c) == ([], [])),
("24시간 지난 목록 거부", raises(lambda: load_candidates(old_path, now))),
("runner 살아 있으면 안 띄움", start_runner(spawn=boom) is False),   # RUNNER_PID 에 자기 PID
```

- [ ] **Step 2: 실패 확인** — `.venv/bin/python .claude/skills/morning-scan/scripts/runner.py --selftest` / Expected: FAIL.

- [ ] **Step 3: 구현** (`main(argv)` 하위 명령 분기, `--selftest`).

- [ ] **Step 4: 통과 확인** — 같은 명령 / Expected: PASS.

- [ ] **Step 5: Commit** — `git commit -m "feat(morning-scan): runner enqueue — 번호 입력 접수"` (파일 add 포함)

---

### Task 6: `runner.py` 워커 실행 계층 — 인자 · 프롬프트 · 단계 판정

**Files:**
- Modify: `.claude/skills/morning-scan/scripts/runner.py`

**Interfaces:**
- Consumes: Task 1 실측 결과(허용 패턴, 이벤트 필드 경로), `jobs.validate`.
- Produces:
  - `MODEL = {"news-briefing-digest": ("sonnet", "medium"), "youtube-study-note": ("opus", "high")}` (ponytail: 2026-12-15 사용자 결정, 비용·품질 보고 조정)
  - `ALLOWED_TOOLS: list[str]` — Task 1 확정값 (기본안: `Skill, Read, Write, Edit, Glob, Grep, Bash(.venv/bin/python scripts/transcript.py:*), Bash(<ROOT>/.venv/bin/python scripts/transcript.py:*), Bash(git status:*), Bash(git log:*), Bash(git diff:*)`).
  - `worker_prompt(job: dict) -> str` — 설계 3.4 프롬프트 + 파일명 규칙 한 줄("파일명 날짜는 방송일, 같은 이름이 있으면 -2"). 검증된 값만 끼운다.
  - `worker_argv(job: dict) -> list[str]` — `["claude", "-p", prompt, "--model", m, "--effort", e, "--output-format", "stream-json", "--verbose", "--allowedTools", *ALLOWED_TOOLS]` (+ Task 1 에서 필요하다고 나온 `--setting-sources project`).
  - `stage_from_event(event: dict, current: str) -> str` — 툴 호출이 `transcript.py` 를 부르면 `자막 받는 중`, `Write` 의 `file_path` 가 `notes/` 로 시작하면 `작성 중`. 그 밖에는 `current`. 단계는 뒤로 가지 않는다(`STAGES` 순서).
  - `failure_reason(events: list[dict], exit_code: int) -> str` — `transcript.py` 툴 결과에 `FAIL` 과 자막 관련 문구가 있으면 `자막 없음`, 아니면 마지막 `result` 이벤트 텍스트의 마지막 줄, 없으면 `exit {code}`.

- [ ] **Step 1: selftest 추가 (실패 상태로)** — Task 1 에서 저장한 실제 `/tmp/spike.jsonl` 에서 이벤트 3~4개를 골라 selftest 안에 리터럴로 넣는다.

```python
("다이제스트는 sonnet/medium", worker_argv(dj)[worker_argv(dj).index("--model") + 1] == "sonnet" and "medium" in worker_argv(dj)),
("스터디는 opus/high", ...),
("프롬프트에 폴더 고정", "notes/real-estate/" in worker_prompt(j_re) and "self-study" in worker_prompt(j_re)),
("인자에 제목 없음", all(j["title"] not in a for a in worker_argv(j))),   # 제목은 프롬프트에도 안 넣는다
("transcript 호출 → 자막 단계", stage_from_event(EV_TRANSCRIPT, "대기") == "자막 받는 중"),
("notes Write → 작성 단계", stage_from_event(EV_WRITE_NOTE, "자막 받는 중") == "작성 중"),
("단계는 뒤로 안 감", stage_from_event(EV_TRANSCRIPT, "작성 중") == "작성 중"),
("자막 없음 사유", failure_reason([EV_TRANSCRIPT_FAIL], 1) == "자막 없음"),
```

- [ ] **Step 2: 실패 확인 / Step 3: 구현 / Step 4: 통과 확인** — `runner.py --selftest`.

- [ ] **Step 5: Commit** — `git commit -am "feat(morning-scan): 워커 인자·프롬프트·단계 판정"`

---

### Task 7: `runner.py serve` — 스케줄링 · worktree · 시간 초과 · 유휴 종료

**Files:**
- Modify: `.claude/skills/morning-scan/scripts/runner.py`

**Interfaces:**
- Consumes: Task 3 의 jobs 함수, Task 6 의 `worker_argv`/`stage_from_event`/`failure_reason`, Task 8 의 `batch.finish(state, today) -> dict`(이 태스크에서는 주입받은 가짜로 테스트).
- Produces:
  - 상수 `MAX_PARALLEL = 3`, `TIMEOUT_SEC = 1200`, `IDLE_EXIT_SEC = 1800`, `POLL_SEC = 1.0` (각 ponytail 주석).
  - `class Runner` — `__init__(self, *, git, spawn, clock, finish, root=ROOT)`; `recover(self) -> None`; `tick(self) -> bool` (계속 돌면 True, 유휴 종료면 False).
  - state.json 스키마: `{"jobs": {branch: {"branch", "video_id", "title", "channel", "skill", "folder", "source", "stage", "created", "started", "ended", "reason", "note", "log"}}, "batches": [{"pr_branch", "url", "branches", "skipped", "ended"}]}`.
  - `recover()`: 기동 때 stage 가 `자막 받는 중/작성 중` 인데 프로세스가 없는 항목 → `실패`, reason `runner 재시작`.
  - `tick()`: (1) `pending/*.json` 을 이름의 번호 순으로 읽어 `jobs.validate` → state 에 `대기` 로 옮기고 파일 삭제(검증 실패는 `실패`·사유). (2) 실행 중 < 3 이면 `대기` 를 번호 순으로 시작 — `git fetch -q origin main` → `git worktree add -b <branch> .claude/worktrees/<branch> origin/main` → `.venv` 링크 → `spawn(worker_argv(job), cwd=wt, stdout=로그파일 append, start_new_session=True)`. git 실패면 `실패 · worktree 생성 실패`. (3) 실행 중 프로세스의 새 로그 줄을 읽어 `stage_from_event`. (4) 종료한 프로세스: `git -C wt log origin/main..HEAD --oneline` 이 비어 있지 않고 exit 0 이면 `커밋됨`(+ `note` = 추가된 파일 경로), 아니면 `실패`·`failure_reason`. (5) `clock() - started > TIMEOUT_SEC` → `os.killpg` → `실패 · 시간 초과 (20분)`. (6) 대기·실행 중이 0 이고 아직 묶음에 안 들어간 `커밋됨`/`실패` 가 있으면 `finish(state, today)` 를 부르고 결과를 `batches` 에 추가. (7) 할 일 없음이 `IDLE_EXIT_SEC` 이어지면 False.
  - `serve()`: `RUNNER_PID` 기록 → `recover()` → `while tick(): sleep(POLL_SEC)` → PID 파일 삭제.

- [ ] **Step 1: selftest 추가 (실패 상태로)** — `git`·`spawn`·`clock`·`finish` 를 가짜로 주입하고 tmp 의 jobs 디렉토리를 쓴다.

```python
("대기 5건 → 동시 3개만 시작", len(fake_spawn.calls) == 3 after tick),
("하나 끝나면 4번째 시작 (번호 순)", fake_spawn.calls[3].cwd.endswith("ms-261215-4")),
("커밋 있고 exit 0 → 커밋됨", state["jobs"]["ms-261215-1"]["stage"] == "커밋됨"),
("커밋 없음 → 실패", ...),
("1201초 → 시간 초과", st["reason"] == "시간 초과 (20분)" and fake_killpg.called),
("worktree 실패 → 그 건만 실패, runner 계속", st["reason"] == "worktree 생성 실패" and runner.tick() is True),
("모두 끝나면 finish 1회", fake_finish.calls == 1),
("묶음 뒤 새 접수 → 다음 묶음", fake_finish.calls == 2 after second wave),
("재시작 복구", recovered["stage"] == "실패" and recovered["reason"] == "runner 재시작"),
("1800초 유휴 → 종료", runner.tick() is False),
("검증 실패 대기 파일 → 실패 기록", ...),
```

- [ ] **Step 2: 실패 확인 / Step 3: 구현 / Step 4: 통과 확인** — `runner.py --selftest`.

- [ ] **Step 5: Commit** — `git commit -am "feat(morning-scan): runner serve — 동시 3·시간 초과·복구·유휴 종료"`

---

### Task 8: `batch.py` — PR 1개로 모으기

**Files:**
- Create: `.claude/skills/morning-scan/scripts/batch.py`

**Interfaces:**
- Consumes: state 스키마(Task 7), `jobs.ROOT`.
- Produces:
  - `added_only(name_status: str) -> tuple[bool, list[str]]` — `git diff --name-status` 출력에서 `notes/*/*.html` 이 전부 `A` 면 (True, 추가 파일 목록). `M`/`D`/`R` 이 하나라도 있으면 (False, 목록).
  - `pr_number(today: str, git) -> int` — 로컬·리모트 `ms-{today}-pr*` 의 최대 n + 1.
  - `finish(state: dict, today: str, *, git, gh, notify, root=ROOT) -> dict` — 반환 `{"pr_branch", "url", "branches": [포함], "skipped": [[branch, reason]], "ended"}`. 순서: (1) 이번 묶음의 `커밋됨` 각각에 `added_only(git diff --name-status origin/main..<branch>)` — False 면 skipped `기존 노트를 덮어씀`. (2) 남은 게 없으면 PR 없이 알림만 보내고 반환. (3) PR 브랜치 worktree 를 origin/main 에서 만든다. (4) 번호 순으로 `cherry-pick`. add/add 충돌이면 `cherry-pick --abort` → `cherry-pick --no-commit` → 충돌 파일을 `<stem>-2.html`(있으면 -3…)로 `git mv` 하고 원래 쪽은 PR 브랜치 버전으로 복원 → `git commit -C <sha>`. 그래도 실패하면 abort 하고 skipped `파일명 충돌`. (5) `git push -u origin <pr_branch>` → `gh pr create --base main --head <pr_branch> --title "notes: 모닝스캔 {k}건 ({today})" --body <pr_body>`. (6) 성공하면 포함된 워커 worktree·로컬 브랜치와 PR worktree 를 삭제한다(PR 브랜치 자체는 남긴다 — prune 이 머지 후 치운다). 실패하면 아무것도 지우지 않고 `url=None`, `error=<사유>`. (7) `notify("모닝스캔 노트", f"성공 {k} · 실패 {f}{사유요약} · {url}")`.
  - `pr_body(included: list[dict], skipped: list, failed: list[dict]) -> str` — 워커 번호·노트 경로·채널/제목 표, 실패 건·사유.
  - `osascript_notify(title: str, msg: str) -> None` — `["osascript", "-e", f'display notification {json.dumps(msg)} with title {json.dumps(title)}']`.

- [ ] **Step 1: selftest (실패 상태로)** — 임시 bare 리모트와 진짜 git 으로 돌린다(`commit-note.test.sh` 방식을 Python 으로). `gh` 와 `notify` 는 가짜.

```python
("A 만 → 통과", added_only("A\tnotes/invest/261214_x.html")[0] is True),
("M 섞이면 거부", added_only("A\tnotes/a.html\nM\tnotes/invest/261214_한경-모닝루틴.html")[0] is False),
("PR 번호 이어 가기", pr_number("261215", git_with_branches(["ms-261215-pr1"])) == 2),
("두 워커 → PR 브랜치에 커밋 2개", log_count(origin, "ms-261215-pr1") == base + 2),
("add/add 충돌 → -2 로 이름 바꿔 포함", "notes/morning-routine/261214_한경-모닝루틴-2.html" in files(origin, pr)),
("덮어쓴 워커는 skipped", ["ms-261215-3", "기존 노트를 덮어씀"] in res["skipped"]),
("전부 실패 → PR 없이 알림", res["url"] is None and fake_gh.calls == [] and fake_notify.calls),
("push 실패 → 워커 브랜치 보존", branch_exists("ms-261215-1") and res["error"]),
("성공 → 워커 worktree 삭제", not wt_exists("ms-261215-1")),
("알림 문구", fake_notify.calls[-1][1].startswith("성공 2 · 실패 1")),
```

- [ ] **Step 2: 실패 확인** — `.venv/bin/python .claude/skills/morning-scan/scripts/batch.py --selftest` / Expected: FAIL.
- [ ] **Step 3: 구현.** git/gh 호출은 `subprocess.run(list, cwd=..., capture_output=True, text=True)` 래퍼를 주입받는다.
- [ ] **Step 4: 통과 확인** — 같은 명령 / Expected: PASS. 그다음 `runner.py --selftest` 도 다시 PASS 인지 확인한다 (`finish` 시그니처 일치).
- [ ] **Step 5: Commit** — `git add ...batch.py && git commit -m "feat(morning-scan): batch — 성공 건을 PR 1개로"`

---

### Task 9: `commit-note.sh` · `prune-note-worktrees.sh` 의 `ms-*`

**Files:**
- Modify: `scripts/commit-note.sh` (`case "$br" in worktree-agent-*)` 줄)
- Modify: `scripts/commit-note.test.sh`
- Modify: `scripts/prune-note-worktrees.sh`
- Modify: `scripts/prune-note-worktrees.test.sh`

**Interfaces:**
- Produces: `ms-*` 브랜치의 노트 Write → 커밋만(푸시·PR 없음). prune: `.claude/worktrees/ms-[0-9]{6}-[0-9]+` 는 브랜치 이름의 날짜가 오늘(KST)보다 7일 이상 전이면, 커밋 안 한 변경분이 없을 때 worktree·로컬 브랜치 삭제. `ms-*-pr*` 는 기존 MERGED 로직 그대로.

- [ ] **Step 1: 테스트 추가 (실패 상태로)** — `commit-note.test.sh` 에 에이전트 브랜치 블록과 같은 모양으로 `ms-261215-1` 케이스: 커밋됨, `on_origin refs/heads/ms-261215-1` 이면 FAIL. `prune-note-worktrees.test.sh` 에 `ms-261201-1`(오래됨 → 삭제), `ms-<오늘>-1`(최근 → 유지), 오래됐지만 더러운 worktree(유지) 케이스. 오늘 날짜는 테스트에서 `PRUNE_TODAY=261215` 환경변수로 고정한다 — 스크립트가 이 변수를 우선 읽게 한다.
- [ ] **Step 2: 실패 확인** — `sh scripts/commit-note.test.sh; sh scripts/prune-note-worktrees.test.sh` / Expected: 새 케이스 FAIL.
- [ ] **Step 3: 구현** — commit-note: `case "$br" in worktree-agent-*|ms-*) exit 0 ;; esac` 와 주석 한 줄. 단 `ms-*-pr*` 에서 노트 Write 는 일어나지 않는다고 주석에 적는다. prune: 날짜 비교는 `yyMMdd` 를 정수로 바꿔 7일 전 값과 비교하지 말고 `date -j -f %y%m%d` 로 epoch 로 바꿔 비교한다(macOS). ponytail 주석으로 7일의 출처를 남긴다.
- [ ] **Step 4: 통과 확인** — 같은 두 명령 / Expected: 끝까지 FAIL 줄 없음, exit 0.
- [ ] **Step 5: Commit** — `git commit -am "feat: ms-* 워커 브랜치는 커밋만, 7일 지난 실패분은 prune"`

---

### Task 10: `bridge.py` · `template.html` · `progress.html`

**Files:**
- Modify: `.claude/skills/morning-scan/scripts/bridge.py`
- Modify: `.claude/skills/morning-scan/scripts/template.html` (버튼 JS, 폴더 드롭다운 CSS)
- Create: `.claude/skills/morning-scan/scripts/progress.html`

**Interfaces:**
- Consumes: `jobs.enqueue`, `jobs.JobError`, `jobs.pid_alive`, `jobs.RUNNER_PID`, `jobs.BRIDGE_PID`, `jobs.STATE_PATH`, `jobs.CANDIDATES_PATH`.
- Produces:
  - 삭제: `find_cmux`, `command_for`, `send_to_terminal`, `read_target`, `TARGET_FILE`, `CMUX_FALLBACK`, `CMUX_SURFACE_ID` 검사.
  - `health_text(runner_up: bool) -> str` — `"ok morning-scan-bridge"` 또는 `"ok morning-scan-bridge runner-down"`.
  - `job_from_query(q: dict, cands: dict) -> dict` — `v, skill, folder` 를 받아 후보 목록에서 title/channel 을 채운다. 후보에 없는 영상이면 `JobError("후보 목록에 없는 영상")`. folder 생략 시 후보의 기본 폴더.
  - `GET /note?v=&skill=&folder=` → runner 꺼져 있으면 409 `{"ok": false, "error": "runner 꺼짐 · 모닝스캔을 다시 돌리세요"}`; 성공 200 `{"ok": true, "branch": "ms-261215-4"}`; JobError 400.
  - `GET /progress` → `progress.html`, `GET /state.json` → `STATE_PATH` 내용(없으면 `{"jobs": {}, "batches": []}`) + `"runner": bool`.
  - `--detach`: 이미 `/health` 가 응답하면 `OK  브리지 이미 실행 중`. 아니면 자기 자신을 `start_new_session=True` 로 띄우고 `OK  브리지 시작 http://127.0.0.1:47821/`. 자식은 `BRIDGE_PID` 를 쓰고, runner 가 꺼진 채 마지막 요청 이후 1800초가 지나면 `httpd.shutdown()`.
  - template.html JS: `/health` 텍스트에 `runner-down` 이 있으면 버튼 대신 `.actions` 자리에 `runner 꺼짐 · 모닝스캔을 다시 돌리세요` 를 표시한다. 스터디 노트 버튼 옆에 `<select class="folder">`(invest / real-estate). 다이제스트 버튼은 폴더를 보내지 않는다(후보 기본값). 성공하면 버튼 글자를 `접수 {branch} → 진행 보기`(링크 `/progress`)로 바꾼다. 셀렉터는 `.card, .qrow` 둘 다.
  - progress.html: 기존 template 의 색 토큰·글꼴을 그대로 쓴다. 2초마다 `/state.json` 을 읽어 행 = 번호 · 채널 · 제목 · 형식 · 단계 · 경과(mm:ss) · 사유/로그 경로 · 노트 경로. 맨 위에 runner 상태, 아래에 묶음(PR 링크·skipped). 정렬은 번호 순.

- [ ] **Step 1: selftest 교체 (실패 상태로)**

```python
("health 문구", health_text(True) == "ok morning-scan-bridge" and health_text(False).endswith("runner-down")),
("후보에서 제목 채움", job_from_query({"v": ["j20BI5jMd7I"], "skill": ["youtube-study-note"]}, cands)["title"].startswith("엔비디아")),
("후보에 없는 영상 거부", raises(lambda: job_from_query({"v": ["AAAAAAAAAAA"], ...}, cands))),
("folder 생략 → 기본 폴더", job_from_query(...)["folder"] == "morning-routine"),
("cmux 코드 없음", "cmux" not in Path(__file__).read_text().split("# ---- selftest")[0].lower().replace("cmux 패널", "")),
("HTTP: runner 꺼짐 → 409", status_of("/note?...") == 409),      # 임시 포트로 서버를 스레드에 띄운다
("HTTP: 접수 → 대기 파일 생성", status_of(...) == 200 and any(pending.glob("ms-*.json"))),
("HTTP: /state.json 에 runner 필드", "runner" in json.loads(get("/state.json"))),
("HTTP: /progress 200", status_of("/progress") == 200),
```

- [ ] **Step 2: 실패 확인** — `.venv/bin/python .claude/skills/morning-scan/scripts/bridge.py --selftest` / Expected: FAIL.
- [ ] **Step 3: 구현.** 서버는 테스트를 위해 `make_server(port, paths)` 로 경로들을 주입 가능하게 한다.
- [ ] **Step 4: 통과 확인** — `bridge.py --selftest` 와 `scan.py --selftest` (template 치환 체크) 둘 다 PASS.
- [ ] **Step 5: 브라우저 확인은 열기까지만** — `scan.py` 를 돌린 뒤 `bridge.py --detach` 를 하고, `cmux-view open http://127.0.0.1:47821/` 와 `/progress` 를 연다. 화면 확인은 사용자가 한다.
- [ ] **Step 6: Commit** — `git add ...bridge.py ...template.html ...progress.html && git commit -m "feat(morning-scan): bridge 는 접수만 — 진행 페이지, runner 상태, 폴더 선택"`

---

### Task 11: 스킬 문서 · CLAUDE.md · 메모리

**Files:**
- Modify: `.claude/skills/morning-scan/SKILL.md` (1½ 절, 3 절, 새 4 절, 지키는 것)
- Modify: `CLAUDE.md` (morning-scan 표 행, 공용 스크립트 문단의 morning-scan 스크립트 목록, commit-note 분기 문장, "예외는 slack-mention-notes 하나다" 절)
- Modify: 메모리 `morning-scan-bridge-approved.md`

**Interfaces:**
- Consumes: CLI 이름(`runner.py enqueue|start`, `bridge.py --detach`), URL `/progress`.

- [ ] **Step 1: SKILL.md**
  - 1½ 절 제목을 `## 1½. bridge · runner 기동` 으로 바꾸고, cmux 조건은 패널 열기에만 남긴다. 명령: `bridge.py --detach`, `runner.py start` (둘 다 `run_in_background` 아님, 바로 돌아온다). 패널 열기(cmux 일 때): `cmux-view open http://127.0.0.1:47821/ --replace`.
  - 3 절 보고: scan stdout 을 그대로 옮길 때 `·` 직전 업로드 줄과 번호 메뉴까지 포함한다. 끝줄은 "번호를 고르면 영상마다 별도 Claude 가 병렬로 노트를 만든다 · 진행: http://127.0.0.1:47821/progress".
  - 새 `## 4. 고르기`: 다음 사용자 메시지가 번호로 시작하는(숫자, 쉼표, 형식·폴더 단어만 있는) 선택 입력이면 그 **원문을 그대로** `.venv/bin/python .claude/skills/morning-scan/scripts/runner.py enqueue "<원문>"` 에 넘기고 출력을 그대로 보여 준다. 모델이 번호를 해석하거나 고치지 않는다. 노트를 직접 쓰지 않는다. `발행만` 모드는 이 절이 없다.
  - 지키는 것: bridge 화이트리스트 문장을 "bridge 는 프로세스를 실행하지 않는다 — `jobs.enqueue` 로 작업 파일만 쓴다. 실행은 runner 만 한다. 접수 값은 스킬 2종·11자 영상 ID·폴더 3종 화이트리스트만 통과한다." 로 바꾼다. 셀프테스트 목록에 `jobs.py`·`runner.py`·`batch.py` 추가.
- [ ] **Step 2: CLAUDE.md**
  - 표의 morning-scan 행: "카드의 정리하기 버튼이 이 터미널에 노트 스킬 명령을 넣는다" → "터미널에서 번호로 고르거나 패널 버튼을 누르면 영상마다 `claude -p` 워커가 병렬로 노트를 만들고, 다 끝나면 PR 1개로 모은다 (`/progress` 에서 진행 확인)".
  - 공용 스크립트 문단: morning-scan 스크립트 목록에 `jobs.py` · `runner.py` · `batch.py` · `progress.html` 추가, bridge 설명을 "접수만 하는 127.0.0.1 서버"로.
  - commit-note 분기 문장에 `ms-*`(모닝스캔 워커) 를 `worktree-agent-*` 옆에 추가.
  - "예외는 `slack-mention-notes` 하나다" → "예외는 둘이다 — `slack-mention-notes`(건당 worktree 서브에이전트)와 `morning-scan` 병렬 노트(건당 worktree `claude -p` 워커, 브랜치 `ms-{yyMMdd}-{#}`)." 격리 이유 문장은 그대로.
- [ ] **Step 3: 메모리** — `morning-scan-bridge-approved.md` 본문에 "2026-12-15: cmux send 경로 제거. bridge 는 작업 파일만 쓰고 실행은 runner(세션 분리 프로세스)가 한다 — 사용자가 권한 분리 구조로 승인" 한 단락 추가, description 갱신.
- [ ] **Step 4: 확인** — `grep -n "cmux send" CLAUDE.md .claude/skills/morning-scan/SKILL.md` / Expected: 없음 (역사 설명 문장 제외).
- [ ] **Step 5: Commit** — `git commit -am "docs: 모닝스캔 병렬 노트 — SKILL.md 고르기 절, CLAUDE.md 예외·분기"`

---

### Task 12: 통합 확인 (실제 영상 2건)

**Files:** 없음 (결과는 PR 과 진행 페이지)

- [ ] **Step 1: 모든 selftest** — Run: `for s in scan bridge jobs runner batch; do .venv/bin/python .claude/skills/morning-scan/scripts/$s.py --selftest || echo "FAIL $s"; done; sh scripts/commit-note.test.sh && sh scripts/prune-note-worktrees.test.sh` / Expected: FAIL 줄 없음.
- [ ] **Step 2: 실제 흐름** — 이 브랜치를 체크아웃한 리포 루트에서 `/morning-scan` → 메뉴에서 브리핑 1건 + 스터디 1건 번호 입력. Expected: `접수 ms-{오늘}-1~2`, `/progress` 에서 단계 진행, 20분 안에 둘 다 `커밋됨`, PR 1개 열림, macOS 알림 1회, 워커 worktree 삭제. 노트 파일명 날짜가 방송일이다.
- [ ] **Step 3: 패널 버튼 1건** — 버튼 → `접수 ms-{오늘}-3` → 별도 PR(`-pr2`). 
- [ ] **Step 4: runner 꺼짐 문구** — `kill $(cat .work/jobs/runner.pid)` 뒤 패널 새로고침 → 버튼 대신 "runner 꺼짐" 문구, `/note` 409.
- [ ] **Step 5: 결과 보고** — 열린 PR 링크 2개, 실패가 있었다면 사유. 테스트용 PR 을 머지할지는 사용자가 정한다.
