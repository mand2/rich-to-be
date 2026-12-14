#!/bin/sh
# SessionStart 훅. PR 이 머지된 스킬 격리 워크트리와 그 로컬 브랜치를 치운다.
# 머지는 보통 다른 세션이 끝난 뒤에 일어나므로 세션 시작 때 쓸어담는 게 유일한 타이밍이다.
# 리모트 브랜치는 GitHub 의 delete_branch_on_merge 가 머지 시점에 지운다 — 여기서 안 건드린다.
root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
cd "$root" || exit 0

# 워크트리 안에서는 자기 자신을 지울 수 없다. main 워크트리에서만 돈다.
[ "$(git rev-parse --absolute-git-dir)" = "$(git rev-parse --path-format=absolute --git-common-dir)" ] || exit 0
# 머지 여부는 gh 로만 확인한다. squash 머지는 커밋 sha 가 안 남아 ancestor 검사로는 못 잡는다.
# gh 가 없어도 ms 워커의 7일 규칙은 돌아야 하므로 여기서 빠지지 않고 플래그로 든다.
command -v gh >/dev/null 2>&1 && have_gh=1 || have_gh=0

# 모닝스캔 워커 브랜치 ms-{yyMMdd}-{#} 는 PR 이 없다 — 실패해서 남은 것을 날짜로 치운다.
# ponytail: 7일은 사후 점검 여유로 잡은 값이다. 남기는 워크트리가 디스크를 먹으면 줄인다.
# 오늘은 KST, 테스트는 PRUNE_TODAY(yyMMdd)로 고정한다. 날짜 변환은 macOS date -j.
today=${PRUNE_TODAY:-$(TZ=Asia/Seoul date +%y%m%d)}
today_epoch=$(TZ=UTC date -j -f %y%m%d%H%M%S "${today}000000" +%s 2>/dev/null) || today_epoch=
ms_stale() {
  [ -n "$today_epoch" ] || return 1
  d=${1#ms-}; d=${d%%-*}
  e=$(TZ=UTC date -j -f %y%m%d%H%M%S "${d}000000" +%s 2>/dev/null) || return 1
  [ $((today_epoch - e)) -ge $((7 * 86400)) ]
}

tab=$(printf '\t')
git worktree list --porcelain |
  awk '/^worktree /{w=substr($0,10)} /^branch /{print w"\t"substr($0,8)}' |
  while IFS="$tab" read -r wt br; do
    # .claude/worktrees/ 밑만 본다. 손으로 만든 워크트리는 남의 것이다.
    case "$wt" in "$root"/.claude/worktrees/*) ;; *) continue ;; esac
    b=${br#refs/heads/}
    # ms-{yyMMdd}-{#} 는 날짜 규칙, 그 밖(ms-*-pr* 포함)은 MERGED 규칙.
    if expr "$b" : 'ms-[0-9]\{6\}-[0-9][0-9]*$' >/dev/null; then
      ms_stale "$b" || continue
    else
      [ "$have_gh" = 1 ] || continue
      [ "$(gh pr view "$b" --json state -q .state 2>/dev/null)" = MERGED ] || continue
    fi
    # 커밋 안 한 게 하나라도 있으면 --force 가 날린다. 그런 워크트리는 남긴다.
    # gitignore 된 .venv 심볼릭 링크나 notes.js 는 -uall 에도 안 잡히므로 걸리지 않는다.
    if [ -n "$(git -C "$wt" status --porcelain -uall)" ]; then
      echo "정리 건너뜀 ($b): 커밋 안 한 변경분이 있다"
      continue
    fi
    git worktree remove --force "$wt" 2>/dev/null &&
      git branch -qD "$b" 2>/dev/null &&
      echo "정리: $b"
  done
exit 0
