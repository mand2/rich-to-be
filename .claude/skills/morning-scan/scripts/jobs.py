#!/usr/bin/env python3
"""
모닝스캔 작업 큐 계약 — bridge.py(HTTP)와 runner.py(접수 CLI·데몬)가 같이 쓰는 검증·카운터·원자적 쓰기·접수·중복 검사.

    .venv/bin/python .claude/skills/morning-scan/scripts/jobs.py --selftest   # 임시 디렉토리로 검증

- 작업 한 건은 `.work/jobs/pending/<브랜치>.json` 한 파일이다. 브랜치 이름은 `ms-{yyMMdd}-{n}` (KST, 하루 안에서 이어지는 정수).
- 접수(enqueue)는 중복 검사 + 번호 발급 + 파일 쓰기를 flock 하나 아래에서 한다 — 동시 접수에도 번호가 겹치지 않는다.
- state.json 은 runner 가 쓴다: {"jobs": {브랜치: {"video_id", "stage", ...}}, "batches": [...]}
- 외부에서 온 값은 validate() 화이트리스트를 통과한 것만 큐에 들어간다. 셸·명령 인자에는 title/channel 을 넣지 않는다.
"""

import fcntl
import json
import os
import re
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan import KST, ROOT  # noqa: E402  (scan 은 jobs 를 import 하지 않는다 — 순환 방지)

JOBS_DIR = ROOT / ".work/jobs"
PENDING_DIR = JOBS_DIR / "pending"
LOGS_DIR = JOBS_DIR / "logs"
STATE_PATH = JOBS_DIR / "state.json"
COUNTER_PATH = JOBS_DIR / "counter.json"
RUNNER_PID = JOBS_DIR / "runner.pid"
BRIDGE_PID = JOBS_DIR / "bridge.pid"
CANDIDATES_PATH = ROOT / ".work/morning-scan/candidates.json"

SKILLS = ("youtube-study-note", "news-briefing-digest")
FOLDERS = ("invest", "real-estate", "morning-routine")  # self-study 는 커밋·발행이 안 되는 폴더라 큐에서 뺀다
STAGES = ("대기", "자막 받는 중", "작성 중", "커밋됨", "실패", "PR 열림")
IN_FLIGHT_STAGES = ("대기", "자막 받는 중", "작성 중")

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
# ponytail: 길이 상한 200 은 실측값이 아니라 UI 카드에 들어갈 만한 임의 상한이다. 제목이 잘려 보이면 올린다.
TEXT_MAX = 200


class JobError(Exception):
    pass


def validate(job: dict) -> dict:
    """화이트리스트를 벗어나면 JobError. 정규화된 새 dict 를 돌려준다."""
    if not isinstance(job, dict):
        raise JobError("작업은 객체여야 한다")
    video_id, skill, folder = job.get("video_id"), job.get("skill"), job.get("folder")
    if not isinstance(video_id, str) or not VIDEO_ID_RE.fullmatch(video_id):
        raise JobError("video_id 는 11자 [A-Za-z0-9_-] 여야 한다")
    if skill not in SKILLS:
        raise JobError(f"모르는 스킬: {skill!r}")
    if folder not in FOLDERS:
        raise JobError(f"허용되지 않는 폴더: {folder!r}")
    out = {"video_id": video_id, "skill": skill, "folder": folder}
    for key in ("title", "channel", "source"):
        val = job.get(key)
        if val is None:
            continue
        if not isinstance(val, str):
            raise JobError(f"{key} 는 문자열이어야 한다")
        out[key] = val[:TEXT_MAX]
    return out


def kst_today(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(KST).strftime("%y%m%d")


def branch_name(today: str, n: int) -> str:
    return f"ms-{today}-{n}"


def read_json(path: Path, default):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default
    # default 가 None 이면 타입 제약 없음. 아니면 유효 JSON 이어도 타입이 다르면(dict 기대인데 list) default.
    return data if default is None or isinstance(data, type(default)) else default


def write_json_atomic(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


@contextmanager
def _locked(counter_path: Path):
    lock_path = Path(counter_path).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _next_number(today: str, path: Path) -> int:
    """락 없이 읽고 +1 후 쓴다 — 호출자가 락을 잡고 있어야 한다."""
    data = read_json(path, {})
    n = data.get("next", 1) if data.get("date") == today else 1
    write_json_atomic(path, {"date": today, "next": n + 1})
    return n


def next_number(today: str, path: Path = COUNTER_PATH) -> int:
    with _locked(path):
        return _next_number(today, path)


def in_flight(video_id: str, state: dict, pending_dir: Path = PENDING_DIR) -> str | None:
    for branch, info in (state.get("jobs") or {}).items():
        if info.get("video_id") == video_id and info.get("stage") in IN_FLIGHT_STAGES:
            return branch
    for f in sorted(Path(pending_dir).glob("*.json")):
        if read_json(f, {}).get("video_id") == video_id:
            return f.stem
    return None


def enqueue(job: dict, now: datetime | None = None, *, state_path: Path = STATE_PATH,
            pending_dir: Path = PENDING_DIR, counter_path: Path = COUNTER_PATH) -> str:
    job = validate(job)
    now = now or datetime.now(timezone.utc)
    with _locked(counter_path):
        busy = in_flight(job["video_id"], read_json(state_path, {}), pending_dir)
        if busy:
            raise JobError(f"이미 진행 중 · {busy}")
        branch = branch_name(kst_today(now), _next_number(kst_today(now), counter_path))
        write_json_atomic(Path(pending_dir) / f"{branch}.json",
                          {**job, "branch": branch, "created": now.astimezone(KST).isoformat(timespec="seconds")})
    return branch


def runner_alive(pid_path: Path) -> bool:
    """runner.pid 의 flock 을 누가 잡고 있으면 살아 있다 — runner.serve 가 살아 있는 동안 LOCK_EX 를 쥔다.

    PID 값은 보지 않는다. 죽은 runner 의 PID 가 다른 프로세스에 재사용돼도 락은 따라가지 않으므로 속지 않는다.
    LOCK_SH 로 잠깐만 잡아 본다 — 탐침끼리는 서로 안 막고, 막 뜨는 runner 는 serve 의 재시도가 받아 준다.
    """
    try:
        fd = os.open(pid_path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ------------------------------------------------------------------- selftest

def selftest():
    def raises(fn):
        try:
            fn()
        except JobError:
            return True
        return False

    def error_of(fn):
        try:
            fn()
        except JobError as err:
            return str(err)
        return ""

    ok_job = {"video_id": "j20BI5jMd7I", "skill": "youtube-study-note", "folder": "invest"}
    now = datetime(2026, 12, 14, 15, 30, tzinfo=timezone.utc)  # KST 12-15
    tmp = Path(tempfile.mkdtemp(prefix="jobs-selftest-"))
    c, st, pend = tmp / "counter.json", tmp / "state.json", tmp / "pending"

    def enq(job):
        return enqueue(job, now, state_path=st, pending_dir=pend, counter_path=c)

    def vid(i):
        return f"vid{i:08d}"

    c2 = tmp / "c2" / "counter.json"
    nums = [next_number("261215", c2) for _ in range(3)]
    next_after_three = read_json(c2, {}).get("next")
    after_change = next_number("261216", c2)
    next_after_change = read_json(c2, {}).get("next")

    first = enq(ok_job)
    dup = error_of(lambda: enq(ok_job))
    write_json_atomic(st, {"jobs": {"ms-261215-9": {"video_id": "WRITING0001", "stage": "작성 중"},
                                    "ms-261215-8": {"video_id": "DONE0000001", "stage": "커밋됨"}}, "batches": []})
    writing = error_of(lambda: enq({**ok_job, "video_id": "WRITING0001"}))
    committed = enq({**ok_job, "video_id": "DONE0000001"})
    pending_doc = read_json(pend / f"{first}.json", {})
    wrong_type = tmp / "wrong-type.json"
    wrong_type.write_text("[1, 2]")
    rj_wrong, rj_none = read_json(wrong_type, {}), read_json(wrong_type, None)

    results, errs = [], []
    lock = threading.Lock()

    def work(i):
        try:
            b = enq({**ok_job, "video_id": vid(i)})
            with lock:
                results.append(b)
        except Exception as e:  # noqa: BLE001
            with lock:
                errs.append(e)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    unlocked = tmp / "unlocked.pid"
    unlocked.write_text(str(os.getpid()))  # 살아 있는 PID 지만 락은 없다 = PID 재사용된 죽은 runner
    locked = tmp / "locked.pid"
    locked.write_text("999999")
    holder = os.open(locked, os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)  # serve 처럼 쥔다 (같은 프로세스여도 open 이 다르면 flock 은 충돌한다)
    alive_locked, alive_unlocked = runner_alive(locked), runner_alive(unlocked)
    fcntl.flock(holder, fcntl.LOCK_UN)
    alive_released = runner_alive(locked)
    os.close(holder)

    checks = [
        ("정상 검증", validate(ok_job)["folder"] == "invest"),
        ("self-study 거부", raises(lambda: validate({**ok_job, "folder": "self-study"}))),
        ("모르는 스킬 거부", raises(lambda: validate({**ok_job, "skill": "rm -rf"}))),
        ("셸 메타문자 videoId 거부", raises(lambda: validate({**ok_job, "video_id": "a;b$(x)`c`"}))),
        ("videoId 끝 개행 거부", raises(lambda: validate({**ok_job, "video_id": "j20BI5jMd7I\n"}))),
        ("title 은 문자열만", raises(lambda: validate({**ok_job, "title": 5}))),
        ("모르는 키는 버린다", "evil" not in validate({**ok_job, "evil": "x"})),
        ("브랜치 이름", branch_name("261215", 4) == "ms-261215-4"),
        ("카운터 이어 가기", nums == [1, 2, 3]),
        ("카운터 파일 next == 4", next_after_three == 4),
        ("날짜 바뀌면 1", after_change == 1),
        ("날짜 바뀐 뒤 next == 2", next_after_change == 2),
        ("KST 날짜", kst_today(now) == "261215"),
        ("접수 → 대기 파일", first == "ms-261215-1" and (pend / "ms-261215-1.json").exists()),
        ("대기 파일 내용", pending_doc.get("branch") == first and pending_doc.get("video_id") == "j20BI5jMd7I"
         and pending_doc.get("created", "").endswith("+09:00")),
        ("대기 중 같은 영상 거부", "이미 진행 중 · ms-261215-1" in dup),
        ("state 의 작성 중 영상 거부", "이미 진행 중 · ms-261215-9" in writing),
        ("커밋됨 영상은 다시 접수 허용", committed.startswith("ms-261215-")),
        ("동시 접수 8회 → 번호 중복 없음", not errs and len(set(results)) == 8),
        ("원자적 쓰기 임시 파일 안 남음", not list(pend.glob("*.tmp"))),
        ("read_json: 타입이 default 와 다르면 default", rj_wrong == {} and rj_none == [1, 2]),
        ("runner: 락 쥐고 있으면 살아 있음", alive_locked is True),
        ("runner: 살아 있는 PID 라도 락 없으면 죽음 (PID 재사용)", alive_unlocked is False),
        ("runner: 락 풀리면 죽음", alive_released is False),
        ("runner: PID 파일 없음", runner_alive(tmp / "none.pid") is False),
    ]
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
    print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
