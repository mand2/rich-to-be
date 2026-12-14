#!/usr/bin/env python3
"""
모닝스캔 runner — 터미널에서 받은 번호 선택을 작업 큐에 접수하고, 꺼져 있으면 runner 데몬을 띄운다.

    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py enqueue "2, 4 브리핑, 5 real-estate"
    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py start        # runner 가 꺼져 있으면 띄운다
    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py --selftest

- 입력은 쉼표로 나눈 항목마다 `번호 [형식] [폴더]` (순서 자유). 형식 = 브리핑/다이제스트/스터디, 폴더 = invest/real-estate/morning-routine.
  생략하면 candidates.json 의 기본값(skill·folder)을 쓴다. 같은 번호가 또 나오면 첫 항목만 쓴다.
- 후보 목록(candidates.json)은 scan_id 로부터 24시간 안에서만 유효하다.
- `serve` (데몬) 는 아직 없다 — 이후 태스크에서 채운다.
"""

import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jobs import (CANDIDATES_PATH, FOLDERS, LOGS_DIR, RUNNER_PID, JobError,  # noqa: E402
                  enqueue, pid_alive, read_json, write_json_atomic)
from scan import BRIDGE_PORT  # noqa: E402

SKILL_WORDS = {"브리핑": "news-briefing-digest", "다이제스트": "news-briefing-digest", "스터디": "youtube-study-note"}
SKILL_LABEL = {"news-briefing-digest": "브리핑", "youtube-study-note": "스터디"}
# ponytail: 24시간은 모닝스캔이 "지난 24시간 업로드"를 보는 창과 맞춘 값이다. 하루 두 번 스캔하게 되면 줄인다.
CANDIDATES_TTL = timedelta(hours=24)
NO_SELECTION = ("", "없음")


def load_candidates(path: Path, now: datetime) -> dict:
    stale = JobError("후보 목록이 24시간을 넘었다 — 모닝스캔을 다시 돌려라")
    cands = read_json(path, None)
    if not isinstance(cands, dict):
        raise stale
    try:
        scanned = datetime.fromisoformat(cands["scan_id"])
    except (KeyError, TypeError, ValueError):
        raise stale from None
    if scanned.tzinfo is None:
        scanned = scanned.replace(tzinfo=timezone.utc)
    if now - scanned > CANDIDATES_TTL:
        raise stale
    return cands


def parse_selection(text: str, cands: dict) -> tuple[list[dict], list[str]]:
    """`2, 4 브리핑, 5 real-estate` → (job 목록, 오류 줄 목록). 오류가 있는 항목만 빠지고 나머지는 접수된다."""
    text = (text or "").strip()
    if text in NO_SELECTION:
        return [], []
    items = {it.get("n"): it for it in cands.get("items", [])}
    jobs, errors, seen = [], [], set()
    for raw in text.split(","):
        raw = raw.strip()
        if not raw:
            continue
        number, skill, folder, unknown, extra_numbers = None, None, None, [], []
        for tok in raw.split():
            if tok.isascii() and tok.isdigit():
                if number is None:
                    number = int(tok)
                else:
                    extra_numbers.append(tok)
            elif tok in SKILL_WORDS:
                skill = SKILL_WORDS[tok]
            elif tok in FOLDERS:
                folder = tok
            elif tok == "self-study":
                errors.append(f"{raw} — self-study 는 이 경로에서 못 쓴다")
                break
            else:
                unknown.append(tok)
        else:
            if number is None:
                errors.append(f"{raw} — 번호가 없다")
            elif extra_numbers:
                errors.append(f"{raw} — 번호가 둘 이상: {', '.join(extra_numbers)}")
            elif unknown:
                errors.append(f"{raw} — 모르는 단어: {', '.join(unknown)}")
            elif number in seen:
                pass  # 같은 번호는 첫 항목만
            elif number not in items:
                errors.append(f"{number} — 목록에 없는 번호")
            else:
                seen.add(number)
                it = items[number]
                jobs.append({"video_id": it.get("video_id"), "skill": skill or it.get("skill"),
                             "folder": folder or it.get("folder"),
                             "title": it.get("title"), "channel": it.get("channel")})
    return jobs, errors


def start_runner(spawn=subprocess.Popen, pid_path: Path = RUNNER_PID, logs_dir: Path = LOGS_DIR) -> bool:
    """runner 가 이미 살아 있으면 False, 새로 띄웠으면 True."""
    if pid_alive(pid_path):
        return False
    logs_dir.mkdir(parents=True, exist_ok=True)
    with open(logs_dir / "runner.log", "ab") as log:
        spawn([sys.executable, str(Path(__file__).resolve()), "serve"],
              start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    return True


def _summary(branches: list[str]) -> str:
    prefix, _, first = branches[0].rpartition("-")
    nums = [b.rpartition("-")[2] for b in branches]
    same_prefix = all(b.rpartition("-")[0] == prefix for b in branches)
    if len(branches) > 1 and same_prefix and all(n.isdigit() for n in nums) \
            and [int(n) for n in nums] == list(range(int(first), int(first) + len(nums))):
        return f"{branches[0]}~{nums[-1]}"
    return ", ".join(branches)


def enqueue_text(text: str, now: datetime | None = None, *, cand_path: Path = CANDIDATES_PATH,
                 enqueue_kwargs: dict | None = None, spawn=subprocess.Popen,
                 pid_path: Path = RUNNER_PID, logs_dir: Path = LOGS_DIR) -> list[str]:
    """원문을 접수하고 출력할 줄 목록을 돌려준다. 후보 목록이 못 쓰는 상태면 JobError."""
    now = now or datetime.now(timezone.utc)
    cands = load_candidates(cand_path, now)
    jobs, errors = parse_selection(text, cands)
    lines = [f"  건너뜀: {e}" for e in errors]
    numbers = {it.get("video_id"): it.get("n") for it in cands.get("items", [])}
    accepted = []
    for job in jobs:
        try:
            branch = enqueue(job, now, **(enqueue_kwargs or {}))
        except JobError as err:
            lines.append(f"  건너뜀: {numbers.get(job['video_id'])} — {err}")
            continue
        accepted.append(branch)
        lines.insert(len(accepted) - 1,
                     f"  {branch}  [{SKILL_LABEL[job['skill']]} · {job['folder']}]  {job.get('channel')}: {job.get('title')}")
    if not accepted:
        lines.append("접수 없음")
        return lines
    start_runner(spawn, pid_path, logs_dir)
    lines.append(f"접수 {_summary(accepted)} · 진행: http://127.0.0.1:{BRIDGE_PORT}/progress")
    return lines


# ------------------------------------------------------------------- selftest

def selftest():
    def raises(fn):
        try:
            fn()
        except JobError:
            return True
        return False

    now = datetime(2026, 12, 15, 0, 30, tzinfo=timezone.utc)  # KST 12-15 09:30
    kst_iso = (now - timedelta(hours=1)).astimezone(timezone(timedelta(hours=9))).isoformat()
    vids = {n: f"vid{n}{'x' * 7}A"[:11] for n in range(1, 6)}
    defaults = {1: ("news-briefing-digest", "morning-routine"), 2: ("youtube-study-note", "invest"),
                3: ("youtube-study-note", "invest"), 4: ("youtube-study-note", "real-estate"),
                5: ("youtube-study-note", "invest")}
    c = {"scan_id": kst_iso, "items": [
        {"n": n, "section": "new", "video_id": vids[n], "title": f"제목{n}", "channel": "소수몽키",
         "skill": defaults[n][0], "folder": defaults[n][1], "done": False} for n in range(1, 6)]}

    tmp = Path(tempfile.mkdtemp(prefix="runner-selftest-"))
    cpath, old_path = tmp / "candidates.json", tmp / "old.json"
    write_json_atomic(cpath, c)
    write_json_atomic(old_path, {**c, "scan_id": (now - timedelta(hours=25)).isoformat()})
    kw = {"state_path": tmp / "state.json", "pending_dir": tmp / "pending", "counter_path": tmp / "counter.json"}

    live = tmp / "live.pid"
    live.write_text(str(__import__("os").getpid()))
    dead = tmp / "dead.pid"
    dead.write_text("999999")

    def boom(*a, **k):
        raise AssertionError("띄우면 안 된다")

    spawned = []

    def fake_spawn(cmd, **k):
        spawned.append((cmd, k))

    def run(text, pid=dead):
        return enqueue_text(text, now, cand_path=cpath, enqueue_kwargs=kw, spawn=fake_spawn,
                            pid_path=pid, logs_dir=tmp / "logs")

    def ps(text):
        return parse_selection(text, c)

    started = start_runner(spawn=fake_spawn, pid_path=dead, logs_dir=tmp / "logs")
    cmd, spk = spawned[0] if spawned else ([], {})
    spawned.clear()

    out1 = run("2, 4 브리핑, 5 real-estate")
    spawn_count = len(spawned)
    dup = run("2")
    dup_spawns = len(spawned) - spawn_count
    spawned.clear()
    mixed = run("1, 7", pid=live)
    none_out = run("없음")
    split = run("3, 9, 4 스터디")  # 3,4 접수 (4 는 두 번째 호출에서 이미 접수됨 → 중복 건너뜀)

    checks = [
        ("번호만 → 기본값", ps("2")[0][0]["skill"] == "youtube-study-note"),
        ("형식 덮어쓰기", ps("4 브리핑")[0][0]["skill"] == "news-briefing-digest"),
        ("폴더 덮어쓰기", ps("5 real-estate")[0][0]["folder"] == "real-estate"),
        ("순서 자유", ps("real-estate 스터디 5")[0][0]["folder"] == "real-estate"),
        ("여러 건", [j["video_id"] for j in ps("2, 4 브리핑, 5 real-estate")[0]] == [vids[2], vids[4], vids[5]]),
        ("범위 밖 번호", ps("7") == ([], ["7 — 목록에 없는 번호"])),
        ("모르는 단어", ps("2 요약")[1] == ["2 요약 — 모르는 단어: 요약"]),
        ("self-study 거부", ps("2 self-study")[1][0].endswith("self-study 는 이 경로에서 못 쓴다")
         and ps("2 self-study")[0] == []),
        ("빈 입력·없음", ps("") == ([], []) and ps("없음") == ([], [])),
        ("같은 번호는 첫 항목만", [j["skill"] for j in ps("2 브리핑, 2 스터디")[0]] == ["news-briefing-digest"]),
        ("번호 없는 항목", ps("브리핑")[1] == ["브리핑 — 번호가 없다"]),
        ("오류 항목만 빠지고 나머지는 남는다", len(ps("2, 7")[0]) == 1 and len(ps("2, 7")[1]) == 1),
        ("24시간 지난 목록 거부", raises(lambda: load_candidates(old_path, now))),
        ("목록 없음 거부", raises(lambda: load_candidates(tmp / "none.json", now))),
        ("24시간 안 목록 통과", load_candidates(cpath, now)["scan_id"] == kst_iso),
        ("runner 살아 있으면 안 띄움", start_runner(spawn=boom, pid_path=live, logs_dir=tmp / "logs") is False),
        ("죽어 있으면 띄움", started is True and cmd[1:] == [str(Path(__file__).resolve()), "serve"]),
        ("새 세션·DEVNULL·로그", spk.get("start_new_session") is True and spk.get("stdin") == subprocess.DEVNULL
         and (tmp / "logs" / "runner.log").exists()),
        ("확인 줄 형식", out1[0] == "  ms-261215-1  [스터디 · invest]  소수몽키: 제목2"),
        ("형식·폴더 표시", out1[1] == "  ms-261215-2  [브리핑 · real-estate]  소수몽키: 제목4"
         and out1[2].startswith("  ms-261215-3  [스터디 · real-estate]")),
        ("연속이면 범위 요약", out1[-1] == f"접수 ms-261215-1~3 · 진행: http://127.0.0.1:{BRIDGE_PORT}/progress"),
        ("접수되면 runner 한 번 띄움", spawn_count == 1),
        ("중복은 건너뜀 줄 + 접수 없음", dup == ["  건너뜀: 2 — 이미 진행 중 · ms-261215-1", "접수 없음"]),
        ("접수 0건이면 안 띄움", dup_spawns == 0),
        ("오류 줄이 확인 줄 뒤에 온다", mixed[0].startswith("  ms-261215-4  [브리핑 · morning-routine]")
         and mixed[1] == "  건너뜀: 7 — 목록에 없는 번호"),
        ("없음 → 접수 없음", none_out == ["접수 없음"]),
        ("비연속 요약", split[-1].startswith("접수 ms-261215-5") and "~" not in split[-1]),
        ("중복 줄 포함", any("건너뜀: 4 — 이미 진행 중" in s for s in split)),
    ]
    # 비연속 요약은 단위로도 확인
    checks.append(("비연속 나열", _summary(["ms-261215-1", "ms-261215-3"]) == "ms-261215-1, ms-261215-3"))
    checks.append(("단건 요약", _summary(["ms-261215-7"]) == "ms-261215-7"))
    print()
    bad = 0
    for label, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        bad += 0 if ok else 1
    print()
    return bad == 0


def main(argv):
    if "--selftest" in argv:
        sys.exit(0 if selftest() else 1)
    cmd, rest = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "enqueue":
        try:
            lines = enqueue_text(" ".join(rest))
        except JobError as err:
            print(f"FAIL  {err}")
            sys.exit(1)
        print("\n".join(lines))
    elif cmd == "start":
        print("OK  runner 시작" if start_runner() else "OK  runner 이미 실행 중")
    elif cmd == "serve":
        print("FAIL  serve 는 아직 없다")
        sys.exit(1)
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
