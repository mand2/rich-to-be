#!/usr/bin/env bash
# 모닝스캔 매일 아침 — launchd(com.morningscan.daily)가 부르는 진입점. 손으로 쓸 땐 스킬을 부르면 된다.
#
# cmux 에 "모닝스캔" 워크스페이스를 새로 만들고, 그 안에서 대화형 Claude 를 띄워 /morning-scan 을 돌린다.
# - 대화형이어야 Artifact 툴이 있다. print 모드(claude -p)에는 없다 (2026-09-04 실측, 2026-12-15 claude 2.1.347 재확인).
# - --remote-control 이라 Claude 앱에서 이 세션에 이어 붙어 번호를 고르고, 끝나면 휴대폰 알림을 받는다.
# - 어제 만든 "모닝스캔" 워크스페이스는 닫고 새로 만든다 (description 으로 찾는다 — 제목은 사람이 바꿀 수 있다).
#
#   .claude/skills/morning-scan/scripts/daily.sh            # 지금 바로 한 번
#   .claude/skills/morning-scan/scripts/daily.sh --dry-run  # 닫을 워크스페이스와 띄울 명령만 출력
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../../../.." && pwd)"
cd "$ROOT"

# launchd 는 최소 PATH 만 물려준다. cmux --command 의 셸은 사용자 로그인 셸이라 claude 는 거기서 찾는다.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin:/Applications/cmux.app/Contents/Resources/bin:$PATH"
export CMUX_QUIET=1

NAME="모닝스캔"
TAG="morning-scan-daily"
CLAUDE_CMD="claude --remote-control $NAME --permission-mode auto /morning-scan"
DRY=${1:-}

mkdir -p .work/morning-scan
LOG=".work/morning-scan/daily.log"
[ "$DRY" = --dry-run ] || exec >>"$LOG" 2>&1

echo "─────────────────────────────────────────────"
echo "시작: $(date '+%Y-%m-%d %H:%M:%S %Z')"

if ! command -v cmux >/dev/null 2>&1; then
  echo "FAIL  cmux CLI 를 못 찾았다"
  exit 1
fi

if ! list=$(cmux --json workspace list 2>&1); then
  echo "FAIL  cmux 응답 없음 — cmux 앱이 꺼져 있나? ($list)"
  exit 1
fi

old=$(printf '%s' "$list" | /usr/bin/python3 -c '
import json, sys
for w in json.load(sys.stdin).get("workspaces", []):
    if w.get("description") == sys.argv[1]:
        print(w["ref"])
' "$TAG") || { echo "FAIL  cmux 워크스페이스 목록을 못 읽었다"; exit 1; }

for ref in $old; do
  if [ "$DRY" = --dry-run ]; then
    echo "닫을 것: $ref"
  else
    cmux close-workspace --workspace "$ref" --force && echo "어제 세션 닫음: $ref"
  fi
done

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
