#!/usr/bin/env bash
# 모닝스캔 매일 아침 — launchd(com.morningscan.daily)가 부르는 진입점. 손으로 쓸 땐 스킬을 부르면 된다.
#
# cmux 에 "모닝스캔" 워크스페이스를 새로 만들고, 그 안에서 대화형 Claude 를 띄워 /morning-scan 을 돌린다.
# - 대화형이어야 Artifact 툴이 있다. print 모드(claude -p)에는 없다 (2026-09-04 실측, 2026-12-15 claude 2.1.347 재확인).
# - --remote-control 이라 Claude 앱에서 이 세션에 이어 붙어 번호를 고르고, 끝나면 휴대폰 알림을 받는다.
# - 어제 만든 "모닝스캔" 워크스페이스는 닫고 새로 만든다 (description 으로 찾는다 — 제목은 사람이 바꿀 수 있다).
# - 띄우기 전에 caffeinate 를 켜고, tailscale 이 꺼져 있었으면 켠다. 1시간 뒤(걸린 작업이 있으면 끝난 뒤) 워크스페이스를
#   닫고, 이 실행이 켠 tailscale 만 끈다. 오늘 PR 이 전부 머지·배포됐으면(PR 이 없었어도) 패널 서버(bridge)도 끈다.
#   그래서 이 스크립트는 1시간 넘게 떠 있다.
#
#   .claude/skills/morning-scan/scripts/daily.sh            # 지금 바로 한 번
#   .claude/skills/morning-scan/scripts/daily.sh --dry-run  # 닫을 워크스페이스와 띄울 명령만 출력
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../../../.." && pwd)"
cd "$ROOT"

# launchd 는 최소 PATH 만 물려준다. cmux --command 의 셸은 사용자 로그인 셸이라 claude 는 거기서 찾는다.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin:/Applications/cmux.app/Contents/Resources/bin:$PATH"
export CMUX_QUIET=1

HOLD_SEC=${HOLD_SEC:-3600}   # 켜 두는 시간
GRACE_SEC=${GRACE_SEC:-300}  # 작업이 끝난 뒤 세션이 휴대폰 알림을 보낼 여유
NAME="모닝스캔"
TAG="morning-scan-daily"
CLAUDE_CMD="claude --remote-control $NAME --permission-mode auto /morning-scan"
DRY=${1:-}

mkdir -p .work/morning-scan
LOG=".work/morning-scan/daily.log"
[ "$DRY" = --dry-run ] || exec >>"$LOG" 2>&1

echo "─────────────────────────────────────────────"
echo "시작: $(date '+%Y-%m-%d %H:%M:%S %Z')"

close_old() {
  if ! list=$(cmux --json workspace list 2>&1); then
    echo "FAIL  cmux 응답 없음 — cmux 앱이 꺼져 있나? ($list)"
    return 1
  fi

  old=$(printf '%s' "$list" | /usr/bin/python3 -c '
import json, sys
for w in json.load(sys.stdin).get("workspaces", []):
    if w.get("description") == sys.argv[1]:
        print(w["ref"])
' "$TAG") || { echo "FAIL  cmux 워크스페이스 목록을 못 읽었다"; return 1; }

  for ref in $old; do
    if [ "$DRY" = --dry-run ]; then
      echo "닫을 것: $ref"
    else
      cmux close-workspace --workspace "$ref" --force && echo "세션 닫음: $ref"
    fi
  done
}

# 가장 최근에 띄운 실행만 뒷정리한다 — 켜져 있는 동안 손으로 다시 돌리면 뒷정리는 새 실행이 맡는다.
OWNER=".work/morning-scan/daily.pid"
cleanup() {
  [ "$(cat "$OWNER" 2>/dev/null)" = "$$" ] || { echo "뒷정리 생략: 새 실행이 있다"; return; }
  close_old
  if [ "$TS_STARTED" = 1 ]; then
    tailscale down && echo "tailscale 끔 (켠 것이 이 실행이라)"
  fi
  if published_today; then
    stop_panel
  fi
  rm -f "$OWNER"
  echo "종료: $(date '+%Y-%m-%d %H:%M:%S %Z')"   # caffeinate 는 -w $$ 라 같이 꺼진다
}

# tailscale 은 원래 꺼져 있었을 때만 켜고, 그때만 끈다 — 원래 켜 두었으면 손대지 않는다.
TS_STARTED=0
ts_up() {
  if tailscale status >/dev/null 2>&1; then
    echo "tailscale 이미 켜져 있음 — 그대로 둔다"
    return 0
  fi
  local out cmd
  if out=$(tailscale up --timeout=30s 2>&1); then
    TS_STARTED=1; echo "tailscale 켬"; return 0
  fi
  # 기본값이 아닌 설정(예: --accept-routes)이 있으면 'tailscale up' 이 거절하며 그 설정을 다 적은 명령을 알려 준다.
  # 그 줄을 셸 해석 없이 인자로 나눠, 전부 '--' 옵션일 때만 그대로 다시 부른다.
  cmd=$(printf '%s\n' "$out" | grep -E '^[[:space:]]*tailscale up( |$)' | head -1)
  local -a args
  read -ra args <<<"$cmd"
  if [ "${#args[@]}" -ge 2 ] && [ "${args[0]}" = tailscale ] && [ "${args[1]}" = up ]; then
    local a
    for a in "${args[@]:2}"; do
      case "$a" in --*) ;; *) echo "WARN  tailscale up 실패 — 알 수 없는 인자: $a"; return 1 ;; esac
    done
    if tailscale up "${args[@]:2}" >/dev/null 2>&1; then
      TS_STARTED=1; echo "tailscale 켬 (${args[*]:2})"; return 0
    fi
  fi
  echo "WARN  tailscale up 실패: $(printf '%s' "$out" | head -1)"
  return 1
}

# 오늘 묶음(PR)이 전부 머지되고 Pages 배포까지 끝났나. 오늘 PR 이 없으면 참.
# 배포 확인 = 가장 최근 성공한 pages.yml 실행의 커밋이 각 PR 머지 커밋을 포함한다
# (pages.yml 은 notes/** 가 바뀔 때만 돌아 main 의 최신 커밋과는 다를 수 있다).
published_today() {
  local urls url state merge deployed
  urls=$(.venv/bin/python - <<'PY'
import sys
sys.path.insert(0, ".claude/skills/morning-scan/scripts")
from jobs import STATE_PATH, kst_today, read_json
from datetime import datetime
from scan import KST
today = kst_today()
for b in (read_json(STATE_PATH, {}) or {}).get("batches") or []:
    try:
        day = datetime.fromisoformat(b.get("ended", "")).astimezone(KST).strftime("%y%m%d")
    except ValueError:
        continue
    if day == today and b.get("url"):
        print(b["url"])
PY
) || { echo "패널 서버 유지: 오늘 묶음을 못 읽었다"; return 1; }
  [ -n "$urls" ] || { echo "오늘 PR 없음"; return 0; }
  git fetch -q origin main 2>/dev/null
  deployed=$(gh run list --workflow pages.yml --branch main --status success -L 1 --json headSha -q '.[0].headSha' 2>/dev/null)
  for url in $urls; do
    state=$(gh pr view "$url" --json state,mergeCommit -q '"\(.state) \(.mergeCommit.oid // "")"' 2>/dev/null)
    merge=${state#* }
    if [ "${state%% *}" != MERGED ]; then
      echo "패널 서버 유지: $url 아직 머지 안 됨"; return 1
    fi
    if [ -z "$deployed" ] || ! git merge-base --is-ancestor "$merge" "$deployed" 2>/dev/null; then
      echo "패널 서버 유지: $url 머지됐지만 아직 배포 안 됨"; return 1
    fi
  done
  echo "오늘 PR 머지·배포 완료"
}

# 패널 서버(bridge.py)를 끈다. runner 는 걸린 작업이 없으면 30분 유휴 뒤 스스로 끝나고, 다시 필요하면 launchd 가 띄운다.
stop_panel() {
  local pid
  pid=$(cat .work/jobs/bridge.pid 2>/dev/null)
  if [ -n "$pid" ] && ps -p "$pid" -o command= 2>/dev/null | grep -q "bridge.py"; then
    kill "$pid" && echo "패널 서버 끔 (pid $pid)"
  else
    echo "패널 서버 이미 꺼져 있음"
  fi
}

# 백그라운드 sleep + wait 라야 기다리는 중에 TERM 을 받아도 바로 뒷정리한다.
pause() { sleep "$1" & wait $!; }

if ! command -v cmux >/dev/null 2>&1; then
  echo "FAIL  cmux CLI 를 못 찾았다"
  exit 1
fi

if [ "$DRY" != --dry-run ]; then
  echo $$ >"$OWNER"
  trap cleanup EXIT
  trap 'exit 143' INT TERM HUP
  caffeinate -i -w $$ &
  # tailscale 이 안 켜져도 스캔은 돈다.
  ts_up || true
fi

close_old || exit 1

if [ "$DRY" = --dry-run ]; then
  echo "띄울 것: cmux new-workspace --name $NAME --description $TAG --cwd $ROOT --command '$CLAUDE_CMD'"
  exit 0
fi

if out=$(cmux new-workspace --name "$NAME" --description "$TAG" --cwd "$ROOT" --focus false --command "$CLAUDE_CMD" 2>&1); then
  echo "OK  $out · $CLAUDE_CMD"
else
  echo "FAIL  워크스페이스를 못 만들었다: $out"
  exit 1
fi

pause "$HOLD_SEC"
.venv/bin/python .claude/skills/morning-scan/scripts/runner.py wait & wait $!
pause "$GRACE_SEC"
