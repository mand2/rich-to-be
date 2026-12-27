#!/usr/bin/env python3
"""
모닝스캔 runner — 터미널에서 받은 번호 선택을 작업 큐에 접수하고, 꺼져 있으면 runner 데몬을 띄운다.

    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py enqueue "2, 4 브리핑, 5 real-estate"
    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py enqueue --auto   # (정리됨) 없는 후보를 전부 접수
    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py start        # runner 가 꺼져 있으면 띄운다
    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py wait         # 지금 걸린 작업이 다 묶일 때까지 기다려 한 줄 요약
    .venv/bin/python .claude/skills/morning-scan/scripts/runner.py --selftest

- 입력은 쉼표로 나눈 항목마다 `번호 [형식] [폴더]` (순서 자유). 형식 = 브리핑/다이제스트/스터디, 폴더 = invest/real-estate/morning-routine.
  생략하면 candidates.json 의 기본값(skill·folder)을 쓴다. 같은 번호가 또 나오면 첫 항목만 쓴다.
- 후보 목록(candidates.json)은 scan_id 로부터 24시간 안에서만 유효하다.
- `worker_argv` · `worker_prompt` · `stage_from_event` · `failure_reason` 은 워커 실행 계층의 순수 함수다.
- `serve` (데몬, `start` 가 띄운다): pending/ 을 state.json 으로 옮기고, 작업마다 `.claude/worktrees/<브랜치>` 에서
  워커를 최대 3개 돌린다. 10분 넘으면 죽이고, 실행·대기가 0 이 되면 묶음을 batch.finish 에 넘기고, 30분 유휴면 끝난다.
  runner.pid 에 flock 을 걸어 한 개만 돈다. 살아 있는지도 PID 값이 아니라 그 flock 으로 본다(jobs.runner_alive).
- runner 가 SIGTERM 으로 끝나도 워커(`claude -p`, start_new_session 으로 띄운 별도 세션)는 죽지 않고 계속 돈다.
  감시를 잃은 그 작업은 다음 `start` 의 recover 가 `실패 · runner 재시작` 으로 표시한다 — 워커가 그 사이 커밋을
  끝냈어도 묶음(PR)에는 안 들어가고 worktree·브랜치만 남는다.
"""

import fcntl
import functools
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jobs import (CANDIDATES_PATH, FOLDERS, LOGS_DIR, PENDING_DIR, RUNNER_PID, STAGES, STATE_PATH,  # noqa: E402
                  JobError, enqueue, kst_today, read_json, runner_alive, validate, write_json_atomic)
from scan import BRIDGE_PORT, KST, ROOT  # noqa: E402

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


def auto_text(cands: dict, state: dict | None = None) -> str:
    """(정리됨) 표시가 없는 후보 전부 → `1, 3, 4` 형태의 선택 원문. 없으면 "".

    notes/ 에 아직 없어도 runner 가 이미 노트를 만들어 커밋한 영상(머지 실패로 PR 이 열려 있는 경우)은 뺀다 —
    다시 접수하면 같은 노트 경로를 추가하는 두 번째 PR 이 생겨 머지 충돌 난다. 실패한 건은 다시 시도한다.
    """
    made = {j.get("video_id") for j in ((state or {}).get("jobs") or {}).values() if j.get("stage") == "커밋됨"}
    return ", ".join(str(it["n"]) for it in cands.get("items", [])
                     if not it.get("done") and it.get("video_id") not in made)


def start_runner(spawn=subprocess.Popen, pid_path: Path = RUNNER_PID, logs_dir: Path = LOGS_DIR) -> bool:
    """runner 가 이미 살아 있으면 False, 새로 띄웠으면 True. 살아 있음은 PID 가 아니라 runner.pid 의 flock 으로 본다."""
    if runner_alive(pid_path):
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
        except (OSError, ValueError) as err:  # 디스크·권한, 제목의 lone surrogate(UnicodeEncodeError) — 이 번호만 실패, 다음은 계속
            lines.append(f"  실패: {numbers.get(job['video_id'])} — 파일 쓰기 오류: {err}")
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
            "transcript.py 는 상대경로 `.venv/bin/python scripts/transcript.py <URL>` 로, 다른 명령과 묶지 말고 "
            "(`;`·`&&`·파이프·리다이렉트 없이) 그 한 줄만 부른다 — 허용 목록이 명령 전체로 판정해 묶으면 거부된다. "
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


def _denied_ids(events: list[dict]) -> set:
    ids = set()
    for ev in events:
        if isinstance(ev, dict) and ev.get("type") == "result":
            ids |= {(d or {}).get("tool_use_id") for d in ev.get("permission_denials") or []}
    return ids


def failure_reason(events: list[dict], exit_code: int) -> str:
    """자막 실패 → 권한 거부 → result 텍스트 마지막 줄 → exit 코드 순.
    권한에 막힌 transcript.py 호출은 자막 실패가 아니다 (2026-12-16 `ls …; transcript.py …` 묶음이 거부됐는데 '자막 없음' 으로 찍혔다)."""
    transcript_ids, result, denied = set(), None, _denied_ids(events)
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            transcript_ids |= {b.get("id") for b in _blocks(ev) if b.get("type") == "tool_use" and _calls_transcript(b)}
        elif ev.get("type") == "user":
            for b in _blocks(ev):
                if (b.get("type") == "tool_result" and b.get("tool_use_id") in transcript_ids
                        and b.get("tool_use_id") not in denied):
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


# ------------------------------------------------------------------- serve (데몬)

# ponytail: 3 은 설계 3.2 의 사용자 결정이다. 구독 사용량 한도에 자주 걸리거나 로컬이 버거우면 줄인다.
MAX_PARALLEL = 3
# ponytail: 10분은 2026-12-27 사용자 결정. 그날까지 32건 중 성공한 작업은 최장 6.8분 — 정상 작업이 넘으면 늘린다.
TIMEOUT_SEC = 600
# ponytail: 30분은 설계 7¼ 사용자 결정. 터미널 접수는 runner 를 다시 띄우지만 패널 접수는 runner 가 꺼지면 막히므로, 패널을 오래 보고 고르면 늘린다.
IDLE_EXIT_SEC = 1800
# ponytail: 1초는 설계 3.2 권장(1~2초) 안에서 고른 값이다. 진행 페이지가 굼뜨면 줄이고 CPU 가 보이면 늘린다.
POLL_SEC = 1.0
# ponytail: 30초는 실측이 아니라 claude 가 SIGTERM 뒤 정리하기에 넉넉하다고 본 값이다. 정상 종료가 잘려 로그가 깨지면 늘린다.
KILL_GRACE_SEC = 30

RUNNING_STAGES = ("자막 받는 중", "작성 중")
DONE_STAGES = ("커밋됨", "실패")
WORKTREES = ".claude/worktrees"
BRANCH_RE = re.compile(r"^ms-(\d{6})-(\d+)$")
JOB_FIELDS = ("branch", "video_id", "title", "channel", "skill", "folder", "source", "stage",
              "created", "started", "ended", "reason", "note", "log")


def _order(branch: str) -> tuple:
    """ms-{yyMMdd}-{#} 를 날짜 → 번호(정수) 순으로. 형식이 아니면 맨 뒤."""
    m = BRANCH_RE.fullmatch(branch)
    return (0, m.group(1), int(m.group(2)), branch) if m else (1, "", 0, branch)


def _run(cmd: str):
    def run(args: list[str], cwd: Path, input: str | None = None) -> subprocess.CompletedProcess:
        try:  # input 이 있으면 stdin 으로 넘긴다 — 외부 문자열을 argv 에 싣지 않기 위해 (gh --body-file -)
            return subprocess.run([cmd, *args], cwd=cwd, capture_output=True, text=True, input=input)
        except OSError as err:  # worktree 가 없어진 cwd 등 — 데몬을 죽이지 말고 실패로 돌려준다
            return subprocess.CompletedProcess([cmd, *args], 127, "", str(err))
    return run


def _parse_lines(data: bytes) -> list[dict]:
    events = []
    for line in data.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            events.append(ev)
    return events


class Runner:
    """state.json 의 유일한 작성자. tick() 한 번이 접수 → 감시 → 시작 → 묶음 → 유휴 판정 한 바퀴다."""

    def __init__(self, *, git, spawn, clock, finish, root: Path = ROOT, state_path: Path = STATE_PATH,
                 pending_dir: Path = PENDING_DIR, logs_dir: Path = LOGS_DIR, killpg=os.killpg):
        self.git, self.spawn, self.clock, self.finish, self.killpg = git, spawn, clock, finish, killpg
        self.root, self.state_path = Path(root), Path(state_path)
        self.pending_dir, self.logs_dir = Path(pending_dir), Path(logs_dir)
        state = read_json(self.state_path, {})
        self.state = state if isinstance(state, dict) else {}
        self.state.setdefault("jobs", {})
        self.state.setdefault("batches", [])
        self.running: dict[str, dict] = {}  # 브랜치 → {"proc", "t0", "offset"}
        self.reaping: list[dict] = []        # 시간 초과로 죽인 {"proc", "t_kill", "hard"} — 좀비가 안 남게 poll 한다
        self.idle_since: float | None = None
        self.dirty = False

    # -- 상태

    def _now_iso(self) -> str:
        return datetime.fromtimestamp(self.clock(), KST).isoformat(timespec="seconds")

    def _set(self, branch: str, **fields) -> None:
        self.state["jobs"][branch].update(fields)
        self.dirty = True

    def _fail(self, branch: str, reason: str, **fields) -> None:
        self._set(branch, stage="실패", reason=reason, ended=self._now_iso(), **fields)

    def _save(self) -> None:
        write_json_atomic(self.state_path, self.state)
        self.dirty = False

    def _waiting(self) -> list[str]:
        return sorted((b for b, j in self.state["jobs"].items() if j.get("stage") == "대기" and not j.get("started")),
                      key=_order)

    # -- 한 바퀴

    def recover(self) -> None:
        """이 runner 가 띄우지 않은 실행 중 항목은 감시할 수 없다 → 실패로 닫는다."""
        for branch, job in self.state["jobs"].items():
            if branch in self.running:
                continue
            stage = job.get("stage")
            if stage in RUNNING_STAGES or (stage == "대기" and job.get("started")):
                self._fail(branch, "runner 재시작", last_stage=stage)
        if self.dirty:
            self._save()

    def _intake(self) -> bool:
        files = sorted(self.pending_dir.glob("*.json"), key=lambda p: _order(p.stem))
        for f in files:
            branch = f.stem
            if branch in self.state["jobs"]:
                continue  # 옮긴 뒤 지우기 전에 죽었던 경우
            raw = read_json(f, None)
            raw = raw if isinstance(raw, dict) else {}
            entry = {k: None for k in JOB_FIELDS}
            entry.update(branch=branch, batched=False,
                         created=raw.get("created") if isinstance(raw.get("created"), str) else None)
            try:
                if not BRANCH_RE.fullmatch(branch):
                    raise JobError(f"작업 파일 이름이 브랜치 형식이 아니다: {branch}")
                entry.update(validate(raw), stage="대기")
            except JobError as err:
                entry.update(stage="실패", reason=str(err), ended=self._now_iso(),
                             video_id=raw.get("video_id") if isinstance(raw.get("video_id"), str) else None)
            self.state["jobs"][branch] = entry
        if files:
            self._save()  # state 에 먼저 옮기고 나서 지운다 — 사이에 죽어도 작업을 잃지 않는다
            for f in files:
                f.unlink(missing_ok=True)
        return bool(files)

    def _start(self, branch: str) -> None:
        job = self.state["jobs"][branch]
        rel = f"{WORKTREES}/{branch}"
        wt = self.root / rel
        self._set(branch, started=self._now_iso())
        self._save()  # 띄운 뒤 저장 전에 죽어도 recover 가 started 를 보고 닫는다
        for args in (["fetch", "-q", "origin", "main"], ["worktree", "add", "-b", branch, rel, "origin/main"]):
            if self.git(args, self.root).returncode != 0:
                return self._fail(branch, "worktree 생성 실패")
        link = wt / ".venv"
        try:
            if not (link.exists() or link.is_symlink()):
                os.symlink(self.root / ".venv", link)
        except OSError:
            return self._fail(branch, "worktree 생성 실패")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        log = self.logs_dir / f"{branch}.jsonl"
        offset = log.stat().st_size if log.exists() else 0
        try:
            with open(log, "ab") as out:
                proc = self.spawn(worker_argv(job), cwd=str(wt), stdin=subprocess.DEVNULL, stdout=out,
                                  stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as err:
            return self._fail(branch, f"워커 실행 실패: {err}", log=str(log))
        self.running[branch] = {"proc": proc, "t0": self.clock(), "offset": offset, "start": offset}
        self._set(branch, log=str(log))

    def _new_events(self, branch: str, run: dict, final: bool = False) -> list[dict]:
        """offset 뒤의 완성된 줄만 읽는다. 마지막 줄이 쓰다 만 것이면 다음 틱에 이어 읽는다."""
        try:
            with open(self.state["jobs"][branch]["log"], "rb") as f:
                f.seek(run["offset"])
                data = f.read()
        except (OSError, TypeError):
            return []
        end = len(data) if final else data.rfind(b"\n") + 1
        run["offset"] += end
        return _parse_lines(data[:end])

    def _all_events(self, branch: str, run: dict) -> list[dict]:
        """실패 사유용으로 이번 실행 로그 전체를 한 번 읽는다 — 이벤트를 메모리에 쌓아 두지 않는다."""
        try:
            with open(self.state["jobs"][branch]["log"], "rb") as f:
                f.seek(run["start"])
                return _parse_lines(f.read())
        except (OSError, TypeError):
            return []

    def _watch(self, branch: str, run: dict) -> None:
        job, proc = self.state["jobs"][branch], run["proc"]
        code = proc.poll()
        stage = job["stage"]
        for ev in self._new_events(branch, run, final=code is not None):
            stage = stage_from_event(ev, stage)
        if stage != job["stage"]:
            self._set(branch, stage=stage)
        if code is None:
            if self.clock() - run["t0"] > TIMEOUT_SEC:
                try:
                    self.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                del self.running[branch]
                self.reaping.append({"proc": proc, "t_kill": self.clock(), "hard": False})
                self._fail(branch, f"시간 초과 ({TIMEOUT_SEC // 60}분)", last_stage=stage)
            return
        del self.running[branch]
        wt = self.root / WORKTREES / branch
        log = self.git(["log", "origin/main..HEAD", "--oneline"], wt)
        if code == 0 and log.returncode == 0 and log.stdout.strip():
            # 세 점: 워커 출발점 대비 — 다른 워커의 fetch 로 origin/main 이 앞서도 main 의 새 노트가 안 섞인다.
            # quotepath off: 한글 파일명이 "\355…" 로 인용돼 오지 않게.
            diff = self.git(["-c", "core.quotepath=off", "diff", "--name-only", "--diff-filter=A",
                             "origin/main...HEAD", "--", "notes"], wt)
            paths = [ln for ln in diff.stdout.splitlines() if ln.strip()] if diff.returncode == 0 else []
            self._set(branch, stage="커밋됨", ended=self._now_iso(), note=paths[0] if paths else None)
        else:
            self._fail(branch, failure_reason(self._all_events(branch, run), code), last_stage=stage)

    def _finish_batch(self) -> None:
        done = [b for b, j in self.state["jobs"].items() if j.get("stage") in DONE_STAGES and not j.get("batched")]
        if not done:
            return
        try:
            batch = dict(self.finish(self.state, kst_today()) or {})
        except Exception as err:  # noqa: BLE001 — 묶음 실패로 runner 가 죽으면 안 된다
            batch = {"error": str(err)}
        batch.setdefault("ended", self._now_iso())
        self.state["batches"].append(batch)
        for b in done:  # 성공이든 예외든 다시 묶지 않는다 — 무한 재시도 방지
            self.state["jobs"][b]["batched"] = True
        self.dirty = True

    def _reap(self) -> None:
        """SIGTERM 을 무시하면 KILL_GRACE_SEC 뒤 SIGKILL — 안 그러면 reaping 이 비지 않아 유휴 종료가 영영 안 온다."""
        alive = []
        for r in self.reaping:
            if r["proc"].poll() is not None:
                continue
            if not r["hard"] and self.clock() - r["t_kill"] >= KILL_GRACE_SEC:
                r["hard"] = True
                try:
                    self.killpg(r["proc"].pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
            alive.append(r)
        self.reaping = alive

    def tick(self) -> bool:
        busy = self._intake()
        for branch, run in list(self.running.items()):
            self._watch(branch, run)
        self._reap()
        for branch in self._waiting():
            if len(self.running) >= MAX_PARALLEL:
                break
            self._start(branch)
        if not self.running and not self._waiting():
            batches = len(self.state["batches"])
            self._finish_batch()
            busy = busy or len(self.state["batches"]) != batches
        busy = busy or bool(self.running or self.reaping or self._waiting())
        if self.dirty:
            self._save()
        if busy:
            self.idle_since = None
            return True
        if self.idle_since is None:
            self.idle_since = self.clock()
        return self.clock() - self.idle_since < IDLE_EXIT_SEC


# ponytail: 0.05초 × 20 = 최대 1초. 실측이 아니라 jobs.runner_alive 탐침(LOCK_SH 를 마이크로초 단위로 쥠)과
# 겹치는 순간만 넘기면 되는 값이다. 진짜 runner 가 떠 있을 때 두 번째 serve 가 1초 늦게 물러나는 비용뿐.
# runner.log 에 "runner 이미 실행 중" 이 나오는데 runner 가 안 떠 있으면(탐침이 더 오래 쥐게 되면) 늘린다.
LOCK_TRIES, LOCK_WAIT_SEC = 20, 0.05


def _lock_pid_file(pid_path: Path, tries: int = LOCK_TRIES, wait: float = LOCK_WAIT_SEC) -> int | None:
    """runner.pid 에 LOCK_EX 를 잡은 fd, 다른 runner 가 쥐고 있으면 None.

    탐침과 잠깐 겹쳐도 포기하지 않게 몇 번 다시 해 본다. 잡은 뒤 경로가 같은 inode 인지 확인한다 — 끝나는
    runner 가 unlink 한 옛 파일의 락을 쥐면 아무도 그 락을 못 보므로 두 번째 runner 가 뜰 수 있다.
    """
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(tries):
        fd = os.open(pid_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.fstat(fd).st_ino == os.stat(pid_path).st_ino:
                return fd
        except (BlockingIOError, FileNotFoundError):
            pass
        os.close(fd)
        time.sleep(wait)
    return None


def serve(pid_path: Path = RUNNER_PID) -> None:
    """flock 으로 한 개만 돈다. 그 flock 을 jobs.runner_alive 가 탐침한다 (PID 값은 사람이 보라고 적는다)."""
    fd = _lock_pid_file(pid_path)
    if fd is None:
        print("OK  runner 이미 실행 중")
        return
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # finally 로 PID 파일을 지우게
        import batch  # Task 8 — 없으면 여기서 ImportError
        git = _run("git")
        runner = Runner(git=git, spawn=subprocess.Popen, clock=time.time,
                        finish=functools.partial(batch.finish, git=git, gh=_run("gh"), notify=batch.osascript_notify))
        runner.recover()
        while runner.tick():
            time.sleep(POLL_SEC)
    finally:
        pid_path.unlink(missing_ok=True)
        os.close(fd)


# ------------------------------------------------------------------- selftest

class _FakeProc:
    def __init__(self, pid):
        self.pid, self.code = pid, None

    def poll(self):
        return self.code


def _serve_checks(base: Path, ev_tr: dict, ev_write: dict) -> list:
    """Runner 를 가짜 git·spawn·clock·finish·killpg 로 돌린다. 실제 git·claude 는 부르지 않는다."""
    root, pend, logs, state_path = base / "root", base / "pending", base / "logs", base / "state.json"
    root.mkdir(parents=True)
    now = [1000.0]
    git_calls, fail_wt, has_commit = [], {"ms-261215-5"}, set()

    def fake_git(args, cwd):
        git_calls.append((list(args), Path(cwd)))
        rc, out = 0, ""
        if args[:2] == ["worktree", "add"]:
            if args[3] in fail_wt:
                rc = 128
            else:
                (Path(cwd) / args[4]).mkdir(parents=True)
        elif args[0] == "log":
            out = "abc1234 invest: x.html\n" if Path(cwd).name in has_commit else ""
        elif "diff" in args:  # 진짜 git 처럼: quotepath off·세 점이 아니면 인용된 경로를 준다
            name = f"notes/invest/261215_{Path(cwd).name}_한경.html"
            ok = "core.quotepath=off" in args and "origin/main...HEAD" in args
            out = (name if ok else '"' + name.encode().decode("latin-1").encode("unicode_escape").decode() + '"') + "\n"
        return subprocess.CompletedProcess(args, rc, out, "")

    spawn_calls, procs = [], {}

    def fake_spawn(argv, **kw):
        name = Path(kw["cwd"]).name
        proc = _FakeProc(100 + len(spawn_calls))
        spawn_calls.append(types.SimpleNamespace(argv=argv, cwd=str(kw["cwd"]), kw=kw))
        procs[name] = proc
        kw["stdout"].write((json.dumps(ev_tr) + "\n").encode())
        if name == "ms-261215-1":  # 쓰다 만 마지막 줄 — 다음 틱에 이어 읽어야 한다
            kw["stdout"].write(json.dumps(ev_write)[:20].encode())
        return proc

    killed, finish_calls = [], []

    def fake_finish(state, today):
        finish_calls.append((today, sorted(b for b, j in state["jobs"].items() if not j.get("batched"))))
        if len(finish_calls) == 3:
            raise RuntimeError("cherry-pick 실패")
        return {"pr_branch": f"ms-{today}-pr{len(finish_calls)}", "url": "u", "branches": [], "skipped": []}

    def make(at=base, git=fake_git):
        return Runner(git=git, spawn=fake_spawn, clock=lambda: now[0], finish=fake_finish, root=root,
                      state_path=at / "state.json", pending_dir=at / "pending", logs_dir=at / "logs",
                      killpg=lambda pid, sig: killed.append((pid, sig)))

    def job(n, **over):
        return {"video_id": f"vid{n:08d}", "skill": "youtube-study-note", "folder": "invest",
                "title": f"제목{n}", "channel": "소수몽키", "source": "terminal",
                "branch": f"ms-261215-{n}", "created": "2026-12-15T09:00:00+09:00", **over}

    for n in range(1, 6):
        write_json_atomic(pend / f"ms-261215-{n}.json", job(n))
    write_json_atomic(pend / "ms-261215-6.json", job(6, folder="self-study"))

    r = make()
    r.recover()
    t1 = r.tick()
    jobs_ = r.state["jobs"]
    started3 = len(spawn_calls)
    pending_left = sorted(p.name for p in pend.iterdir())
    bad = dict(jobs_["ms-261215-6"])
    fetch_then_add = [a for a, _ in git_calls[:2]] == [
        ["fetch", "-q", "origin", "main"],
        ["worktree", "add", "-b", "ms-261215-1", ".claude/worktrees/ms-261215-1", "origin/main"]]
    venv = root / ".claude/worktrees/ms-261215-1/.venv"
    kw1 = spawn_calls[0].kw

    now[0] += 1
    r.tick()
    stage_tr = jobs_["ms-261215-1"]["stage"]
    with open(logs / "ms-261215-1.jsonl", "ab") as f:  # 쓰다 만 줄의 나머지
        f.write((json.dumps(ev_write)[20:] + "\n").encode())
    now[0] += 1
    r.tick()
    stage_write = jobs_["ms-261215-1"]["stage"]

    has_commit.add("ms-261215-1")
    procs["ms-261215-1"].code = 0
    procs["ms-261215-2"].code = 0  # 커밋 없음
    now[0] += 1
    t_wt = r.tick()  # 1·2 끝 → 4 시작, 5 는 worktree 실패
    one, two, five = (dict(jobs_[f"ms-261215-{n}"]) for n in (1, 2, 5))
    fourth_cwd = spawn_calls[3].cwd if len(spawn_calls) > 3 else ""
    spawned_after = len(spawn_calls)

    now[0] = 1000 + TIMEOUT_SEC + 1  # 3 은 1000 에 시작 → 초과, 4 는 1003 에 시작 → 아직
    r.tick()
    three, four_stage, killed_then = dict(jobs_["ms-261215-3"]), jobs_["ms-261215-4"]["stage"], list(killed)
    finish_before = len(finish_calls)
    has_commit.add("ms-261215-4")
    procs["ms-261215-4"].code = 0
    procs["ms-261215-3"].code = -15
    now[0] += 1
    r.tick()
    finish_one = len(finish_calls)
    first_batch_today, first_batch_jobs = finish_calls[0] if finish_calls else ("", [])
    all_batched = all(j.get("batched") for j in jobs_.values())
    now[0] += 1
    r.tick()
    finish_still_one = len(finish_calls)
    saved, keys_then = read_json(state_path, {}), set(jobs_)

    write_json_atomic(pend / "ms-261215-7.json", job(7))
    now[0] += 1
    r.tick()
    has_commit.add("ms-261215-7")
    procs["ms-261215-7"].code = 0
    now[0] += 1
    r.tick()
    finish_two = len(finish_calls)

    write_json_atomic(pend / "ms-261215-8.json", job(8))
    now[0] += 1
    r.tick()
    procs["ms-261215-8"].code = 1
    now[0] += 1
    r.tick()  # finish 가 예외 → 오류 묶음, 다시 부르지 않는다
    now[0] += 1
    r.tick()
    err_batch = r.state["batches"][-1] if r.state["batches"] else {}
    eight_batched = jobs_["ms-261215-8"].get("batched")
    finish_three = len(finish_calls)

    idle_ticks = []
    for dt in (0, 1799, 1):
        now[0] += dt
        idle_ticks.append(r.tick())

    write_json_atomic(state_path, {"jobs": {
        "ms-261215-20": {**job(20), "stage": "작성 중", "started": "x"},
        "ms-261215-21": {**job(21), "stage": "대기", "started": "x"},
        "ms-261215-22": {**job(22), "stage": "대기", "started": None},
        "ms-261215-23": {**job(23), "stage": "커밋됨", "started": "x"}}, "batches": []})
    r2 = make()
    r2.recover()
    rj = read_json(state_path, {}).get("jobs", {})

    # SIGTERM 을 무시하는 워커
    write_json_atomic(base / "r3/pending/ms-261215-30.json", job(30))
    r3 = make(base / "r3")
    now[0] = 10000.0
    r3.tick()
    p30 = procs["ms-261215-30"]
    now[0] += TIMEOUT_SEC + 1
    r3.tick()  # SIGTERM
    killed.clear()
    now[0] += 29
    r3.tick()
    no_kill_yet = killed == []
    now[0] += 1
    r3.tick()
    sigkill = killed == [(p30.pid, signal.SIGKILL)]
    p30.code = -9
    now[0] += 1
    r3.tick()
    reaped = r3.reaping == []
    idle3 = []
    for dt in (1, 1800):
        now[0] += dt
        idle3.append(r3.tick())

    # git 이 OSError 를 내는 경우 (worktree 가 사라진 cwd) — 진짜 git 래퍼
    missing = _run("git")(["log", "-1"], base / "no-such-worktree")
    r4 = make(base / "r4", git=_run("git"))
    r4.state["jobs"]["ms-261215-40"] = {**job(40), "stage": "작성 중", "started": "x", "log": None}
    r4.running["ms-261215-40"] = {"proc": types.SimpleNamespace(pid=1, poll=lambda: 0), "t0": now[0],
                                  "offset": 0, "start": 0}
    t4 = r4.tick()
    forty = r4.state["jobs"]["ms-261215-40"]

    # 띄우기 직전에 started 가 이미 저장돼 있어야 한다
    seen_started = []
    write_json_atomic(base / "r5/pending/ms-261215-50.json", job(50))
    r5 = make(base / "r5")
    r5.spawn = lambda argv, **kw: (seen_started.append(read_json(base / "r5/state.json", {})["jobs"]
                                                       ["ms-261215-50"].get("started")), _FakeProc(9))[1]
    r5.tick()

    order = sorted(["ms-261215-10", "ms-261215-9", "ms-261216-1"], key=_order)

    return [
        ("대기 5건 → 동시 3개만 시작", t1 is True and started3 == 3),
        ("대기 파일은 옮긴 뒤 지운다", pending_left == []),
        ("검증 실패 대기 파일 → 실패 기록", bad.get("stage") == "실패" and "self-study" in (bad.get("reason") or "")),
        ("fetch → worktree add 순서·상대경로", fetch_then_add),
        (".venv 링크", venv.is_symlink() and os.readlink(venv) == str(root / ".venv")),
        ("새 세션·DEVNULL·로그 append", kw1.get("start_new_session") is True and kw1.get("stdin") == subprocess.DEVNULL
         and kw1.get("stderr") == subprocess.STDOUT and spawn_calls[0].cwd.endswith(".claude/worktrees/ms-261215-1")
         and jobs_["ms-261215-1"]["log"] == str(logs / "ms-261215-1.jsonl")),
        ("워커 인자는 worker_argv", spawn_calls[0].argv == worker_argv(job(1))),
        ("로그 → 자막 단계", stage_tr == "자막 받는 중"),
        ("쓰다 만 줄은 이어 읽는다", stage_write == "작성 중"),
        ("하나 끝나면 4번째 시작 (번호 순)", fourth_cwd.endswith("ms-261215-4") and spawned_after == 4),
        ("커밋 있고 exit 0 → 커밋됨", one["stage"] == "커밋됨" and one["note"] == "notes/invest/261215_ms-261215-1_한경.html"
         and one["ended"]),
        ("커밋 없음 → 실패", two["stage"] == "실패" and two["reason"] == "exit 0"),
        ("worktree 실패 → 그 건만 실패, runner 계속", five["stage"] == "실패" and five["reason"] == "worktree 생성 실패"
         and t_wt is True),
        ("601초 → 시간 초과", three["stage"] == "실패" and three["reason"] == "시간 초과 (10분)"
         and three.get("last_stage") == "자막 받는 중" and killed_then == [(102, signal.SIGTERM)]),
        ("시간 안 된 건은 계속", four_stage == "자막 받는 중" and finish_before == 0),
        ("모두 끝나면 finish 1회", finish_one == 1 and finish_still_one == 1 and all_batched),
        ("finish 에 KST 오늘·묶을 건", first_batch_today == kst_today()
         and first_batch_jobs == [f"ms-261215-{n}" for n in range(1, 7)]),
        ("state.json 원자적 저장", set(saved.get("jobs", {})) == keys_then and len(saved.get("batches", [])) == 1
         and saved["batches"][0].get("ended")),
        ("묶음 뒤 새 접수 → 다음 묶음", finish_two == 2),
        ("finish 예외 → 오류 묶음, 재시도 없음", "cherry-pick 실패" in err_batch.get("error", "")
         and err_batch.get("ended") and eight_batched is True and finish_three == 3),
        ("1800초 유휴 → 종료", idle_ticks == [True, True, False]),
        ("재시작 복구", rj["ms-261215-20"]["stage"] == "실패" and rj["ms-261215-20"]["reason"] == "runner 재시작"
         and rj["ms-261215-21"]["stage"] == "실패"),
        ("복구는 안 시작한 대기·끝난 건을 안 건드림", rj["ms-261215-22"]["stage"] == "대기"
         and rj["ms-261215-23"]["stage"] == "커밋됨"),
        ("TERM 무시 → 30초 뒤 SIGKILL", no_kill_yet and sigkill),
        ("SIGKILL 뒤 회수 → 유휴 종료 가능", reaped and idle3 == [True, False]),
        ("git 래퍼: 없는 cwd → 127, 예외 없음", missing.returncode == 127 and missing.stderr),
        ("git OSError → 그 건만 실패, runner 계속", t4 is True and forty["stage"] == "실패"
         and "ms-261215-40" not in r4.running),
        ("띄우기 전에 started 저장", bool(seen_started) and bool(seen_started[0])),
        ("번호 순 정렬 (10 > 9, 날짜 먼저)", order == ["ms-261215-9", "ms-261215-10", "ms-261216-1"]),
    ]


def selftest():
    import threading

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

    live = tmp / "live.pid"  # runner 가 살아 있음 = runner.pid 에 LOCK_EX 를 쥐고 있음 (끝에서 푼다)
    live_fd = _lock_pid_file(live)
    dead = tmp / "dead.pid"  # 살아 있는 PID(이 프로세스)가 적혀 있지만 락이 없다 = PID 가 재사용된 죽은 runner
    dead.write_text(str(os.getpid()))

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
    # 2026-12-16 실측(ms-261216-2.jsonl): 묶은 명령이 dontAsk 에 거부됐는데 자막 없음으로 찍혔다
    ev_tr_combo = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t4", "name": "Bash", "input": {
        "command": "ls -la .venv 2>&1 | head -2; .venv/bin/python scripts/transcript.py \"https://www.youtube.com/watch?v=qrFvVRiT7BY\" 2>&1 | tail -20"}}]}}
    ev_user_denied = {"type": "user", "message": {"content": [{"tool_use_id": "t4", "type": "tool_result", "is_error": True,
        "content": "Permission to use Bash has been denied because Claude Code is running in don't ask mode."}]}}
    ev_result_denied = {**ev_result, "result": "노트를 만들지 못했습니다.",
                        "permission_denials": [{"tool_name": "Bash", "tool_use_id": "t4", "tool_input": {}}]}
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

    # enqueue 가 OSError 를 내도 그 번호만 실패로 보고하고 다음 번호는 접수된다
    kw_os = {"state_path": tmp / "os/state.json", "pending_dir": tmp / "os/pending", "counter_path": tmp / "os/counter.json"}
    real_enqueue = enqueue

    def flaky_enqueue(job, *a, **k):
        if job["video_id"] == vids[2]:
            raise OSError(28, "No space left on device")
        return real_enqueue(job, *a, **k)

    globals()["enqueue"] = flaky_enqueue
    try:
        os_out = enqueue_text("2, 4", now, cand_path=cpath, enqueue_kwargs=kw_os, spawn=fake_spawn,
                              pid_path=live, logs_dir=tmp / "logs")
    finally:
        globals()["enqueue"] = real_enqueue

    # 제목에 lone surrogate 가 있으면 pending 파일 쓰기가 UnicodeEncodeError(ValueError) — 그 번호만 실패
    sur_path = tmp / "sur.json"
    sur_c = {**c, "items": [{**it, "title": "깨진 제목 \ud800"} if it["n"] == 2 else it for it in c["items"]]}
    sur_path.write_text(json.dumps(sur_c, ensure_ascii=True), encoding="utf-8")
    kw_sur = {"state_path": tmp / "sur/state.json", "pending_dir": tmp / "sur/pending", "counter_path": tmp / "sur/counter.json"}
    try:
        sur_out = enqueue_text("2, 4", now, cand_path=sur_path, enqueue_kwargs=kw_sur, spawn=fake_spawn,
                               pid_path=live, logs_dir=tmp / "logs")
    except ValueError as err:
        sur_out = [f"예외 전파: {type(err).__name__}"]

    # serve 의 락: 탐침(LOCK_SH)과 잠깐 겹쳐도 잡고, 다른 runner 가 쥐고 있으면 포기한다
    probe_pid = tmp / "probe.pid"
    probe_pid.write_text("")
    probe_fd = os.open(probe_pid, os.O_RDONLY)
    fcntl.flock(probe_fd, fcntl.LOCK_SH)
    threading.Timer(0.15, lambda: (fcntl.flock(probe_fd, fcntl.LOCK_UN), os.close(probe_fd))).start()
    got_after_probe = _lock_pid_file(probe_pid, tries=20, wait=0.05)
    blocked = _lock_pid_file(live, tries=3, wait=0.01)
    probe_alive = runner_alive(probe_pid)
    if got_after_probe is not None:
        os.close(got_after_probe)
    live_no_spawn = start_runner(spawn=boom, pid_path=live, logs_dir=tmp / "logs")
    os.close(live_fd)

    w_state = {"jobs": {
        "ms-261215-1": {"stage": "커밋됨", "batched": True},
        "ms-261215-2": {"stage": "실패", "batched": True, "reason": "자막 없음"},
        "ms-261215-3": {"stage": "작성 중", "batched": False},
        "ms-261214-9": {"stage": "커밋됨", "batched": True}},
        "batches": [{"url": "https://github.com/o/r/pull/9", "branches": ["ms-261214-9"], "skipped": [], "failed": []},
                    {"url": "https://github.com/o/r/pull/12", "branches": ["ms-261215-1"], "skipped": [],
                     "failed": [["ms-261215-2", "자막 없음"]]}]}
    w_pend = tmp / "wait-pending"
    w_pend.mkdir()
    (w_pend / "ms-261215-10.json").write_text("{}")
    w_targets = wait_targets(w_state, w_pend)
    w_done = wait_summary(["ms-261215-1", "ms-261215-2"], w_state)
    w_polls = iter([{"jobs": {"ms-261215-3": {"stage": "작성 중"}}},
                    {"jobs": {"ms-261215-3": {"stage": "작성 중"}}},
                    {"jobs": {"ms-261215-3": {"stage": "커밋됨", "batched": True}},
                     "batches": [{"url": "https://github.com/o/r/pull/13", "branches": ["ms-261215-3"]}]}])
    w_sleeps = []
    w_loop = wait(poll=lambda: next(w_polls), sleep=w_sleeps.append, pending_dir=tmp / "no-pending")
    w_ticks = iter([0, 0, WAIT_LIMIT_SEC + 1])
    w_timeout = wait(poll=lambda: {"jobs": {"ms-261215-3": {"stage": "작성 중"}}}, sleep=lambda s: None,
                     clock=lambda: next(w_ticks), pending_dir=tmp / "no-pending")
    checks = [
        ("wait: 대상 = 안 묶인 작업 + pending, 번호 순", w_targets == ["ms-261215-3", "ms-261215-10"]),
        ("wait: 하나라도 안 묶였으면 None", wait_summary(["ms-261215-1", "ms-261215-3"], w_state) is None),
        ("wait: 요약 = 건수 · 해당 PR 만 · 실패 사유",
         w_done == "이상 · 모닝스캔 노트 1/2건 완료 · PR https://github.com/o/r/pull/12 · 2번 자막 없음"),
        ("wait: 묶일 때까지 폴링", w_loop == "모닝스캔 노트 1/1건 완료 · PR https://github.com/o/r/pull/13"
         and len(w_sleeps) == 1),
        ("wait: 머지·배포 완료는 정상 문구, 이상 접두어 없음", wait_summary(["ms-261215-1"], {"jobs": {"ms-261215-1": {
            "stage": "커밋됨", "batched": True}}, "batches": [{"url": "u", "branches": ["ms-261215-1"], "merged": True,
                                                            "deploy": {"status": "ok", "retried": False}}]})
         == "모닝스캔 노트 1/1건 완료 · PR u · 머지·배포 완료"),
        ("wait: 배포 이상·머지 실패 → 이상 접두어", all(wait_summary(["ms-261215-1"], {"jobs": {"ms-261215-1": {
            "stage": "커밋됨", "batched": True}}, "batches": [{"url": "u", "branches": ["ms-261215-1"], **extra}]}).startswith(
            "이상 · ") for extra in ({"merged": True, "deploy": {"status": "failed", "retried": True}},
                                    {"merge_error": "not mergeable"}))),
        ("auto: (정리됨) 없는 것만 · 이미 커밋된 영상 제외 · 없으면 빈 문자열",
         auto_text({"items": [{"n": 1, "video_id": "a", "done": False}, {"n": 2, "video_id": "b", "done": True},
                              {"n": 3, "video_id": "c", "done": False}, {"n": 4, "video_id": "d", "done": False}]},
                   {"jobs": {"x": {"video_id": "c", "stage": "커밋됨"}, "y": {"video_id": "d", "stage": "실패"}}}) == "1, 4"
         and auto_text({"items": [{"n": 1, "video_id": "a", "done": True}]}) == ""),
        ("wait: 대상 없으면 바로", wait(poll=lambda: {}, pending_dir=tmp / "no-pending") == "OK  기다릴 작업 없음"),
        ("wait: 시간 초과 FAIL", w_timeout.startswith("FAIL  20분 안에 안 끝남")),
        ("enqueue 제목 lone surrogate → 그 번호만 실패, 나머지 접수",
         any(ln.startswith("  실패: 2 — ") for ln in sur_out) and any(ln.startswith("접수") for ln in sur_out)
         and len(list((tmp / "sur/pending").glob("ms-*.json"))) == 1),
        ("serve 락: 탐침과 겹쳐도 다시 해서 잡는다", got_after_probe is not None and probe_alive is True),
        ("serve 락: 다른 runner 가 쥐고 있으면 None", blocked is None),
        ("_run input → stdin", _run("cat")([], tmp, input="본문 | x\n").stdout == "본문 | x\n"),
        ("PID 가 살아 있어도 락 없으면 띄움 (PID 재사용)", started is True),
        ("enqueue OSError → 그 번호만 실패, 나머지 접수",
         any(ln.startswith("  실패: 2 — ") and "No space left" in ln for ln in os_out)
         and any("접수 1건" in ln or ln.startswith("접수") for ln in os_out)
         and len(list((tmp / "os/pending").glob("ms-*.json"))) == 1),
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
        ("runner 살아 있으면(락) 안 띄움", live_no_spawn is False),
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
        ("거부된 자막 호출은 자막 없음이 아니다",
         failure_reason([ev_tr_combo, ev_user_denied, ev_result_denied], 1) == "권한 거부: Bash"),
        ("프롬프트가 묶지 말라고 한다", "묶지 말고" in worker_prompt(st)),
        ("result 마지막 줄", failure_reason([ev_init, ev_result], 1) == "notes/invest/260101_x.html"),
        ("result 없으면 exit 코드", failure_reason([ev_init], 137) == "exit 137" and failure_reason([], 2) == "exit 2"),
    ]
    # 비연속 요약은 단위로도 확인
    checks.append(("비연속 나열", _summary(["ms-261215-1", "ms-261215-3"]) == "ms-261215-1, ms-261215-3"))
    checks.append(("단건 요약", _summary(["ms-261215-7"]) == "ms-261215-7"))
    checks += _serve_checks(tmp / "serve", ev_tr, ev_write)
    print()
    bad = 0
    for label, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        bad += 0 if ok else 1
    print()
    return bad == 0


WAIT_POLL_SEC = 10
# ponytail: 워커 제한 10분 + 배포 확인 최대 10분. 4건 이상이라 큐가 밀리거나 배포를 재시도해 넘기면 늘린다.
WAIT_LIMIT_SEC = 1200


def wait_targets(state: dict, pending_dir: Path = PENDING_DIR) -> list:
    """지금 걸려 있는 작업 = state 에서 아직 묶이지 않은 것 + runner 가 아직 안 집은 pending/ 파일."""
    jobs = (state or {}).get("jobs") or {}
    targets = {b for b, j in jobs.items() if not j.get("batched")}
    targets |= {f.stem for f in Path(pending_dir).glob("ms-*.json")}
    return sorted(targets, key=lambda b: (b.rsplit("-", 1)[0], int(b.rsplit("-", 1)[1]) if b.rsplit("-", 1)[1].isdigit() else 0))


def _ship(batch: dict) -> str:
    """묶음 기록의 머지·배포 상태 한 토막 (batch.ship_summary 와 같은 문구). 머지를 안 한 묶음이면 빈 문자열."""
    import batch as batch_mod
    return batch_mod.ship_summary(batch)


def wait_summary(branches: list, state: dict) -> str | None:
    """branches 가 전부 묶였으면 휴대폰 알림용 한 줄, 아니면 None."""
    jobs = (state or {}).get("jobs") or {}
    if any(not jobs.get(b, {}).get("batched") for b in branches):
        return None
    urls, fails, ships = [], [], []
    for batch in (state or {}).get("batches") or []:
        members = set(batch.get("branches") or []) | {x[0] for x in (batch.get("skipped") or []) + (batch.get("failed") or [])}
        if members & set(branches) and batch.get("url") and batch["url"] not in urls:
            urls.append(batch["url"])
        if members & set(branches) and batch.get("error"):
            fails.append(f"PR 실패 {batch['error'][:60]}")
        if members & set(branches) and (ship := _ship(batch)):
            ships.append(ship)
            if not ship.startswith("머지·배포 완료"):
                fails.append("머지·배포 이상")
    for b in branches:
        j = jobs.get(b, {})
        if j.get("stage") != "커밋됨":
            fails.append(f"{b.rsplit('-', 1)[1]}번 {j.get('reason') or '실패'}")
    ok = sum(1 for b in branches if jobs.get(b, {}).get("stage") == "커밋됨")
    parts = [f"모닝스캔 노트 {ok}/{len(branches)}건 완료"] + [f"PR {u}" for u in urls] + ships + fails
    return ("이상 · " if fails else "") + " · ".join(parts)


def wait(poll=None, sleep=time.sleep, clock=time.monotonic, state_path: Path = STATE_PATH,
         pending_dir: Path = PENDING_DIR) -> str:
    poll = poll or (lambda: read_json(state_path, {}))
    branches = wait_targets(poll(), pending_dir)
    if not branches:
        return "OK  기다릴 작업 없음"
    start = clock()
    while True:
        msg = wait_summary(branches, poll())
        if msg:
            return msg
        if clock() - start > WAIT_LIMIT_SEC:
            return f"FAIL  {WAIT_LIMIT_SEC // 60}분 안에 안 끝남 ({', '.join(branches)}) · 진행: http://127.0.0.1:{BRIDGE_PORT}/progress"
        sleep(WAIT_POLL_SEC)


def main(argv):
    if "--selftest" in argv:
        sys.exit(0 if selftest() else 1)
    cmd, rest = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "enqueue":
        try:
            if rest == ["--auto"]:
                text = auto_text(load_candidates(CANDIDATES_PATH, datetime.now(timezone.utc)), read_json(STATE_PATH, {}))
                if not text:
                    print("접수 없음 · 새로 정리할 영상이 없다 (전부 정리됨)")
                    return
            else:
                text = " ".join(rest)
            lines = enqueue_text(text)
        except JobError as err:
            print(f"FAIL  {err}")
            sys.exit(1)
        print("\n".join(lines))
    elif cmd == "start":
        print("OK  runner 시작" if start_runner() else "OK  runner 이미 실행 중")
    elif cmd == "serve":
        serve()
    elif cmd == "wait":
        print(wait())
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
