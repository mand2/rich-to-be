# 매일 아침 9시

손으로 쓸 때는 이 문서가 필요 없다 — 스킬을 부르면 된다.

## 흐름

```
09:00 launchd (com.morningscan.daily)
  → scripts/daily.sh
      → caffeinate -s -i(잠자기 방지) + -u(화면 켜 FullWake), tailscale 이 꺼져 있었으면 켠다 (켜져 있었으면 손대지 않는다)
      → claude auth status 로 로그인 확인 — 풀려 있으면 띄우지 않고 FAIL + 맥 알림
      → 어제의 "모닝스캔" cmux 워크스페이스를 닫는다 (description = morning-scan-daily 로 찾는다)
      → 새 "모닝스캔" 워크스페이스에서
          claude --remote-control 모닝스캔 --permission-mode auto /morning-scan
        → 대화형 Claude 가 스킬 전체를 돈다: 수집 → bridge·runner 기동 → Artifact 갱신 → 번호 메뉴
      → 5분 안에 결과 파일이 새로 안 써지면(만료된 로그인·권한 질문) FAIL + 맥 알림, 창은 남겨 둔다
세션 (사람 입력 없음)
  → runner.py enqueue --auto — (정리됨) 없는 후보 전부 접수 → PushNotification "N건 정리 시작"
  → 워커가 병렬로 노트 → PR 1개 → PR 확인(OPEN·충돌 없음) → 머지 → pages.yml 배포 확인 (실패하면 한 번 재시도)
  → 세션이 runner.py wait 로 기다렸다가 PushNotification → 휴대폰 알림 (이상이면 "이상 · …" 로 시작)
  (사용자가 앱에서 번호를 보내면 그 번호만 접수하는 수동 경로도 그대로 있다)
10:00 daily.sh (1시간 뒤)
  → runner.py wait 로 걸린 작업이 끝나기를 기다리고 5분 더 둔다
  → "모닝스캔" 워크스페이스를 닫는다(Remote Control 종료). tailscale 은 이 실행이 켠 경우에만 끈다
  → 오늘 PR 이 전부 머지되고 Pages 배포까지 끝났으면(PR 이 없었어도) 패널 서버(bridge)를 끈다 — 아니면 남겨 둔다
  → 스크립트 종료와 함께 caffeinate 해제
```

**왜 대화형 세션인가.** `claude -p` print 모드에는 Artifact 툴이 없다 (2026-09-04 실측, 2026-12-15 claude 2.1.347 재확인 — `ToolSearch` 로도 안 나온다). 그래서 launchd 가 직접 `claude -p` 로 발행할 수 없고, cmux 워크스페이스 안에 대화형 Claude 를 띄워 그 세션이 발행한다. `--remote-control` 이라 같은 세션에 Claude 앱으로 붙을 수 있고, 붙어 있을 때 `PushNotification` 이 휴대폰으로 간다.

**왜 로컬인가.** 클라우드 예약 작업은 무인 실행에서 외부 URL 호출에 사람 승인을 요구해서 매번 막혔다. 로컬은 그 절차가 없다. 대신 **9시에 맥이 깨어 있고 cmux 가 켜져 있어야 한다.**

**끈 뒤에는** 앱에서 세션에 붙을 수 없고, 패널 서버도 꺼져 있을 수 있다. tailscale 은 원래 켜 두었으면 그대로다. `tailscale up` 이 기본값 아닌 설정(예: `--accept-routes`) 때문에 거절되면, 오류가 알려 주는 옵션을 붙여 다시 켠다. 더 쓰려면 `daily.sh` 를 손으로 다시 돌린다 (`HOLD_SEC=7200` 처럼 시간을 바꿀 수 있다).

`daily.sh` 는 cmux·caffeinate·tailscale 과 `runner.py wait` 만 부른다. 키·토큰을 읽지 않는다 — `YOUTUBE_API_KEY` 는 세션 안의 `scan.py` 가 `.env` 에서 직접 읽는다.

## 준비 (한 번만)

### 1. launchd 에이전트 두 개

```sh
sed "s|__경로__|$(pwd)|g" .claude/skills/morning-scan/scripts/com.morningscan.daily.plist \
  > ~/Library/LaunchAgents/com.morningscan.daily.plist
sed -e "s|__경로__|$(pwd)|g" -e "s|__홈__|$HOME|g" .claude/skills/morning-scan/scripts/com.morningscan.runner.plist \
  > ~/Library/LaunchAgents/com.morningscan.runner.plist
mkdir -p .work/jobs/pending
launchctl load ~/Library/LaunchAgents/com.morningscan.daily.plist
launchctl load ~/Library/LaunchAgents/com.morningscan.runner.plist
```

- `com.morningscan.daily` — 매일 09:00 `daily.sh`.
- `com.morningscan.runner` — `.work/jobs/pending/` 에 파일이 생기면 `runner.py start`. runner 는 30분 유휴면 스스로 끝나므로, 오후에 패널 버튼을 눌러도 이게 다시 띄운다. 이미 떠 있으면 `start` 는 아무것도 안 한다 (flock). **이 파일이 `~/Library/LaunchAgents/` 에 있으면 bridge 는 runner 가 꺼져 있어도 접수한다** (`bridge.py` `RUNNER_AGENT`) — 지우면 예전처럼 409.

확인 / 즉시 실행 / 해제:

```sh
launchctl list | grep morningscan
launchctl start com.morningscan.daily
launchctl unload ~/Library/LaunchAgents/com.morningscan.daily.plist
```

plist 를 고친 뒤에는 반드시 `unload` → `load` 를 다시 해야 반영된다.

### 2. cmux 소켓을 비밀번호 모드로

cmux 기본값 `cmuxOnly` 는 cmux 안에서 띄운 프로세스만 받는다. launchd 가 부른 `daily.sh` 는 cmux 밖이라 `액세스 거부됨` 으로 막힌다 (2026-12-15 첫 9시 실행에서 실측 — cmux 안에서 손으로 돌린 테스트는 통과해서 못 잡았다). `~/.config/cmux/cmux.json` 에:

```jsonc
"automation": { "socketControlMode": "password", "socketPassword": "<openssl rand -hex 24>" },
```

cmux CLI 는 저장된 비밀번호를 알아서 쓰므로 `daily.sh` 는 고칠 게 없다. cmux 0.65.2 는 비밀번호를 `~/.local/state/cmux/socket-control-password`(600) 에서 읽고, 앱을 새로 켜면서 `cmux.json` 의 `socketPassword` 를 지울 수 있다 (2026-12-24 재부팅 뒤 파일 없이 지워져 12-25·26 이 `auth_required` 로 실패). 그러면 이 파일을 다시 만들거나 cmux 설정의 Automation 에서 비밀번호를 다시 넣는다. 확인은 cmux 밖에서 해야 한다 — `launchctl submit -l t -- /bin/sh -c 'cmux ping > ~/t.out 2>&1'` 뒤 `cat ~/t.out` · `launchctl remove t`.

### 3. 맥 깨우기

```sh
sudo pmset repeat wakeorpoweron MTWRFSU 09:00:00
pmset -g sched   # 확인
```

**09:00 정각에 깨운다.** 08:58 로 두었더니 시스템 잠자기가 1분이라 08:59:13 에 다시 잠들어 9시 실행이 놓쳤다 (2026-12-16 실측 — 다음 DarkWake 인 09:05 에야 돌았다). launchd 는 자는 동안 놓친 시각을 깨어나자마자 실행하므로 정각에 깨우면 바로 돈다. 그 뒤엔 `daily.sh` 의 `caffeinate -s -u` 가 붙잡는다 — `-s` 는 **전원 연결 시에만** 유효하니 9시엔 충전기에 꽂아 둔다.

하루 한 번 깨우는 것이라 배터리 영향은 없다. 덮개를 닫아 두면(외부 모니터 없이) 깨어도 금방 다시 잠들 수 있다.

### 4. 첫 실행 한 번

```sh
.claude/skills/morning-scan/scripts/daily.sh --dry-run   # 닫을 것·띄울 명령만 본다
.claude/skills/morning-scan/scripts/daily.sh             # 실제로 띄운다
```

처음 auto 모드로 뜨면 "Teach auto mode about your environment?" 창이 한 번 뜬다. 이 창이 떠 있으면 앱에서 보낸 메시지가 막히니 `Don't show again` 을 고른다.

## 문제가 생기면

먼저 `.work/morning-scan/daily.log` (daily.sh 의 기록), 그다음 "모닝스캔" 워크스페이스 화면.

**`FAIL  cmux 응답 없음`** — 괄호 안이 `액세스 거부됨` 이면 준비 2 (소켓 모드). `auth_required` · `no socket password is configured` 면 비밀번호가 사라진 것이다 (준비 2). 9시에 cmux 앱이 꺼져 있으면 `daily.sh` 가 켠다. 고친 뒤 `launchctl start com.morningscan.daily`.

**맥 알림 "Claude 로그인이 풀려 있어…"** — 터미널에서 `claude` 를 열어 `/login`, 그다음 `launchctl start com.morningscan.daily`. 로그인이 없으면 휴대폰 알림은 못 보내므로 맥 화면에만 뜬다.

**맥 알림 "스캔을 못 끝냈다"** — 저장된 로그인은 있지만 서버에서 만료됐거나, 권한 질문에서 멈췄거나, 수집이 FAIL 로 끝났다. "모닝스캔" 창에서 `/login` 하거나 질문에 답하면 그 자리에서 이어진다.

**워크스페이스는 떴는데 Claude 가 멈춰 있다** — 권한 질문이나 위의 auto 모드 안내 창이다. 화면에서 고르거나, 반복되면 `.claude/settings.json` 권한을 본다.

**앱에서 세션이 자꾸 끊긴다 / 워커가 한 단계에서 오래 멈춘다** — 맥이 잠들었다 깨기를 반복한다. `pmset -g log | grep -E " (Sleep|DarkWake) "` 에 `Maintenance Sleep` 이 몇십 초 간격으로 찍히면 그것이다. 충전기 연결과 `daily.sh` 의 `caffeinate -s` 를 확인한다.

**앱에서 "모닝스캔" 세션이 안 보인다** — Remote Control 로그인 상태다. 워크스페이스 화면 맨 위에 `/remote-control is active` 줄이 있어야 한다.

**launchd 가 안 도는 것 같다** — `.work/morning-scan/launchd.err.log`. 비어 있으면 실행이 안 된 것이니 `launchctl list | grep morningscan` 으로 등록 상태와 plist 의 경로를 본다.

**번호를 보냈는데 아무것도 안 돈다** — `.work/jobs/launchd.err.log` 와 `http://127.0.0.1:47821/progress`. `runner.py start` 를 손으로 한 번 부른다.

수집 단계 오류는 `rules.md` 의 트러블슈팅.
