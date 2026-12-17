---
name: morning-scan
description: 팔로우하는 경제 유튜브 채널 5곳(한경 코리아마켓·박곰희TV·박종훈의 지식한방·소수몽키·수페TV)에 지난 24시간 동안 새 영상이 올라왔는지 확인해 고정된 Artifact 페이지 한 장을 갱신한다. 사용자가 "모닝스캔", "경제유튜브", "스케줄러", "스케쥴러", "스케줄", "새 영상 올라왔어?", "채널 업로드 확인", "오늘 뭐 올라왔나", "morning scan" 이라고 하면 이 스킬을 쓴다. 유튜브는 "유투브", "유튭", "youtube" 로 써도 같다 (경제유투브, 경제유튭, 경제youtube). 유튜브 링크나 자막이 같이 오지 않는 것이 기준이다. "브리핑" 이 들어간 요청은 이 스킬이 아니라 news-briefing-digest 다. 영상 내용은 보지 않는다 — 특정 영상을 정리·요약하려면 youtube-study-note · news-briefing-digest 를 쓴다.
---

# 경제 채널 모닝스캔

영상 **내용**이 아니라 **목록**을 보는 스킬이다. 자막을 받지 않고 요약도 하지 않는다. 채널 5곳의 최근 업로드를 YouTube API 로 받아 규칙(라이브만 / 동영상만 / 쇼츠 제외)으로 거르고, 결과 HTML 을 정해진 Artifact 페이지에 덮어쓴다.

채널 목록과 규칙은 `scripts/scan.py` 의 `CHANNELS` 가 정본이다. 설명은 `references/rules.md`.

리포 루트는 `/Users/ymac/IdeaProjects/ai-projects/rich-to-be` 다. 이 스킬은 main 에서 그대로 돈다 (worktree 격리 예외, 아래 "지키는 것"). 아래 경로는 전부 루트 기준이고, `scan.py` 는 자기 위치에서 루트를 찾으므로 cwd 와 무관하다.

## 1. 수집

```sh
.venv/bin/python .claude/skills/morning-scan/scripts/scan.py
```

- API 키는 스크립트가 리포 루트 `.env` 의 `YOUTUBE_API_KEY` 를 직접 읽는다. **키를 프롬프트·출력·보고에 옮기지 않는다.** 샌드박스 안에서도 네트워크가 된다 (2026-09-04 실측).
- 성공하면 stdout 첫 줄이 `OK` 로 시작하고, 이어서 건수 요약 줄 · `->` 출력 경로 줄 · 새 영상 `-` 줄들 · 걸러낸 항목 `x` 줄들이 온다. 결과물은 `.work/morning-scan/morning-scan.html` (gitignore).
- **API 호출이 하나라도 실패하면 부분 결과 없이 통째로 끝난다** — stderr 에 `FAIL` 로 시작하는 줄, exit 1. 그러면 **여기서 멈춘다.** 발행하지 않고 그 줄을 그대로 사용자에게 보인다. 원인별 대처는 `references/rules.md` 트러블슈팅.

## 1½. bridge · runner 기동

노트를 병렬로 만들 준비다. 둘 다 세션과 분리된 프로세스로 뜨고 바로 돌아온다 (`run_in_background` 아님).

```sh
.venv/bin/python .claude/skills/morning-scan/scripts/bridge.py --detach
.venv/bin/python .claude/skills/morning-scan/scripts/runner.py start
```

- `bridge.py --detach` 는 stdout 첫 줄이 `OK` 면 된다. 이미 떠 있으면 그대로 `OK`. `FAIL` 이면 그 줄을 보고에 넣고 2 절로 간다 — 발행은 브리지와 무관하다.
- `runner.py start` 는 `OK  runner 시작` 또는 `OK  runner 이미 실행 중`.
- `CMUX_SURFACE_ID` 가 있을 때만 (iTerm 등 다른 터미널에선 건너뛴다) 오른쪽 패널에 연다:
  ```sh
  ~/.claude/skills/cmux-viewer-pane/scripts/cmux-view open http://127.0.0.1:47821/ --replace
  ```
  포트는 `scan.py` 의 `BRIDGE_PORT`. **파일 경로가 아니라 브리지 URL 로 열어야 버튼이 산다** — 페이지 JS 가 `/health` 로 브리지를 확인하고 그때만 버튼을 보인다.
- 패널 카드의 `정리하기` 버튼은 브리지에 작업 파일을 접수시킬 뿐이다. 터미널에 아무것도 타이핑하지 않는다. 실행은 runner 가 영상마다 worktree 에서 `claude -p` 워커를 띄워 병렬로 한다. 기본 스킬은 제목에 `모닝루틴` 이 있으면 다이제스트, 아니면 스터디 노트 (`scan.py` `DIGEST_TITLE_KEYWORDS`). 진행은 `http://127.0.0.1:47821/progress`.

Artifact 발행(2 절)은 그대로 한다. Artifact 쪽에선 외부 fetch 가 막혀 버튼이 자동으로 숨겨진다.

## 2. 발행

대상 페이지: `https://claude.ai/code/artifact/ffbc40d7-2ff8-4417-b958-7b31e5095fa9`

1. `Read` 툴로 `.work/morning-scan/morning-scan.html` 을 읽는다. 내가 만들지 않은 파일은 읽어야 발행할 수 있다는 Artifact 툴 규칙 때문이지, 내용을 검토하려는 게 아니다. `artifact-design` 스킬은 로드하지 않는다 — HTML 을 쓰는 게 아니라 옮기는 것이다.
2. Artifact 툴 `action: "read"` 로 대상 URL 을 한 번 읽는다. 기존 페이지를 갱신하려면 읽기가 먼저여야 한다. 돌아온 내용은 볼 필요 없다.
3. Artifact 툴로 발행한다 — `file_path` 는 `/Users/ymac/IdeaProjects/ai-projects/rich-to-be/.work/morning-scan/morning-scan.html`, `url` 은 대상 페이지, `description` 은 `팔로우하는 경제 유튜브 채널 5곳의 지난 24시간 업로드 목록`. `favicon` · `title` · `capabilities` 는 넘기지 않는다 (기존 값 유지, `<title>` 은 HTML 안에 있다). **HTML 은 완성본이다. 내용을 새로 만들거나 고치지 않는다.**
4. 발행 결과에 실린 URL 이 대상과 같으면 끝이다.

실패는 셋으로 가른다:

- **"읽지 않은 아티팩트" 거부 · 버전 충돌** — 페이지는 살아 있다. 2 를 다시 하고 3 을 한 번 더 한다. 절대 `force` 를 쓰지 않는다. 두 번째도 안 되면 FAIL 로 보고한다.
- **Artifact 툴 자체가 없다** (`claude -p` print 모드가 그렇다, 2026-09-04 실측 · 2026-12-15 claude 2.1.347 재확인) — `FAIL  Artifact 툴이 없는 세션이라 발행 못 함. 파일은 .work/morning-scan/morning-scan.html 에 있으니 대화 세션에서 /morning-scan` 으로 보고하고 끝낸다.
- **대상 페이지가 없거나 내 것이 아니다** — 이때만 `url` 없이 새 Artifact 로 발행한다 (`favicon: "📡"`). 보고 첫 줄은 `FAIL  대상 페이지 갱신 실패 → 새 페이지 <새 URL>` 이고, 이 파일의 "대상 페이지" 주소를 새 URL 로 `Edit` 한 뒤 그 변경을 커밋해 달라고 알린다 (`commit-note.sh` 훅은 `notes/` 만 커밋하므로 SKILL.md 는 손으로 커밋해야 한다).

## 3. 보고

정상이면: `scan.py` 의 stdout 을 그대로 옮긴다 (`OK` 줄 · 건수 줄 · 새 영상 `-` 줄들 · 걸러낸 `x` 줄들, 그리고 `·` 직전 업로드 줄과 번호 메뉴까지) 그리고 발행된 URL 한 줄. `->` 경로 줄은 뺀다. 페이지 내용을 다시 서술하지 않는다. 그다음 4 절로 곧장 간다 — 번호를 기다리지 않는다.

문제가 있었으면 첫 줄이 `FAIL` 로 시작한다 (1·2 절의 문구 그대로). scan.py 의 FAIL 이면 `references/rules.md` 트러블슈팅에서 맞는 항목 한 줄을 사용자에게 같이 전한다. **그리고 `PushNotification` 으로 그 FAIL 첫 줄을 보낸다** (`status: "proactive"`) — 자동 실행이라 사용자가 화면을 안 보고 있다. FAIL 이면 4 절로 가지 않는다.

## 4. 자동 정리 (사람 입력 없이)

보고 직후 **(정리됨) 표시가 없는 후보를 전부** 접수한다. 번호를 묻지 않는다:

```sh
.venv/bin/python .claude/skills/morning-scan/scripts/runner.py enqueue --auto
```

- 대상은 메뉴의 새 영상 · 직전 업로드 중 `(정리됨)` 이 없는 것 전부다. 형식·폴더는 후보의 기본값(`scan.py`). 이미 노트를 커밋한 영상(머지 실패로 PR 이 열려 있는 경우)은 `auto_text` 가 뺀다.
- 출력을 그대로 보여 준다. `접수 없음 · 새로 정리할 영상이 없다` 면 알림 없이 끝낸다.
- **접수가 하나라도 됐으면 곧바로 `PushNotification`** (`status: "proactive"`): `모닝스캔 노트 N건 정리 시작 · 진행: http://127.0.0.1:47821/progress` (N 은 접수된 건수). 접수 중 `건너뜀`·`실패` 줄이 있으면 문구 끝에 ` · 이상: <그 줄 요약>` 을 붙인다.
- 이어서 끝날 때까지 기다린다 — `run_in_background: true` 로:

```sh
.venv/bin/python .claude/skills/morning-scan/scripts/runner.py wait
```

runner 는 묶음이 끝나면 PR 을 열고, 제대로 만들어졌는지(OPEN · head 브랜치 · 충돌 없음) 확인한 뒤 **머지하고, Pages 배포가 끝날 때까지 본다** (최대 10분). 배포가 실패하면 `gh run rerun --failed` 를 한 번 한다. `wait` 는 그게 다 끝나면 한 줄을 찍는다 (`모닝스캔 노트 2/3건 완료 · PR <url> · 머지·배포 완료`, 최대 60분이면 `FAIL  …`). **그 줄을 `PushNotification` 으로 그대로 보내고** 대화에도 남긴다:

- 줄이 `이상 · ` 로 시작하면(노트 실패 · PR 실패 · 머지 실패 · 배포 실패/지연 · 재시도함) **이상 알림이다.** 재시도로 풀려 `머지·배포 완료 · 재시도함` 이어도 알림은 보낸다. 줄 그대로 보내고 문구를 순화하지 않는다.
- `FAIL` 이면 그것도 그대로 보낸다.
- 배포가 끝내 실패했거나 머지가 막혔으면, 알림을 보낸 뒤 대화에서 원인을 본다 (`gh run view <id> --log-failed` · `gh pr view <url>`). **코드·워크플로를 고치는 자동 수정은 하지 않는다** — 원인과 제안만 보고하고 사용자 승인을 받는다. 자동으로 하는 수정은 `batch.py` 의 일시 장애 재시도 하나뿐이다.

기다리는 동안 다른 요청이 오면 그대로 처리한다. 사용자가 번호를 직접 보내면(`2, 4 브리핑, 5 real-estate`) 그 **원문을 그대로** `runner.py enqueue "<원문>"` 에 넘긴다 — 모델이 번호를 해석하거나 고치지 않는다. 노트를 직접 쓰지 않는다 — 워커가 만든다.

## 지키는 것

- PR 은 `batch.finish` 가 `gh pr merge --merge` 로 바로 머지한다 (사람 승인 없음, 2026-12-17 사용자 결정). 머지·배포 이상은 macOS 알림(`모닝스캔 이상`)과 4 절의 푸시로 반드시 알린다 — 자동 재시도로 풀려도 알린다.
- 이 스킬은 `notes/` 를 쓰지 않으므로 worktree 격리 대상이 아니다 (`.claude/skill-worktree.sh` 의 `case` 예외). 격리되면 `.env` · `.venv` · `.work/` 가 없어 반드시 실패한다. 시작할 때 `git rev-parse --absolute-git-dir` 와 `git rev-parse --path-format=absolute --git-common-dir` 가 다르면 워크트리 안이다 — 멈추고 그렇게 보고한다.
- 새 영상이 있어도 자막을 받거나 내용을 요약하지 않는다. 그건 사용자가 다음에 링크를 주며 시키는 일이다.
- 채널·규칙·기준값을 바꾸려면 `scan.py` 를 고친다. 이 파일이나 references 에 목록을 복제하지 않는다. 고친 뒤 `--selftest` (`scan.py` · `bridge.py` · `jobs.py` · `runner.py` · `batch.py` 전부).
- bridge 는 127.0.0.1 전용이고 프로세스를 실행하지 않는다 — `jobs.enqueue` 로 작업 파일만 쓴다. 실행은 runner 만 한다. 접수 값은 스킬 2종·11자 영상 ID·폴더 3종 화이트리스트만 통과한다. 임의 텍스트나 다른 명령을 받는 기능을 추가하지 않는다.
- `/note` 는 요청 헤더 `X-Morning-Scan: 1` 이 있어야 접수한다 (없으면 403). 상태를 바꾸는 GET 이라 다른 웹페이지가 브라우저를 시켜 부르는 것(CSRF)을 막는 장치다 — 교차 출처에서 이 헤더를 붙이면 preflight 가 필요한데 bridge 는 OPTIONS 를 허용하지 않는다. 이 헤더를 빼거나 OPTIONS·`Access-Control-Allow-Headers` 를 열지 않는다.
- 사용자가 `tailscale serve` 로 `/`(bridge)와 `/jobs`(→ `/progress`)를 자기 tailnet 에 의도적으로 노출해 두었다. 원격에서는 진행 페이지만 쓸 수 있고, 패널 버튼은 보는 기기의 127.0.0.1 을 부르므로 원격에선 동작하지 않는다. 버그가 아니니 고치려 하지 않는다.
- runner 가 SIGTERM 으로 끝나도 워커(`claude -p`, 별도 세션)는 계속 돈다. 감시를 잃은 그 작업은 다음 `runner.py start` 의 recover 가 `실패 · runner 재시작` 으로 표시한다. runner 살아 있음은 PID 값이 아니라 `runner.pid` 의 flock 으로 판정한다.
- 매일 아침 9시는 launchd 가 `scripts/daily.sh` 로 cmux 에 "모닝스캔" 워크스페이스를 새로 만들고 대화형 `claude --remote-control 모닝스캔 --permission-mode auto /morning-scan` 을 띄워 이 스킬 전체를 돌린다 — 대화형이라 Artifact 가 갱신되고, 4 절이 (정리됨) 없는 영상을 알아서 전부 정리하므로 사용자는 아무것도 안 보내도 되고, 시작·완료·이상은 휴대폰 알림으로 받는다 (번호를 직접 보내 덮어쓸 수도 있다). 절차는 `references/schedule.md`.
