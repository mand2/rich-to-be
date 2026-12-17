#!/usr/bin/env python3
"""
모닝스캔 batch — runner 의 한 묶음(실행·대기 0)에서 성공한 워커 노트를 PR 1개로 모은다.

    .venv/bin/python .claude/skills/morning-scan/scripts/batch.py --selftest

- runner 가 `finish(state, today)` 로 부른다 (git·gh·notify 는 functools.partial 로 주입). state 는 읽기만 한다.
- 워커가 노트를 추가(A)만 했는지 확인 → PR 브랜치 `ms-{today}-pr{n}` worktree 에 번호 순으로 최종본을 놓는다(워커당 커밋 1개)
  → push · `gh pr create` → 포함된 워커 worktree·브랜치 정리 → macOS 알림 1회.
- 같은 묶음 안 add/add 파일명 충돌은 뒤 건을 `<stem>-2.html` (이미 있으면 -3 …) 로 이름만 바꿔 넣는다.
- PR 이 열리면 PR worktree 와 로컬 PR 브랜치를 지운다 (리모트 브랜치는 PR 이 쓰므로 남는다). 실패면 전부 남긴다.
- PR 본문은 `gh pr create --body-file -` 로 stdin 에 넘긴다 — 제목·채널 같은 외부 문자열을 argv 에 싣지 않는다.
  PR 제목은 날짜·건수만 들어가므로 argv 다.

한계 (알고 두는 것):
- PR 에 들어가는 건 워커가 추가한 `notes/*/*.html` 뿐이다. 워커가 그 밖에 추가한 파일(이미지 등)은 빠진다.
- 같은 영상을 이전 PR 이 머지되기 전에 다시 접수하면, 두 PR 이 같은 노트 경로를 추가해 뒤 PR 이 머지 충돌 난다.
  (묶음 안 충돌만 -2 로 피하고, 아직 main 에 없는 다른 PR 의 경로는 모른다.)
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jobs import ROOT  # noqa: E402
from runner import WORKTREES, _order, _run  # noqa: E402
from scan import KST  # noqa: E402

NOTE_RE = re.compile(r"^notes/[^/]+/[^/]+\.html$")
NOTIFY_TITLE = "모닝스캔 노트"
NO_QUOTE = ["-c", "core.quotepath=off"]  # 한글 파일명이 "\355…" 로 인용되지 않게
ALERT_TITLE = "모닝스캔 이상"
DEPLOY_WORKFLOW = "pages.yml"
# ponytail: 2026-12-17 정한 값이다 (실측 아님). 노트 PR 의 Pages 배포는 보통 1~2분 — 런이 2분 넘게 안 뜨면 트리거가
# 안 걸린 것이고, 10분 넘게 안 끝나면 막힌 것으로 본다. 오경보가 나면 늘린다.
DEPLOY_RUN_WAIT_SEC = 120
DEPLOY_LIMIT_SEC = 600
DEPLOY_POLL_SEC = 10
VERIFY_TRIES, VERIFY_POLL_SEC = 5, 2  # mergeable 계산 대기 — 최대 약 8초
RERUN_STALE_SEC = 30  # 재시도 직후 API 가 아직 옛 실패 상태를 돌려주는 시간


def added_only(name_status: str) -> tuple[bool, list[str]]:
    """`git diff --name-status` 출력 → (전부 추가인가, 목록). True 면 추가된 노트, False 면 추가가 아닌 경로."""
    added, bad = [], []
    for line in name_status.splitlines():  # 경로에 공백이 있어도 줄 단위로
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        if parts[0] == "A":
            if NOTE_RE.fullmatch(parts[1]):
                added.append(parts[1])
        else:  # M · D · R100 · C · T … — 노트든 아니든 기존 파일을 건드렸다
            bad.append(parts[-1])
    return (False, bad) if bad else (True, added)


def pr_number(today: str, git, root: Path = ROOT) -> int:
    """로컬·리모트 `ms-{today}-pr*` 중 가장 큰 n + 1. 중간이 비어 있어도 겹치지 않게 개수가 아니라 최댓값을 쓴다."""
    out = git(["for-each-ref", "--format=%(refname:short)",
               f"refs/heads/ms-{today}-pr*", f"refs/remotes/origin/ms-{today}-pr*"], root)
    pat = re.compile(rf"^(?:origin/)?ms-{today}-pr(\d+)$")
    nums = [int(m.group(1)) for line in out.stdout.split() if (m := pat.match(line))]
    return max(nums, default=0) + 1


def _cell(text) -> str:
    """표 칸 하나 — 제목·채널은 외부 문자열이라 줄바꿈과 | 만 막는다."""
    return " ".join(str(text or "").split()).replace("|", "\\|")


def pr_body(included: list[dict], skipped: list, failed: list[dict]) -> str:
    lines = ["모닝스캔 묶음에서 성공한 노트를 모았다.", "", "| 워커 | 노트 | 채널 · 제목 |", "|---|---|---|"]
    for j in included:
        notes = "<br>".join(f"`{n}`" for n in j.get("notes") or []) or "-"
        lines.append(f"| {j['branch']} | {notes} | {_cell(j.get('channel'))} · {_cell(j.get('title'))} |")
    drops = [(j["branch"], j.get("reason") or "사유 없음") for j in failed] + [(b, r) for b, r in skipped]
    if drops:
        lines += ["", "**실패 · 건너뜀**", ""] + [f"- {b} — {_cell(r)}" for b, r in drops]
    return "\n".join(lines) + "\n"


def _osascript_argv(title: str, msg: str) -> list[str]:
    # json.dumps 의 "…" 와 \" \\ \n 이스케이프는 AppleScript 문자열 리터럴과 같다. 셸은 안 거친다.
    return ["osascript", "-e", f"display notification {json.dumps(msg)} with title {json.dumps(title)}"]


def osascript_notify(title: str, msg: str) -> None:
    try:
        subprocess.run(_osascript_argv(title, msg), capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass  # 알림은 부가 기능 — 못 보내도 묶음 결과는 state 에 남는다


def _reason_summary(drops: list[str]) -> str:
    """["시간 초과 (20분)", "자막 없음", "시간 초과 (20분)"] → " (시간 초과 2, 자막 없음 1)". 괄호 꼬리는 뗀다."""
    counts: dict[str, int] = {}
    for r in drops:
        key = re.sub(r"\s*\(.*\)$", "", " ".join(str(r or "사유 없음").split()))[:30] or "사유 없음"
        counts[key] = counts.get(key, 0) + 1
    return f" ({', '.join(f'{k} {v}' for k, v in counts.items())})" if counts else ""


def verify_pr(url: str, gh, cwd: Path, branch: str, *, sleep=time.sleep) -> str:
    """PR 이 제대로 만들어졌나 — 열려 있고(OPEN) 우리 브랜치가 head 고 충돌이 없다. 반환 = 문제 사유, 비면 통과.

    mergeable 은 GitHub 가 비동기로 계산해 막 만든 PR 은 UNKNOWN 일 수 있다 — 몇 번 다시 본다.
    """
    for attempt in range(VERIFY_TRIES):
        view = gh(["pr", "view", url, "--json", "state,headRefName,mergeable"], cwd)
        try:
            info = json.loads(view.stdout) if view.returncode == 0 else None
        except ValueError:
            info = None
        if not isinstance(info, dict):
            return f"PR 확인 실패: {_err(view)}"
        if info.get("state") != "OPEN":
            return f"PR 상태가 OPEN 이 아님: {info.get('state')}"
        if info.get("headRefName") != branch:
            return f"PR head 가 다름: {info.get('headRefName')}"
        if info.get("mergeable") == "CONFLICTING":
            return "PR 에 충돌이 있음"
        if info.get("mergeable") == "MERGEABLE":
            return ""
        if attempt + 1 < VERIFY_TRIES:
            sleep(VERIFY_POLL_SEC)
    return ""  # UNKNOWN 이 계속되면 막지 않는다 — 머지 명령이 GitHub 의 최종 판정을 준다


def merge_pr(url: str, gh, cwd: Path) -> tuple[str, str]:
    """PR 을 머지 커밋으로 머지한다 (이 리포의 기존 머지 방식). 반환 (머지 커밋 sha, 실패 사유). 사유가 비면 성공.

    sha 는 못 읽으면 빈 문자열 — 머지는 됐으니 실패로 치지 않고 배포 확인만 못 한다.
    """
    mg = gh(["pr", "merge", url, "--merge"], cwd)
    if mg.returncode != 0:
        return "", _err(mg)
    view = gh(["pr", "view", url, "--json", "mergeCommit", "-q", ".mergeCommit.oid"], cwd)
    return ((view.stdout or "").strip() if view.returncode == 0 else ""), ""


def _deploy_runs(gh, cwd: Path) -> list[dict] | None:
    cp = gh(["run", "list", "--workflow", DEPLOY_WORKFLOW, "--branch", "main", "-L", "10",
             "--json", "databaseId,headSha,status,conclusion"], cwd)
    try:
        runs = json.loads(cp.stdout) if cp.returncode == 0 else None
    except ValueError:
        return None
    return runs if isinstance(runs, list) else None


def _failure_tail(gh, cwd: Path, run_id) -> str:
    cp = gh(["run", "view", str(run_id), "--log-failed"], cwd)
    lines = [ln.strip() for ln in (cp.stdout or "").splitlines() if ln.strip()] if cp.returncode == 0 else []
    return " ".join(lines[-1].split())[:80] if lines else ""


def watch_deploy(sha: str, gh, cwd: Path, *, notify, sleep=time.sleep, clock=time.monotonic) -> dict:
    """머지 커밋 sha 의 pages.yml 런이 끝나길 기다린다. 반환 {status, retried, run?, detail?}.

    status = ok · failed · timeout · no-run · unknown(sha 를 못 읽음).
    런이 실패하면 `gh run rerun --failed` 를 한 번 하고 (일시 장애는 이걸로 나온다) 알림을 보낸다.
    코드·워크플로 문제는 자동으로 못 고친다 — 재시도도 실패하면 failed 로 끝내 사람이 본다.
    """
    out = {"status": "unknown", "retried": False}
    if not sha:
        return out
    start, rerun_at = clock(), None
    while True:
        runs = _deploy_runs(gh, cwd)
        mine = [r for r in runs or [] if r.get("headSha") == sha]
        run = mine[0] if mine else None
        now = clock()
        if run is None:
            if now - start > DEPLOY_RUN_WAIT_SEC:
                return {**out, "status": "no-run"}
        elif run.get("status") == "completed":
            stale = rerun_at is not None and now - rerun_at < RERUN_STALE_SEC
            if run.get("conclusion") == "success":
                return {**out, "status": "ok", "run": run.get("databaseId")}
            if not stale:
                detail = _failure_tail(gh, cwd, run.get("databaseId"))
                if out["retried"]:
                    return {**out, "status": "failed", "run": run.get("databaseId"), "detail": detail}
                rr = gh(["run", "rerun", str(run.get("databaseId")), "--failed"], cwd)
                out["retried"] = True
                notify(ALERT_TITLE, f"Pages 배포 실패({run.get('conclusion')}) → 자동 재시도"
                       + (f" · {detail}" if detail else ""))
                if rr.returncode != 0:
                    return {**out, "status": "failed", "run": run.get("databaseId"),
                            "detail": f"재시도 실패: {_err(rr)}"}
                rerun_at = now
        if now - start > DEPLOY_LIMIT_SEC:
            return {**out, "status": "timeout", "run": run.get("databaseId") if run else None}
        sleep(DEPLOY_POLL_SEC)


def ship_summary(res: dict) -> str:
    """finish 알림·PR 이후 상태를 한 토막으로. 머지 안 했으면 빈 문자열."""
    if res.get("merge_error"):
        return f"머지 실패({res['merge_error'][:60]})"
    if not res.get("merged"):
        return ""
    dep = res.get("deploy") or {}
    st = dep.get("status")
    retried = " · 재시도함" if dep.get("retried") else ""
    if st == "ok":
        return "머지·배포 완료" + retried
    why = {"failed": "배포 실패", "timeout": "배포 10분 넘게 안 끝남", "no-run": "배포 런이 안 뜸",
           "unknown": "배포 확인 못 함(머지 커밋 불명)"}.get(st, "배포 상태 불명")
    return f"머지됨 · {why}{retried}" + (f" ({dep['detail']})" if dep.get("detail") else "")


def _free_name(path: str, wt: Path) -> str:
    stem, ext = path.rsplit(".", 1)
    n = 2
    while (wt / f"{stem}-{n}.{ext}").exists():
        n += 1
    return f"{stem}-{n}.{ext}"


def _place(branch: str, notes: list[str], wt: Path, git) -> tuple[list[str] | None, str]:
    """워커가 추가한 노트를 최종본 그대로 PR worktree 에 놓고 커밋 1개로 만든다. 반환 (놓인 경로, 실패 사유).

    커밋을 다시 재생(cherry-pick)하지 않는다 — commit-note.sh 는 Write·Edit 마다 커밋하므로, 이름을 바꾼 뒤의
    Edit 커밋이 원래 경로(=먼저 들어간 다른 워커의 노트)에 적용된다. added_only 가 "추가만"을 보장하니
    브랜치 끝의 blob 을 그대로 가져오면 된다. index 로 옮기므로 바이트가 그대로다(텍스트 디코딩 없음).
    """
    placed = []
    for path in notes:
        ls = git([*NO_QUOTE, "ls-tree", branch, "--", path], wt)
        meta = ls.stdout.split("\t", 1)[0].split()
        if ls.returncode != 0 or len(meta) != 3 or meta[1] != "blob":
            return None, f"노트 읽기 실패: {path}"
        dest = _free_name(path, wt) if (wt / path).exists() else path
        for args in (["update-index", "--add", "--cacheinfo", f"{meta[0]},{meta[2]},{dest}"], ["checkout", "--", dest]):
            cp = git(args, wt)
            if cp.returncode != 0:
                return None, f"노트 복사 실패: {_err(cp)}"
        placed.append(dest)
    # 메시지는 commit-note.sh 관례("<폴더>: <파일명>") — 워커 마지막 커밋 제목(edit 등)을 따라가지 않는다.
    msg = f"{Path(placed[0]).parent.name}: {Path(placed[0]).name}" if len(placed) == 1 else f"notes: {len(placed)}건 갱신"
    cp = git(["commit", "-q", "--no-verify", "-m", msg], wt)
    return (placed, "") if cp.returncode == 0 else (None, f"커밋 실패: {_err(cp)}")


def _err(cp: subprocess.CompletedProcess) -> str:
    lines = [ln for ln in (cp.stderr or cp.stdout or "").splitlines() if ln.strip()]
    return lines[-1].strip() if lines else f"exit {cp.returncode}"


def finish(state: dict, today: str, *, git, gh, notify, root: Path = ROOT, auto_merge: bool = True,
           sleep=time.sleep, clock=time.monotonic) -> dict:
    """이번 묶음(커밋됨·실패 이면서 batched 아님)을 PR 1개로. state 는 읽기만 한다 — batched 표시는 runner 몫.

    auto_merge 면 PR 을 바로 머지하고 Pages 배포가 끝나길 기다린다 (최대 10분, 그동안 runner 는 다음 묶음을 못 한다).
    머지·배포가 이상하면 notify 로 ALERT_TITLE 알림을 따로 보낸다 — 자동 재시도로 풀려도 보낸다.
    """
    batch = sorted((j for j in state.get("jobs", {}).values()
                    if j.get("stage") in ("커밋됨", "실패") and not j.get("batched")), key=lambda j: _order(j["branch"]))
    failed = [j for j in batch if j["stage"] == "실패"]
    skipped: list[list[str]] = []
    res = {"pr_branch": None, "url": None, "branches": [], "skipped": skipped,
           "failed": [[j["branch"], j.get("reason") or "사유 없음"] for j in failed]}

    git(["fetch", "-q", "origin"], root)  # 실패해도 계속 — 그때는 push 가 사유를 남긴다
    candidates = []
    for j in (j for j in batch if j["stage"] == "커밋됨"):
        # 세 점(...): 워커가 출발한 지점 대비 변경만 본다. fetch 로 main 이 앞서 가도 남의 새 노트가 D 로 안 잡힌다.
        diff = git([*NO_QUOTE, "diff", "--name-status", f"origin/main...{j['branch']}"], root)
        ok, notes = added_only(diff.stdout) if diff.returncode == 0 else (False, [])
        if diff.returncode != 0:
            skipped.append([j["branch"], f"브랜치 확인 실패: {_err(diff)}"])
        elif not ok:
            skipped.append([j["branch"], "기존 노트를 덮어씀"])
        elif not notes:
            skipped.append([j["branch"], "노트 없음"])
        else:
            candidates.append((j, notes))

    included: list[dict] = []
    pr_wt = None
    if candidates:
        pr_branch = f"ms-{today}-pr{pr_number(today, git, root)}"
        pr_wt = root / WORKTREES / pr_branch
        add = git(["worktree", "add", "-q", "-b", pr_branch, str(pr_wt), "origin/main"], root)
        if add.returncode != 0:
            res["error"] = f"PR worktree 생성 실패: {_err(add)}"
            pr_wt = None
        else:
            res["pr_branch"] = pr_branch
            for j, notes in candidates:  # 번호 순 — 먼저 들어간 건이 원래 이름, 뒤 건이 -2 …
                head = git(["rev-parse", "HEAD"], pr_wt).stdout.strip()
                placed, why = _place(j["branch"], notes, pr_wt, git)
                if placed is None:
                    git(["reset", "-q", "--hard", head], pr_wt)
                    skipped.append([j["branch"], why])
                else:
                    included.append({**j, "notes": placed})
            res["branches"] = [j["branch"] for j in included]
            if not included:  # 전부 빠지면 빈 PR 브랜치는 남길 이유가 없다
                git(["worktree", "remove", "--force", str(pr_wt)], root)
                git(["branch", "-D", pr_branch], root)
                res["pr_branch"] = pr_wt = None

    if included and "error" not in res:
        push = git(["push", "-q", "-u", "origin", res["pr_branch"]], pr_wt)
        if push.returncode != 0:
            res["error"] = f"push 실패: {_err(push)}"
        else:
            title = f"notes: 모닝스캔 {len(included)}건 ({today})"
            body = pr_body(included, skipped, failed)
            pr = gh(["pr", "create", "--base", "main", "--head", res["pr_branch"], "--title", title, "--body-file", "-"],
                    pr_wt, input=body)
            lines = [ln.strip() for ln in (pr.stdout or "").splitlines() if ln.strip()]
            if pr.returncode != 0 or not lines:
                res["error"] = f"gh pr create 실패: {_err(pr)}"
            else:
                res["url"] = lines[-1]
                if auto_merge:
                    why = verify_pr(res["url"], gh, pr_wt, res["pr_branch"], sleep=sleep)
                    sha = ""
                    if not why:  # PR 이 제대로 만들어진 걸 확인한 뒤에만 머지한다
                        sha, why = merge_pr(res["url"], gh, pr_wt)
                    if why:
                        res["merge_error"] = why
                    else:
                        res["merged"] = True
                        res["deploy"] = watch_deploy(sha, gh, pr_wt, notify=notify, sleep=sleep, clock=clock)
    if res["url"]:  # 성공했을 때만 치운다 — 실패면 손으로 복구할 수 있게 전부 남긴다
        for j in included:
            git(["worktree", "remove", "--force", str(root / WORKTREES / j["branch"])], root)
            git(["branch", "-D", j["branch"]], root)
        git(["worktree", "remove", "--force", str(pr_wt)], root)
        git(["branch", "-D", res["pr_branch"]], root)  # 로컬만 — 리모트 브랜치는 PR 이 쓴다

    drops = [j.get("reason") for j in failed] + [r for _, r in skipped]
    msg = f"성공 {len(included)} · 실패 {len(drops)}{_reason_summary(drops)}"
    if res.get("error"):
        msg += f" · PR 실패({res['error']})"
    if res["url"]:
        msg += f" · {res['url']}"
    ship = ship_summary(res)
    if ship:
        msg += f" · {ship}"
    try:
        notify(NOTIFY_TITLE, msg)
        if res.get("merge_error") or (res.get("merged") and (res.get("deploy") or {}).get("status") != "ok"):
            notify(ALERT_TITLE, f"{res['url']} · {ship}")  # 재시도로 풀린 건 watch_deploy 가 이미 알렸다
    except Exception:  # noqa: BLE001 — 알림 실패로 묶음 결과를 잃지 않는다
        pass
    res["ended"] = datetime.now(KST).isoformat(timespec="seconds")
    return res


# ------------------------------------------------------------------- selftest

class _Recorder:
    def __init__(self, result=None):
        self.calls, self.result = [], result

    def __call__(self, *args):
        self.calls.append(args)
        return self.result


def _sh(args: list[str], cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _fixture(base: Path, workers: dict[int, dict[str, str]], seed: dict[str, str]) -> tuple[Path, Path]:
    """bare origin + clone(main) + 워커 worktree 들. workers = {번호: {경로: 내용}}. 반환 (origin, clone)."""
    origin, clone = base / "origin.git", base / "work"
    base.mkdir(parents=True)
    _sh(["init", "-q", "--bare", str(origin)], base)
    _sh(["clone", "-q", str(origin), str(clone)], base)
    hooks = base / "nohooks"
    hooks.mkdir()
    for k, v in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false"),
                 ("core.hooksPath", str(hooks))):
        _sh(["config", k, v], clone)
    for path, text in seed.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text)
    _sh(["add", "-A"], clone)
    _sh(["commit", "-qm", "seed"], clone)
    _sh(["branch", "-M", "main"], clone)
    _sh(["push", "-qu", "origin", "main"], clone)
    for n, files in workers.items():
        br = f"ms-261215-{n}"
        wt = clone / WORKTREES / br
        _sh(["worktree", "add", "-q", "-b", br, str(wt), "origin/main"], clone)
        (wt / ".venv").symlink_to(base)  # runner 가 거는 링크 흉내 — untracked 라 remove --force 가 필요하다
        for path, text in files.items():
            (wt / path).parent.mkdir(parents=True, exist_ok=True)
            (wt / path).write_text(text)
        _sh(["add", "-A", "notes"], wt)
        _sh(["commit", "-qm", f"note {n}"], wt)
    return origin, clone


def _job(n: int, stage: str = "커밋됨", **over) -> dict:
    return {"branch": f"ms-261215-{n}", "video_id": f"vid{n:08d}", "title": f"제목 {n} | 파이프",
            "channel": "채널", "skill": "news-briefing-digest", "folder": "morning-routine",
            "stage": stage, "note": None, "reason": None, "batched": False, **over}


def _state(*jobs_: dict) -> dict:
    return {"jobs": {j["branch"]: j for j in jobs_}, "batches": []}


def selftest():
    git = _run("git")
    tmp = Path(tempfile.mkdtemp(prefix="batch-selftest-"))
    mr = "notes/morning-routine/261214_한경-모닝루틴.html"
    old = "notes/invest/261213_old.html"
    seed = {old: "old\n", "README": "r\n"}

    def files(origin: Path, ref: str) -> list[str]:
        return _sh([*NO_QUOTE, "ls-tree", "-r", "--name-only", ref], origin).split()

    def log_count(origin: Path, ref: str) -> int:
        return int(_sh(["rev-list", "--count", ref], origin))

    def branch_exists(clone: Path, br: str) -> bool:
        return git(["rev-parse", "--verify", "-q", f"refs/heads/{br}"], clone).returncode == 0

    def wt_exists(clone: Path, br: str) -> bool:
        return (clone / WORKTREES / br).exists()

    # --- 성공: 1·2 가 같은 이름 추가(add/add), 3 은 기존 노트 수정, 4 는 이미 묶인 건
    # 2 는 추가 뒤 Edit 커밋이 하나 더 있다 (commit-note.sh 는 Write·Edit 마다 커밋). 1 은 CRLF 로 바이트 보존 확인.
    tmpl = "".join(f"line{i}\n" for i in range(20))
    one, two = "A-head\r\n" + tmpl, "B-head\n" + tmpl
    origin, clone = _fixture(tmp / "ok", {1: {mr: one}, 2: {mr: two}, 3: {old: "changed\n"},
                                          4: {"notes/invest/261215_b.html": "b\n"}}, seed)
    wt2 = clone / WORKTREES / "ms-261215-2"
    (wt2 / mr).write_text(two.replace("line10\n", "line10 EDITED-BY-2\n"))
    _sh(["commit", "-qam", "edit 2"], wt2)
    blob1 = _sh(["rev-parse", f"ms-261215-1:{mr}"], clone).strip()
    blob2 = _sh(["rev-parse", f"ms-261215-2:{mr}"], clone).strip()
    base = log_count(origin, "main")
    gh = _Recorder(subprocess.CompletedProcess([], 0, "Creating pull request\nhttps://github.com/o/r/pull/7\n", ""))
    gh_calls = []

    ok_run = {"databaseId": 11, "headSha": "abc123", "status": "completed", "conclusion": "success"}
    bad_run = {**ok_run, "conclusion": "failure"}
    cfg = {"merge": subprocess.CompletedProcess([], 0, "", ""), "runs": [[ok_run]]}  # runs: 호출마다 하나씩, 끝은 반복

    def fake_gh(args, cwd, input=None):
        gh_calls.append((args, cwd, input))
        cp = lambda out="", rc=0, err="": subprocess.CompletedProcess(args, rc, out, err)  # noqa: E731
        if args[:2] == ["pr", "merge"]:
            return cfg["merge"]
        if args[:2] == ["pr", "view"] and "state,headRefName,mergeable" in args:
            return cfg.get("verify") or cp(json.dumps({"state": "OPEN", "headRefName": args_branch[0], "mergeable": "MERGEABLE"}))
        if args[:2] == ["pr", "view"]:
            return cp("abc123\n")
        if args[:2] == ["run", "list"]:
            runs = cfg["runs"].pop(0) if len(cfg["runs"]) > 1 else cfg["runs"][0]
            return cp(json.dumps(runs))
        if args[:2] == ["run", "rerun"]:
            return cp()
        if args[:2] == ["run", "view"]:
            return cp("a\nTest failed: boom\n")
        return gh.result

    args_branch = ["ms-261215-pr1"]
    clk = [0]
    tick = {"sleep": lambda s: clk.__setitem__(0, clk[0] + s), "clock": lambda: clk[0]}

    notify = _Recorder()
    st = _state(_job(3), _job(2), _job(1), _job(4, batched=True))
    res = finish(st, "261215", git=git, gh=fake_gh, notify=notify, root=clone)
    pr = res.get("pr_branch") or "?"
    pr_files = files(origin, pr) if pr != "?" else []
    mr2 = "notes/morning-routine/261214_한경-모닝루틴-2.html"
    one_is_first = pr != "?" and _sh(["rev-parse", f"{pr}:{mr}"], origin).strip() == blob1
    two_renamed = mr2 in pr_files and _sh(["rev-parse", f"{pr}:{mr2}"], origin).strip() == blob2
    two_edited = mr2 in pr_files and "EDITED-BY-2" in _sh(["show", f"{pr}:{mr2}"], origin)
    one_clean = pr != "?" and "EDITED" not in _sh(["show", f"{pr}:{mr}"], origin)
    subjects = _sh(["log", "--format=%s", f"main..{pr}"], origin).split("\n") if pr != "?" else []
    gh_args = gh_calls[0][0] if gh_calls else []
    body = gh_calls[0][2] or "" if gh_calls else ""
    ok_checks = [
        ("PR 브랜치 이름", pr == "ms-261215-pr1"),
        ("두 워커 → PR 브랜치에 커밋 2개", pr != "?" and log_count(origin, pr) == base + 2),
        ("번호 순 · 워커당 커밋 1개 · 메시지는 노트 파일명 (워커 커밋 제목 아님)",
         subjects[:2] == ["morning-routine: 261214_한경-모닝루틴-2.html", f"morning-routine: {mr.rsplit('/', 1)[1]}"]),
        ("add/add 충돌 → -2 로 이름 바꿔 포함", "notes/morning-routine/261214_한경-모닝루틴-2.html" in pr_files
         and one_is_first and two_renamed),
        ("뒤 건의 Edit 커밋은 -2 에만 (바이트 그대로)", two_edited and one_clean and one_is_first),
        ("덮어쓴 워커는 skipped", ["ms-261215-3", "기존 노트를 덮어씀"] in res.get("skipped", [])),
        ("덮어쓴 노트는 PR 에 없음", pr != "?" and _sh(["show", f"{pr}:{old}"], origin) == "old\n"),
        ("이미 묶인 건은 제외", "notes/invest/261215_b.html" not in pr_files
         and res.get("branches") == ["ms-261215-1", "ms-261215-2"]),
        ("PR 제목·base·head", gh_args[:2] == ["pr", "create"] and "--base" in gh_args
         and gh_args[gh_args.index("--base") + 1] == "main" and gh_args[gh_args.index("--head") + 1] == pr
         and gh_args[gh_args.index("--title") + 1] == "notes: 모닝스캔 2건 (261215)"),
        ("gh 는 PR worktree 에서", bool(gh_calls) and gh_calls[0][1] == clone / WORKTREES / pr),
        ("url = gh 마지막 줄", res.get("url") == "https://github.com/o/r/pull/7" and "error" not in res),
        ("PR 본문에 노트 경로·건너뛴 사유", "261214_한경-모닝루틴-2.html" in body and "기존 노트를 덮어씀" in body
         and "ms-261215-3" in body and "\\|" in body),
        ("성공 → 워커 worktree·브랜치 삭제", not wt_exists(clone, "ms-261215-1") and not branch_exists(clone, "ms-261215-1")),
        ("건너뛴 워커 worktree 는 보존", wt_exists(clone, "ms-261215-3") and branch_exists(clone, "ms-261215-3")),
        ("PR worktree 삭제 · 로컬 PR 브랜치 삭제", not wt_exists(clone, pr) and not branch_exists(clone, pr)),
        ("리모트 PR 브랜치는 남음", pr != "?" and git(["rev-parse", "--verify", "-q", f"refs/heads/{pr}"], origin)
         .returncode == 0),
        ("PR 본문은 stdin (--body-file -) · argv 에 본문·제목문자열 없음", "--body" not in gh_args
         and gh_args[gh_args.index("--body-file") + 1:gh_args.index("--body-file") + 2] == ["-"]
         and bool(body) and not any("파이프" in a or "채널" in a for a in gh_args)),
        ("알림 1회 · 문구", len(notify.calls) == 1 and notify.calls[-1][0] == "모닝스캔 노트"
         and notify.calls[-1][1] == "성공 2 · 실패 1 (기존 노트를 덮어씀 1) · https://github.com/o/r/pull/7 · 머지·배포 완료"),
        ("PR 뒤 머지 · 머지 커밋의 배포 런 확인", res.get("merged") is True and res.get("deploy", {}).get("status") == "ok"
         and ["pr", "merge", "https://github.com/o/r/pull/7", "--merge"] in [c[0] for c in gh_calls]
         and any(c[0][:2] == ["run", "list"] for c in gh_calls)),
        ("state 는 안 건드림", all(not j["batched"] for b, j in st["jobs"].items() if b != "ms-261215-4")
         and st["batches"] == []),
        ("반환 키", {"pr_branch", "url", "branches", "skipped", "failed", "ended"} <= set(res)
         and "+09:00" in res.get("ended", "")),
        ("PR 번호 이어 가기 (로컬은 지워도 리모트 pr1 있음)", pr_number("261215", git, clone) == 2),
    ]

    # --- 전부 실패: 자막 없음 1, 덮어씀 1 → PR 없이 알림만
    origin, clone = _fixture(tmp / "allfail", {2: {old: "x\n"}}, seed)
    gh_calls.clear()
    notify = _Recorder()
    res = finish(_state(_job(1, "실패", reason="시간 초과 (20분)"), _job(2)), "261215",
                 git=git, gh=fake_gh, notify=notify, root=clone)
    all_fail = [
        ("전부 실패 → PR 없이 알림", res.get("url") is None and res.get("pr_branch") is None and gh_calls == []
         and len(notify.calls) == 1),
        ("전부 실패 알림 문구", bool(notify.calls)
         and notify.calls[-1][1] == "성공 0 · 실패 2 (시간 초과 1, 기존 노트를 덮어씀 1)"),
        ("실패 건은 failed 에", res.get("failed") == [["ms-261215-1", "시간 초과 (20분)"]]),
        ("PR 브랜치 안 만듦", git(["branch", "--list", "ms-261215-pr*"], clone).stdout.strip() == ""),
    ]

    # --- push 실패: origin 이 pr 브랜치를 거부 → 아무것도 안 지움
    origin, clone = _fixture(tmp / "pushfail", {1: {"notes/invest/261215_a.html": "a\n"}}, seed)
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho rejected >&2\nexit 1\n")
    hook.chmod(0o755)
    gh_calls.clear()
    notify = _Recorder()
    res = finish(_state(_job(1)), "261215", git=git, gh=fake_gh, notify=notify, root=clone)
    push_fail = [
        ("push 실패 → 워커 브랜치 보존", branch_exists(clone, "ms-261215-1") and wt_exists(clone, "ms-261215-1")
         and bool(res.get("error"))),
        ("push 실패 → PR worktree·로컬 PR 브랜치 보존 · gh 안 부름", wt_exists(clone, "ms-261215-pr1")
         and branch_exists(clone, "ms-261215-pr1") and gh_calls == []
         and res.get("url") is None),
        ("push 실패 알림", len(notify.calls) == 1 and "PR 실패" in notify.calls[-1][1]),
    ]

    # --- gh 실패
    origin, clone = _fixture(tmp / "ghfail", {1: {"notes/invest/261215_a.html": "a\n"}}, seed)
    gh.result = subprocess.CompletedProcess([], 1, "", "HTTP 422\n")
    gh_calls.clear()
    res = finish(_state(_job(1)), "261215", git=git, gh=fake_gh, notify=_Recorder(), root=clone)
    gh_fail = [
        ("gh 실패 → error · 워커 보존", res.get("url") is None and "HTTP 422" in res.get("error", "")
         and wt_exists(clone, "ms-261215-1") and branch_exists(clone, "ms-261215-1")),
        ("gh 실패 → PR worktree·로컬 PR 브랜치 보존", wt_exists(clone, "ms-261215-pr1")
         and branch_exists(clone, "ms-261215-pr1")),
    ]

    def scenario(name, runs=None, merge=None, verify=None):
        _, cl = _fixture(tmp / name, {1: {"notes/invest/261215_a.html": "a\n"}}, seed)
        gh.result = subprocess.CompletedProcess([], 0, "https://github.com/o/r/pull/8\n", "")
        cfg["merge"] = merge or subprocess.CompletedProcess([], 0, "", "")
        cfg["runs"] = runs or [[ok_run]]
        cfg["verify"] = verify
        gh_calls.clear()
        clk[0] = 0
        nt = _Recorder()
        r = finish(_state(_job(1)), "261215", git=git, gh=fake_gh, notify=nt, root=cl, **tick)
        return r, nt

    r_merge, n_merge = scenario("mergefail", merge=subprocess.CompletedProcess([], 1, "", "not mergeable\n"))
    r_retry, n_retry = scenario("retry", runs=[[bad_run], [bad_run], [ok_run]])
    reruns = [c for c in gh_calls if c[0][:2] == ["run", "rerun"]]
    not_open = subprocess.CompletedProcess([], 0, json.dumps({"state": "CLOSED", "headRefName": "ms-261215-pr1",
                                                              "mergeable": "UNKNOWN"}), "")
    r_closed, n_closed = scenario("closed", verify=not_open)
    merges_closed = [c for c in gh_calls if c[0][:2] == ["pr", "merge"]]
    conflict = subprocess.CompletedProcess([], 0, json.dumps({"state": "OPEN", "headRefName": "ms-261215-pr1",
                                                              "mergeable": "CONFLICTING"}), "")
    r_conf, _ = scenario("conflict", verify=conflict)
    merges_conf = [c for c in gh_calls if c[0][:2] == ["pr", "merge"]]
    unknown = subprocess.CompletedProcess([], 0, json.dumps({"state": "OPEN", "headRefName": "ms-261215-pr1",
                                                             "mergeable": "UNKNOWN"}), "")
    r_unk, _ = scenario("unknown", verify=unknown)
    r_dead, n_dead = scenario("dead", runs=[[bad_run]])
    r_norun, n_norun = scenario("norun", runs=[[]])
    ship_checks = [
        ("머지 실패 → merge_error · 배포 안 봄 · 알림 2회(이상)", r_merge.get("merge_error") == "not mergeable"
         and not r_merge.get("merged") and "deploy" not in r_merge and len(n_merge.calls) == 2
         and n_merge.calls[-1][0] == ALERT_TITLE and "머지 실패(not mergeable)" in n_merge.calls[-1][1]),
        ("배포 실패 → 한 번 재시도 · 풀리면 ok · 재시도 알림", r_retry["deploy"]["status"] == "ok" and r_retry["deploy"]["retried"]
         and len(reruns) == 1 and [c[0] for c in n_retry.calls].count(ALERT_TITLE) == 1
         and "자동 재시도" in n_retry.calls[0][1] and n_retry.calls[-1][1].endswith("머지·배포 완료 · 재시도함")),
        ("PR 확인 실패(CLOSED) → 머지 명령 안 부름 · 이상 알림", "OPEN 이 아님" in r_closed.get("merge_error", "")
         and merges_closed == [] and n_closed.calls[-1][0] == ALERT_TITLE),
        ("충돌 PR → 머지 안 함", "충돌" in r_conf.get("merge_error", "") and merges_conf == []),
        ("mergeable UNKNOWN 이 계속돼도 머지 시도", r_unk.get("merged") is True),
        ("머지 전에 PR 확인(view) 이 먼저", [c[0][:2] for c in gh_calls if c[0][:2] in (["pr", "view"], ["pr", "merge"])][:2]
         == [["pr", "view"], ["pr", "merge"]]),
        ("재시도 직후 옛 실패 상태는 무시", len(reruns) == 1),
        ("재시도해도 실패 → failed · 이상 알림 · 사유 꼬리", r_dead["deploy"]["status"] == "failed"
         and "Test failed: boom" in r_dead["deploy"].get("detail", "")
         and [c[0] for c in n_dead.calls].count(ALERT_TITLE) == 2),
        ("배포 런이 안 뜸 → no-run 이상 알림", r_norun["deploy"]["status"] == "no-run"
         and n_norun.calls[-1][0] == ALERT_TITLE and "배포 런이 안 뜸" in n_norun.calls[-1][1]),
    ]

    def git_with_branches(lines):
        return lambda args, cwd: subprocess.CompletedProcess(args, 0, "\n".join(lines) + "\n", "")

    checks = [
        ("A 만 → 통과", added_only("A\tnotes/invest/261214_x.html") == (True, ["notes/invest/261214_x.html"])),
        ("M 섞이면 거부", added_only("A\tnotes/a.html\nM\tnotes/invest/261214_한경-모닝루틴.html")[0] is False),
        ("R 도 거부", added_only("R100\tnotes/invest/a.html\tnotes/invest/b.html")[0] is False),
        ("notes 밖 A 는 목록에서 빠짐", added_only("A\tREADME\nA\tnotes/invest/x.html\n") == (True, ["notes/invest/x.html"])),
        ("PR 번호 이어 가기", pr_number("261215", git_with_branches(["ms-261215-pr1"])) == 2),
        ("리모트 번호도 셈 · 숫자 비교", pr_number("261215", git_with_branches(
            ["ms-261215-pr2", "origin/ms-261215-pr10", "ms-261214-pr40"])) == 11),
        ("첫 PR", pr_number("261215", git_with_branches([])) == 1),
        ("osascript 인자", _osascript_argv("t\"x", "a\nb") == ["osascript", "-e",
                                                               'display notification "a\\nb" with title "t\\"x"']),
        *ok_checks, *all_fail, *push_fail, *gh_fail, *ship_checks,
    ]
    shutil.rmtree(tmp, ignore_errors=True)
    print()
    bad = 0
    for label, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        bad += 0 if ok else 1
    print()
    return bad == 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        sys.exit(0 if selftest() else 1)
    print(__doc__)
