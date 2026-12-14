#!/bin/sh
# prune-note-worktrees.sh 검사. gh 를 스텁으로 갈아끼워 PR 상태를 흉내낸다.
# 실행: sh scripts/prune-note-worktrees.test.sh
set -e
SUT=$(cd "$(dirname "$0")" && pwd)/prune-note-worktrees.sh
T=$(cd "$(mktemp -d)" && pwd -P)   # macOS: git 은 /private/var 로 풀어 쓴다
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $1"; exit 1; }
R="$T/repo"; W="$R/.claude/worktrees"
has_wt() { git worktree list --porcelain | grep -qx "worktree $1"; }

# gh 스텁: MERGED_LIST 에 적힌 브랜치만 MERGED 로 답한다 (gh pr view <branch> ...)
mkdir -p "$T/bin"
cat > "$T/bin/gh" <<'STUB'
#!/bin/sh
[ "$1" = pr ] && [ "$2" = view ] || exit 1
grep -qx "$3" "$MERGED_LIST" 2>/dev/null && echo MERGED || echo OPEN
STUB
chmod +x "$T/bin/gh"
# date 스텁: 시각 없이 날짜만 파싱(-f %y%m%d)하면 호출마다 초가 1씩 흐른 것처럼 답한다 — 현재 시각을
# 채우는 date -j 가 초 경계에서 흔들리는 걸 흉내낸다. 자정 고정 형식(%y%m%d%H%M%S)은 그대로 통과.
cat > "$T/bin/date" <<'STUB'
#!/bin/sh
if [ "$1" = -j ] && [ "$2" = -f ] && [ "$3" = %y%m%d ]; then
  n=$(cat "$DATE_TICK" 2>/dev/null || echo 0); echo $((n + 1)) > "$DATE_TICK"
  exec /bin/date -j -f %y%m%d%H%M%S "${4}0000$(printf %02d "$n")" "$5"
fi
exec /bin/date "$@"
STUB
chmod +x "$T/bin/date"
DATE_TICK="$T/tick"; export DATE_TICK
PATH="$T/bin:/usr/bin:/bin:/usr/sbin:/sbin"; export PATH
MERGED_LIST="$T/merged.txt"; export MERGED_LIST

git init -q "$R"; cd "$R"
git config user.email t@t; git config user.name t
mkdir -p notes/invest; echo x > notes/invest/seed.html
printf '.venv\n' > .gitignore
git add -A; git commit -qm seed; git branch -M main

git worktree add -q "$W/merged"  -b merged  main
git worktree add -q "$W/open"    -b open    main
git worktree add -q "$W/dirty"   -b dirty   main
git worktree add -q "$T/outside" -b outside main       # .claude/worktrees/ 밖
# ms-* 워커: 브랜치 이름의 날짜가 오늘(PRUNE_TODAY)보다 7일 이상 전이면 gh 없이도 지운다
PRUNE_TODAY=261215; export PRUNE_TODAY
git worktree add -q "$W/ms-261201-1"  -b ms-261201-1  main   # 14일 전 → 삭제
git worktree add -q "$W/ms-261208-2"  -b ms-261208-2  main   # 정확히 7일 전 → 삭제 (date 스텁이 초를 흘려도 경계가 안 흔들린다)
git worktree add -q "$W/ms-261209-3"  -b ms-261209-3  main   # 6일 전 → 유지
git worktree add -q "$W/ms-261215-1"  -b ms-261215-1  main   # 오늘 → 유지
git worktree add -q "$W/ms-261201-4"  -b ms-261201-4  main   # 오래됐지만 더러움 → 유지
git worktree add -q "$W/ms-261201-pr1" -b ms-261201-pr1 main # PR 브랜치: 날짜 규칙 대상 아님(OPEN) → 유지
echo tweak > "$W/ms-261201-4/scratch.txt"
printf 'merged\ndirty\noutside\n' > "$MERGED_LIST"

echo tweak >> "$W/dirty/scripts_stub.txt"              # 노트가 아닌 커밋 안 한 변경분
ln -s /nonexistent "$W/merged/.venv"                   # gitignore 대상 — 걸리면 안 된다

sh "$SUT" > "$T/out" 2>&1 || fail "스크립트가 죽었다"

if has_wt "$W/merged"; then fail "머지된 워크트리가 안 지워졌다"; fi
if git rev-parse --verify -q merged >/dev/null; then fail "머지된 브랜치가 안 지워졌다"; fi
has_wt "$W/open"    || fail "안 머지된 워크트리를 지웠다"
has_wt "$W/dirty"   || fail "커밋 안 한 변경분이 있는 워크트리를 지웠다"
has_wt "$T/outside" || fail ".claude/worktrees/ 밖 워크트리를 지웠다"
grep -q "정리 건너뜀 (dirty)" "$T/out" || fail "건너뛴 이유를 안 알렸다"

if has_wt "$W/ms-261201-1"; then fail "7일 넘은 ms 워크트리가 안 지워졌다"; fi
if git rev-parse --verify -q ms-261201-1 >/dev/null; then fail "7일 넘은 ms 브랜치가 안 지워졌다"; fi
if has_wt "$W/ms-261208-2"; then fail "정확히 7일 지난 ms 워크트리가 안 지워졌다"; fi
has_wt "$W/ms-261209-3" || fail "6일 된 ms 워크트리를 지웠다"
has_wt "$W/ms-261215-1" || fail "오늘 ms 워크트리를 지웠다"
has_wt "$W/ms-261201-4" || fail "더러운 ms 워크트리를 지웠다"
grep -q "정리 건너뜀 (ms-261201-4)" "$T/out" || fail "더러운 ms 건너뜀을 안 알렸다"
has_wt "$W/ms-261201-pr1" || fail "ms-*-pr* 에 날짜 규칙이 적용됐다"

# gh 가 없어도 ms 날짜 규칙은 돈다 (MERGED 규칙만 gh 필요)
git worktree add -q "$W/ms-261202-9" -b ms-261202-9 main
git worktree add -q "$W/open2"       -b open2       main
printf 'open2\n' > "$MERGED_LIST"
PATH=/usr/bin:/bin:/usr/sbin:/sbin sh "$SUT" >/dev/null
if has_wt "$W/ms-261202-9"; then fail "gh 없이 ms 규칙이 안 돌았다"; fi
has_wt "$W/open2" || fail "gh 없이 MERGED 규칙이 돌았다"

# 워크트리 안에서 돌리면 아무것도 안 한다
cd "$W/open"; sh "$SUT" >/dev/null
cd "$R"; has_wt "$W/open" || fail "워크트리 안에서 자기를 지웠다"

echo "prune-note-worktrees.sh: 16 assertions ok"
