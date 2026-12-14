#!/usr/bin/env python3
"""
모닝스캔 runner — 터미널에서 받은 번호 선택을 작업 큐에 접수하고, 꺼져 있으면 runner 데몬을 띄운다.

    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py enqueue "2, 4 브리핑, 5 real-estate"
    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py start        # runner 가 꺼져 있으면 띄운다
    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py --selftest

- 입력은 쉼표로 나눈 항목마다 `번호 [형식] [폴더]` (순서 자유). 형식 = 브리핑/다이제스트/스터디, 폴더 = invest/real-estate/morning-routine.
  생략하면 candidates.json 의 기본값(skill·folder)을 쓴다. 같은 번호가 또 나오면 첫 항목만 쓴다.
- 후보 목록(candidates.json)은 scan_id 로부터 24시간 안에서만 유효하다.
- `worker_argv` · `worker_prompt` · `stage_from_event` · `failure_reason` 은 워커 실행 계층의 순수 함수다. `serve` (데몬) 는 아직 없다 — 이후 태스크에서 채운다.
"""

import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jobs import (CANDIDATES_PATH, FOLDERS, LOGS_DIR, RUNNER_PID, STAGES, JobError,  # noqa: E402
                  enqueue, pid_alive, read_json, validate, write_json_atomic)
from scan import BRIDGE_PORT, ROOT  # noqa: E402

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


# ponytail: 2026-12-15 사용자 결정 — 다이제스트는 가볍게(sonnet/medium), 스터디는 깊게(opus/high). 비용·품질을 보고 조정한다.
MODEL = {"news-briefing-digest": ("sonnet", "medium"), "youtube-study-note": ("opus", "high")}

# 2026-12-15 실측(설계 문서 9절)으로 확정한 목록. Write·Edit 는 notes/ 아래만 — dontAsk 에서 Write(notes/**) 가
# notes/invest/*.html 은 통과시키고 scripts/x.txt 는 거부하는 것을 확인했다(spike-write-scope.jsonl).
# 절대경로 transcript.py 패턴은 상대경로 패턴과 별개로 적어야 통과한다.
ALLOWED_TOOLS = [
    "Skill", "Read", "Write(notes/**)", "Edit(notes/**)", "Glob", "Grep",
    "Bash(.venv/bin/python scripts/transcript.py:*)",
    f"Bash({ROOT}/.venv/bin/python scripts/transcript.py:*)",
    "Bash(git status:*)", "Bash(git log:*)", "Bash(git diff:*)",
]

_NOTE_PATH_RE = re.compile(r"(^|/)notes/[^/]+/")


def worker_prompt(job: dict) -> str:
    """검증된 skill·video_id·folder 만 끼운다. 제목·채널 같은 외부 문자열은 넣지 않는다."""
    j = validate(job)
    return (f"{j['skill']} 스킬을 Skill 툴로 불러 그대로 따라 https://www.youtube.com/watch?v={j['video_id']} 의 노트를 만들어라. "
            f"저장 폴더는 notes/{j['folder']}/ 로 이미 정해졌다 — 묻지 말고, 다른 폴더(특히 self-study)를 고르지 마라. "
            "파일명 날짜는 영상 방송일이고, 같은 이름의 파일이 이미 있으면 -2 를 붙인다. "
            "transcript.py 는 상대경로 `.venv/bin/python scripts/transcript.py` 로 부른다. "
            "사용자에게 질문할 수 없는 무인 실행이다. 푸시하지 마라. 끝나면 만든 노트 파일 경로 한 줄만 출력하라.")


def worker_argv(job: dict) -> list[str]:
    model, effort = MODEL[validate(job)["skill"]]
    return ["claude", "-p", worker_prompt(job), "--model", model, "--effort", effort,
            "--setting-sources", "project", "--permission-mode", "dontAsk",
            "--output-format", "stream-json", "--verbose", "--allowedTools", *ALLOWED_TOOLS]


def _blocks(event: dict) -> list[dict]:
    content = (event.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _calls_transcript(block: dict) -> bool:
    return block.get("name") == "Bash" and "scripts/transcript.py" in str((block.get("input") or {}).get("command", ""))


def stage_from_event(event: dict, current: str) -> str:
    """assistant 의 툴 호출만 본다. 단계는 STAGES 순서에서 뒤로 가지 않는다."""
    if not isinstance(event, dict) or event.get("type") != "assistant":
        return current
    found = current
    for b in _blocks(event):
        if b.get("type") != "tool_use":
            continue
        inp = b.get("input") or {}
        if _calls_transcript(b):
            new = "자막 받는 중"
        elif b.get("name") in ("Write", "Edit") and _NOTE_PATH_RE.search(str(inp.get("file_path", ""))):
            new = "작성 중"
        else:
            continue
        if STAGES.index(new) > STAGES.index(found) if found in STAGES else True:
            found = new
    return found


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return ""


def failure_reason(events: list[dict], exit_code: int) -> str:
    """자막 실패 → 권한 거부 → result 텍스트 마지막 줄 → exit 코드 순."""
    transcript_ids, result = set(), None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            transcript_ids |= {b.get("id") for b in _blocks(ev) if b.get("type") == "tool_use" and _calls_transcript(b)}
        elif ev.get("type") == "user":
            for b in _blocks(ev):
                if b.get("type") == "tool_result" and b.get("tool_use_id") in transcript_ids:
                    text = _text(b.get("content"))
                    if b.get("is_error") or "자막 없음" in text or "자막이 비어" in text:
                        return "자막 없음"
        elif ev.get("type") == "result":
            result = ev
    if result:
        denials = result.get("permission_denials") or []
        if denials:
            return f"권한 거부: {(denials[0] or {}).get('tool_name', '?')}"
        lines = [ln for ln in str(result.get("result") or "").splitlines() if ln.strip()]
        if lines:
            return lines[-1].strip()
    return f"exit {exit_code}"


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


    # 실측 이벤트(spike-project-hook.jsonl · spike-abs.jsonl, 긴 필드는 줄임)
    ev_write = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Write", "input": {
        "file_path": "/Users/ymac/IdeaProjects/ai-projects/rich-to-be/.claude/worktrees/ms-spike-2/notes/invest/000000_spike2.html",
        "content": "<h1>spike2</h1>\n"}}]}}
    ev_tr = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {
        "command": "/Users/ymac/IdeaProjects/ai-projects/rich-to-be/.venv/bin/python scripts/transcript.py --selftest"}}]}}
    ev_tr_rel = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3", "name": "Bash", "input": {
        "command": ".venv/bin/python scripts/transcript.py https://www.youtube.com/watch?v=aircAruvnKk"}}]}}
    ev_user_ok = {"type": "user", "message": {"content": [{"tool_use_id": "t2", "type": "tool_result",
                                                           "content": "selftest OK", "is_error": False}]}}
    ev_user_fail = {"type": "user", "message": {"content": [{"tool_use_id": "t3", "type": "tool_result",
                                                             "content": "Exit code 1\n자막 없음 — 이 영상은 처리할 수 없다", "is_error": True}]}}
    ev_result = {"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
                 "result": "`selftest OK`: 통과했습니다.\n\nnotes/invest/260101_x.html"}
    ev_denied = {**ev_result, "permission_denials": [{"tool_name": "Write", "tool_use_id": "t9", "tool_input": {}}]}
    ev_init = {"type": "system", "subtype": "init", "session_id": "s"}
    dj = {"video_id": "aircAruvnKk", "skill": "news-briefing-digest", "folder": "morning-routine", "title": "제목XYZ", "channel": "채널ABC"}
    st = {**dj, "skill": "youtube-study-note"}
    re_ = {**dj, "folder": "real-estate"}
    argv_dj, argv_st = worker_argv(dj), worker_argv(st)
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
        ("다이제스트는 sonnet/medium", argv_dj[argv_dj.index("--model") + 1] == "sonnet"
         and argv_dj[argv_dj.index("--effort") + 1] == "medium"),
        ("스터디는 opus/high", argv_st[argv_st.index("--model") + 1] == "opus" and argv_st[argv_st.index("--effort") + 1] == "high"),
        ("argv 고정 순서", argv_dj[:2] == ["claude", "-p"] and argv_dj[3] == "--model"
         and argv_dj[argv_dj.index("--setting-sources") + 1] == "project"
         and argv_dj[argv_dj.index("--permission-mode") + 1] == "dontAsk"
         and argv_dj[argv_dj.index("--output-format") + 1] == "stream-json" and "--verbose" in argv_dj
         and argv_dj[argv_dj.index("--allowedTools") + 1:] == ALLOWED_TOOLS),
        ("Write·Edit 는 notes/** 로 좁힘", "Write(notes/**)" in ALLOWED_TOOLS and "Edit(notes/**)" in ALLOWED_TOOLS
         and "Write" not in ALLOWED_TOOLS and f"Bash({ROOT}/.venv/bin/python scripts/transcript.py:*)" in ALLOWED_TOOLS),
        ("프롬프트에 폴더 고정", "notes/real-estate/" in worker_prompt(re_) and "self-study" in worker_prompt(re_)),
        ("프롬프트에 영상·파일명·상대경로 규칙", "watch?v=aircAruvnKk" in worker_prompt(dj) and "방송일" in worker_prompt(dj)
         and "-2" in worker_prompt(dj) and ".venv/bin/python scripts/transcript.py" in worker_prompt(dj)),
        ("인자에 제목·채널 없음", all("제목XYZ" not in a and "채널ABC" not in a for a in argv_dj)),
        ("검증 실패 job 은 거부", raises(lambda: worker_prompt({**dj, "folder": "self-study"}))
         and raises(lambda: worker_argv({**dj, "video_id": "x; rm -rf"}))),
        ("transcript 호출 → 자막 단계", stage_from_event(ev_tr, "대기") == "자막 받는 중"
         and stage_from_event(ev_tr_rel, "대기") == "자막 받는 중"),
        ("notes Write → 작성 단계", stage_from_event(ev_write, "자막 받는 중") == "작성 중"),
        ("단계는 뒤로 안 감", stage_from_event(ev_tr, "작성 중") == "작성 중"),
        ("assistant 아닌 이벤트·빈 이벤트는 현재 유지", all(stage_from_event(e, "자막 받는 중") == "자막 받는 중"
                                          for e in (ev_init, ev_user_ok, ev_result, {"type": "rate_limit_event"}, {},
                                                    {"type": "assistant"}, {"type": "assistant", "message": {"content": "x"}}))),
        ("notes 밖 Write 는 무시", stage_from_event({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Write",
                                                     "input": {"file_path": "/r/scripts/x.txt"}}]}}, "대기") == "대기"),
        ("자막 실패 → 자막 없음", failure_reason([ev_tr_rel, ev_user_fail, ev_result], 1) == "자막 없음"),
        ("자막 성공 결과는 실패로 안 봄", failure_reason([ev_tr, ev_user_ok, ev_result], 1) == "notes/invest/260101_x.html"),
        ("권한 거부 사유", failure_reason([ev_denied], 1) == "권한 거부: Write"),
        ("result 마지막 줄", failure_reason([ev_init, ev_result], 1) == "notes/invest/260101_x.html"),
        ("result 없으면 exit 코드", failure_reason([ev_init], 137) == "exit 137" and failure_reason([], 2) == "exit 2"),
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
