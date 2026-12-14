#!/usr/bin/env python3
"""
모닝스캔 브리지 — 패널 페이지의 "정리하기" 버튼을 작업 큐 접수로 바꾸고, 진행 페이지를 보여 준다.

브리지는 접수만 한다. 버튼 요청을 검증해 `.work/jobs/pending/` 에 작업 파일 1개를 쓰면(jobs.enqueue) 실행은
runner.py 가 맡는다. 프로세스를 띄우거나 터미널에 입력하는 경로는 없다.

    .venv/bin/python .claude/skills/morning-scan/scripts/bridge.py --detach    # 세션과 분리해 띄운다 (이미 떠 있으면 그대로)
    .venv/bin/python .claude/skills/morning-scan/scripts/bridge.py             # 포그라운드로 띄운다
    .venv/bin/python .claude/skills/morning-scan/scripts/bridge.py --selftest  # 임시 디렉토리·임시 포트로 검증

- 페이지:   GET /            → .work/morning-scan/morning-scan.html (요청마다 새로 읽는다)
- 상태:     GET /health      → "ok morning-scan-bridge" (runner 가 꺼져 있으면 끝에 " runner-down")
- 버튼:     GET /note?v=<videoId>&skill=<스킬>[&folder=<폴더>]  → 접수 후 JSON {"ok": true, "branch": "ms-261215-4"}
            요청 헤더 `X-Morning-Scan: 1` 이 없으면 403. 상태를 바꾸는 GET 이라 아무 웹페이지나 <img>·fetch 로
            부를 수 있다(CSRF). 커스텀 헤더는 교차 출처에서 preflight(OPTIONS)를 요구하는데 이 서버는 OPTIONS 를
            허용하지 않고 Access-Control-Allow-Headers 도 안 내보내므로, 헤더를 붙일 수 있는 건 같은 출처 페이지뿐이다.
            제목·채널은 요청이 아니라 candidates.json 에서 채운다. 후보에 없는 영상은 거부한다.
            runner 가 꺼져 있고 launchd runner 에이전트(RUNNER_AGENT)도 없으면 409 — 접수만 되고 아무것도 돌지
            않는 상태를 만들지 않는다. 에이전트가 설치돼 있으면 pending/ 에 파일이 생기는 순간 launchd 가
            `runner.py start` 를 부르므로 runner 가 꺼져 있어도 접수한다 (브리지는 여전히 아무것도 실행하지 않는다).
- 진행:     GET /progress    → progress.html,  GET /state.json → runner 의 state.json + "runner": bool
- 포트는 scan.py 의 BRIDGE_PORT. 127.0.0.1 에만 묶는다. runner 가 꺼진 채(에이전트도 없이) 요청이 30분 없으면 스스로 끝난다.
- runner 켜짐/꺼짐은 PID 값이 아니라 runner.pid 의 flock 으로 본다 (jobs.runner_alive).
- 사용자가 `tailscale serve` 로 `/`(이 브리지)와 `/jobs`(→ /progress)를 자기 tailnet 에 의도적으로 노출해 두었다.
  원격에서는 진행 페이지만 쓸 수 있다 — 패널 버튼은 보는 기기의 127.0.0.1 을 부르므로 원격에선 동작하지 않는다.
  /note 는 위 X-Morning-Scan 헤더가 있어야 하므로 tailnet 의 다른 페이지가 접수를 일으킬 수도 없다.
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jobs import (BRIDGE_PID, CANDIDATES_PATH, COUNTER_PATH, LOGS_DIR, PENDING_DIR, RUNNER_PID,  # noqa: E402
                  STATE_PATH, JobError, enqueue, read_json, runner_alive, validate)
from runner import load_candidates  # noqa: E402
from scan import BRIDGE_PORT, DEFAULT_OUT, ROOT  # noqa: E402

HEALTH_TEXT = "ok morning-scan-bridge"
PROGRESS_HTML = Path(__file__).resolve().parent / "progress.html"
# ponytail: 1800초는 실측이 아니라 설계 결정(runner 유휴 종료와 같은 값)이다. 진행 페이지가 2초마다 부르므로 열어 두면 안 꺼진다.
# 페이지를 닫은 뒤 브리지가 너무 오래/짧게 남는다 싶으면 조정한다.
IDLE_SEC = 1800
IDLE_CHECK_SEC = 30
JSON_TYPE = "application/json; charset=utf-8"
# launchd 가 pending/ 을 지켜보다 runner 를 띄우는 에이전트. 설치 절차는 references/schedule.md.
RUNNER_AGENT = Path.home() / "Library" / "LaunchAgents" / "com.morningscan.runner.plist"
NOTE_HEADER = "X-Morning-Scan"  # /note 필수 헤더 (값 "1") — template.html 의 fetch 가 붙인다. CSRF 방어.


def default_paths() -> SimpleNamespace:
    return SimpleNamespace(page=DEFAULT_OUT, progress=PROGRESS_HTML, state=STATE_PATH, candidates=CANDIDATES_PATH,
                           pending=PENDING_DIR, counter=COUNTER_PATH, runner_pid=RUNNER_PID,
                           agent=RUNNER_AGENT)


def runner_ready(paths) -> bool:
    """접수해도 되는가 — runner 가 떠 있거나, launchd 에이전트가 pending/ 을 보고 띄워 줄 것이다."""
    return runner_alive(paths.runner_pid) or Path(paths.agent).exists()


def health_text(runner_up: bool) -> str:
    return HEALTH_TEXT if runner_up else f"{HEALTH_TEXT} runner-down"


def job_from_query(q: dict, cands: dict) -> dict:
    """버튼 쿼리(parse_qs 결과)를 작업으로. title/channel 은 후보 목록에서만 가져온다."""
    def one(key):
        return (q.get(key) or [""])[0]

    video_id = one("v")
    item = next((it for it in cands.get("items", []) if it.get("video_id") == video_id), None)
    if item is None:
        raise JobError("후보 목록에 없는 영상")
    return validate({"video_id": video_id, "skill": one("skill") or item.get("skill"),
                     "folder": one("folder") or item.get("folder"),
                     "title": item.get("title"), "channel": item.get("channel"), "source": "bridge"})


def state_payload(paths) -> dict:
    state = read_json(paths.state, None)
    if not isinstance(state, dict):
        state = {"jobs": {}, "batches": []}
    # 접수 직후 ~ runner 가 집기 전의 작업(pending/)도 보이게 단계 "대기" 로 합친다. state 에 있으면 state 가 우선.
    jobs = dict(state.get("jobs") or {})
    for f in sorted(Path(paths.pending).glob("*.json")):
        doc = read_json(f, {})
        if doc and f.stem not in jobs:
            jobs[f.stem] = {**doc, "branch": f.stem, "stage": "대기"}
    return {**state, "jobs": jobs, "runner": runner_alive(paths.runner_pid)}


def idle_expired(httpd, now: float) -> bool:
    return not runner_ready(httpd.paths) and now - httpd.last_request > IDLE_SEC


class Handler(BaseHTTPRequestHandler):
    server_version = "morning-scan-bridge"

    def _reply(self, status, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8", "replace") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # 읽기 전용 응답(/health·/state.json)은 file:// 로 연 페이지에서도 읽히게 둔다. /note 는 NOTE_HEADER 가
        # 필요한데, 교차 출처에서 그 헤더를 붙이면 preflight 가 걸리고 OPTIONS 를 허용하지 않으니 거기서 막힌다.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, obj):
        return self._reply(status, json.dumps(obj, ensure_ascii=False), JSON_TYPE)

    def _file(self, path, missing):
        try:
            return self._reply(200, Path(path).read_bytes(), "text/html; charset=utf-8")
        except FileNotFoundError:
            return self._reply(404, missing)

    def do_GET(self):
        self.server.last_request = time.monotonic()
        paths = self.server.paths
        url = urllib.parse.urlparse(self.path)
        if url.path == "/health":
            return self._reply(200, health_text(runner_ready(paths)))
        if url.path == "/":
            return self._file(paths.page, f"{paths.page} 가 없다 — scan.py 를 먼저 돌린다")
        if url.path == "/progress":
            return self._file(paths.progress, f"{paths.progress} 가 없다")
        if url.path == "/state.json":
            return self._json(200, state_payload(paths))
        if url.path == "/note":
            if self.headers.get(NOTE_HEADER) != "1":
                return self._json(403, {"ok": False, "error": f"{NOTE_HEADER} 헤더 없음"})
            return self._note(paths, urllib.parse.parse_qs(url.query))
        return self._reply(404, "not found")

    def _note(self, paths, q):
        if not runner_ready(paths):
            return self._json(409, {"ok": False, "error": "runner 꺼짐 · 모닝스캔을 다시 돌리세요"})
        try:
            now = datetime.now(timezone.utc)
            job = job_from_query(q, load_candidates(paths.candidates, now))
            branch = enqueue(job, now, state_path=paths.state, pending_dir=paths.pending, counter_path=paths.counter)
        except JobError as err:
            print(f"FAIL  {err}", flush=True)
            return self._json(400, {"ok": False, "error": str(err)})
        except Exception as err:  # noqa: BLE001 — 연결을 끊지 말고 버튼에 이유를 돌려준다
            print(f"FAIL  {type(err).__name__}: {err}", flush=True)
            return self._json(500, {"ok": False, "error": f"접수 실패: {type(err).__name__}"})
        print(f"접수  {branch}  {job['skill']} · {job['folder']} · {job['video_id']}", flush=True)
        return self._json(200, {"ok": True, "branch": branch})

    def log_message(self, *args):  # 기본 액세스 로그는 끈다 (진행 페이지가 2초마다 부른다). 접수/FAIL 줄만 남긴다.
        pass


def make_server(port: int, paths=None) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.paths = paths or default_paths()
    httpd.last_request = time.monotonic()
    return httpd


def already_running(port: int = BRIDGE_PORT) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as res:
            return res.read().decode("utf-8", "replace").startswith(HEALTH_TEXT)
    except (urllib.error.URLError, OSError):
        return False


def _watch_idle(httpd):
    while True:
        time.sleep(IDLE_CHECK_SEC)
        if idle_expired(httpd, time.monotonic()):
            print("OK  runner 꺼짐 + 요청 없음 30분 — 브리지 종료", flush=True)
            httpd.shutdown()
            return


def serve():
    if already_running():
        print(f"OK  브리지 이미 실행 중 http://127.0.0.1:{BRIDGE_PORT}/", flush=True)
        return
    httpd = make_server(BRIDGE_PORT)
    BRIDGE_PID.parent.mkdir(parents=True, exist_ok=True)
    BRIDGE_PID.write_text(f"{os.getpid()}\n")
    threading.Thread(target=_watch_idle, args=(httpd,), daemon=True).start()
    print(f"OK  브리지 시작 http://127.0.0.1:{BRIDGE_PORT}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        try:
            if BRIDGE_PID.read_text().strip() == str(os.getpid()):
                BRIDGE_PID.unlink()
        except FileNotFoundError:
            pass


def detach():
    """세션과 분리한 자식으로 serve() 를 띄운다. 자식이 /health 에 답할 때까지 잠깐 기다린다."""
    if already_running():
        print("OK  브리지 이미 실행 중", flush=True)
        return True
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOGS_DIR / "bridge.log", "ab") as log:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve())], cwd=ROOT, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(50):
        if already_running():
            print(f"OK  브리지 시작 http://127.0.0.1:{BRIDGE_PORT}/", flush=True)
            return True
        time.sleep(0.1)
    print(f"FAIL  브리지가 5초 안에 응답하지 않는다 — {LOGS_DIR / 'bridge.log'} 를 본다", file=sys.stderr, flush=True)
    return False


# ---- selftest

def selftest():
    import fcntl
    import io
    import shutil
    import tempfile

    def raises(fn):
        try:
            fn()
        except JobError:
            return True
        return False

    tmp = Path(tempfile.mkdtemp(prefix="bridge-selftest-"))
    now_kst = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=9)))
    cands = {"scan_id": now_kst.isoformat(), "items": [
        {"n": 1, "video_id": "GqTNwCSiS_k", "title": "한국경제신문 30분 만에 읽기 #모닝루틴", "channel": "한경 코리아마켓",
         "skill": "news-briefing-digest", "folder": "morning-routine"},
        {"n": 2, "video_id": "j20BI5jMd7I", "title": "엔비디아 실적 이후", "channel": "소수몽키",
         "skill": "youtube-study-note", "folder": "invest"},
        {"n": 3, "video_id": "SURROGATE01", "title": "깨진 제목 \ud800", "channel": "소수몽키",
         "skill": "youtube-study-note", "folder": "invest"},
    ]}
    (tmp / "candidates.json").write_text(json.dumps(cands, ensure_ascii=True), encoding="utf-8")
    (tmp / "page.html").write_text("<p>page</p>", encoding="utf-8")
    pending = tmp / "pending"
    paths = SimpleNamespace(page=tmp / "page.html", progress=PROGRESS_HTML, state=tmp / "state.json",
                            candidates=tmp / "candidates.json", pending=pending, counter=tmp / "counter.json",
                            runner_pid=tmp / "runner.pid", agent=tmp / "agent.plist")

    httpd = None
    real_stdout = sys.stdout  # finally 가 복구한다
    try:
        httpd = make_server(0, paths)  # 0 = 비어 있는 임시 포트
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        def request(path, method="GET", headers=None):
            if path.startswith("/note") and headers is None:
                headers = {NOTE_HEADER: "1"}  # 패널 버튼처럼. 헤더 없는 경우는 따로 headers={} 로 확인한다
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers=headers or {})
            try:
                with urllib.request.urlopen(req, timeout=5) as res:
                    return res.status, res.read().decode("utf-8")
            except urllib.error.HTTPError as err:
                return err.code, err.read().decode("utf-8")
            except (urllib.error.URLError, OSError) as err:
                return 0, str(err)

        def status_of(path):
            return request(path)[0]

        def get(path):
            return request(path)[1]

        def json_of(path):
            code, body = request(path)
            try:
                return code, json.loads(body)
            except ValueError:
                return code, {}

        note_q = "/note?v=j20BI5jMd7I&skill=youtube-study-note&folder=real-estate"
        sys.stdout = io.StringIO()  # 서버의 접수/FAIL 줄은 selftest 출력에 섞지 않는다
        down_note = json_of(note_q)
        down_health = get("/health")
        paths.runner_pid.write_text(str(os.getpid()))  # 살아 있는 PID 지만 락이 없다 = PID 가 재사용된 죽은 runner
        reused_health = get("/health")
        reused_note = status_of(note_q)
        held = os.open(paths.runner_pid, os.O_RDWR)
        fcntl.flock(held, fcntl.LOCK_EX)  # runner.serve 처럼 락을 쥔다 = runner 켜짐
        up_health = get("/health")
        nohdr_code, nohdr_body = request(note_q, headers={})
        badhdr_code = request(note_q, headers={NOTE_HEADER: "0"})[0]
        nohdr_pending = list(pending.glob("ms-*.json"))
        empty_state = json_of("/state.json")[1]
        ok_code, ok_body = json_of(note_q)
        pend_doc = read_json(pending / f"{ok_body.get('branch')}.json", {})
        dup_code, dup_body = json_of(note_q)
        unknown_code = status_of("/note?v=AAAAAAAAAAA&skill=youtube-study-note")
        evil_code = status_of("/note?v=GqTNwCSiS_k&skill=rm%20-rf")
        selfstudy_code = status_of("/note?v=GqTNwCSiS_k&skill=news-briefing-digest&folder=self-study")
        sur_code, sur_body = json_of("/note?v=SURROGATE01&skill=youtube-study-note")
        pending_state = json_of("/state.json")[1]
        (tmp / "state.json").write_text(json.dumps({"jobs": {"ms-261215-1": {"stage": "작성 중"}}, "batches": []}))
        full_state = json_of("/state.json")[1]
        won_branch = ok_body.get("branch", "")
        (tmp / "state.json").write_text(json.dumps({"jobs": {won_branch: {"stage": "작성 중"}}, "batches": []}))
        state_wins = json_of("/state.json")[1].get("jobs", {}).get(won_branch, {})
        state_has_runner = "runner" in json.loads(get("/state.json"))
        page_code, progress_code = status_of("/"), status_of("/progress")
        httpd.last_request = time.monotonic() - IDLE_SEC - 1
        idle_with_runner = idle_expired(httpd, time.monotonic())
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)
        idle_without_runner = idle_expired(httpd, time.monotonic())
        httpd.last_request = time.monotonic()
        fresh_without_runner = idle_expired(httpd, time.monotonic())
        down_state = json_of("/state.json")[1]
        paths.agent.write_text("<plist/>")  # launchd 에이전트 설치됨 — runner 는 꺼져 있다
        agent_health = get("/health")
        agent_note = json_of("/note?v=GqTNwCSiS_k&skill=news-briefing-digest")
        httpd.last_request = time.monotonic() - IDLE_SEC - 1
        agent_idle = idle_expired(httpd, time.monotonic())
        agent_state_runner = json_of("/state.json")[1].get("runner")
        paths.agent.unlink()
        preflight = urllib.request.Request(f"http://127.0.0.1:{port}/note", method="OPTIONS", headers={
            "Origin": "https://evil.example", "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": NOTE_HEADER.lower()})
        try:
            with urllib.request.urlopen(preflight, timeout=5) as res:
                opt_code, opt_allow = res.status, res.headers.get("Access-Control-Allow-Headers")
        except urllib.error.HTTPError as err:
            opt_code, opt_allow = err.code, err.headers.get("Access-Control-Allow-Headers")

        source = Path(__file__).read_text(encoding="utf-8").split("# ---- selftest")[0]
        progress_src = PROGRESS_HTML.read_text(encoding="utf-8") if PROGRESS_HTML.exists() else ""
        checks = [
            ("에이전트 있으면 runner 꺼져도 health 정상", agent_health == "ok morning-scan-bridge"),
            ("에이전트 있으면 runner 꺼져도 /note 접수", agent_note[0] == 200 and agent_note[1].get("ok") is True),
            ("에이전트 있으면 유휴 종료 안 함", agent_idle is False),
            ("state.json 의 runner 는 실제 생존만", agent_state_runner is False),
            ("health 문구", health_text(True) == "ok morning-scan-bridge" and health_text(False).endswith("runner-down")),
            ("후보에서 제목 채움", job_from_query({"v": ["j20BI5jMd7I"], "skill": ["youtube-study-note"]}, cands)["title"]
             .startswith("엔비디아")),
            ("후보에 없는 영상 거부", raises(lambda: job_from_query({"v": ["AAAAAAAAAAA"], "skill": ["youtube-study-note"]},
                                                           cands))),
            ("folder 생략 → 기본 폴더", job_from_query({"v": ["GqTNwCSiS_k"], "skill": ["news-briefing-digest"]}, cands)
             ["folder"] == "morning-routine"),
            ("skill 생략 → 기본 스킬", job_from_query({"v": ["j20BI5jMd7I"]}, cands)["skill"] == "youtube-study-note"),
            ("self-study 거부", raises(lambda: job_from_query({"v": ["j20BI5jMd7I"], "folder": ["self-study"]}, cands))),
            ("source = bridge", job_from_query({"v": ["j20BI5jMd7I"]}, cands)["source"] == "bridge"),
            ("cmux 코드 없음", "cmux" not in source.lower().replace("cmux 패널", "")),
            ("프로세스 실행은 detach 의 Popen 하나뿐", source.count("Popen(") == 1 and "shell=True" not in source),
            ("HTTP: health runner-down", down_health == "ok morning-scan-bridge runner-down"),
            ("HTTP: health runner 켜짐 (락)", up_health == "ok morning-scan-bridge"),
            ("HTTP: 살아 있는 PID 라도 락 없으면 runner-down · /note 409 (PID 재사용)",
             reused_health.endswith("runner-down") and reused_note == 409),
            ("HTTP: /note 헤더 없음 → 403 JSON · 접수 안 함", nohdr_code == 403
             and json.loads(nohdr_body or "{}").get("ok") is False and not nohdr_pending),
            ("HTTP: /note 헤더 값이 1 이 아니면 403", badhdr_code == 403),
            ("HTTP: OPTIONS preflight 는 허용 안 함 · Allow-Headers 없음", not 200 <= opt_code < 300 and opt_allow is None),
            ("OPTIONS 핸들러·Allow-Headers 헤더 코드 없음", "def do_OPTIONS" not in source
             and 'send_header("Access-Control-Allow-Headers"' not in source),
            ("HTTP: runner 꺼짐 → 409", down_note[0] == 409
             and down_note[1].get("error") == "runner 꺼짐 · 모닝스캔을 다시 돌리세요"),
            ("HTTP: 접수 → 대기 파일 생성", ok_code == 200 and ok_body.get("ok") is True
             and ok_body.get("branch", "").startswith("ms-") and any(pending.glob("ms-*.json"))),
            ("HTTP: 대기 파일 내용", pend_doc.get("title") == "엔비디아 실적 이후" and pend_doc.get("folder") == "real-estate"
             and pend_doc.get("channel") == "소수몽키" and pend_doc.get("source") == "bridge"),
            ("HTTP: 같은 영상 다시 → 400 이미 진행 중", dup_code == 400 and "이미 진행 중" in dup_body.get("error", "")),
            ("HTTP: 후보에 없는 영상 → 400", unknown_code == 400),
            ("HTTP: 모르는 스킬 → 400", evil_code == 400),
            ("HTTP: self-study → 400", selfstudy_code == 400),
            ("HTTP: 예외는 연결을 끊지 않고 500 JSON", sur_code == 500 and sur_body.get("ok") is False),
            ("HTTP: /state.json 에 runner 필드", state_has_runner),
            ("HTTP: state 없으면 빈 jobs·batches", empty_state.get("jobs") == {} and empty_state.get("batches") == []),
            ("HTTP: state 내용 전달", full_state.get("jobs", {}).get("ms-261215-1", {}).get("stage") == "작성 중"
             and full_state.get("runner") is True),
            ("HTTP: 접수 직후 pending 작업이 단계 '대기' 로 보인다", pending_state.get("jobs", {}).get(won_branch, {}).get("stage") == "대기"
             and pending_state["jobs"][won_branch].get("title") == "엔비디아 실적 이후"),
            ("HTTP: state 에 같은 브랜치가 있으면 state 우선", state_wins == {"stage": "작성 중"}),
            ("HTTP: runner 꺼지면 state 의 runner = false", down_state.get("runner") is False),
            ("HTTP: / 200", page_code == 200),
            ("HTTP: /progress 200", progress_code == 200),
            ("진행 페이지는 /state.json 을 2초마다", "/state.json" in progress_src and "2000" in progress_src),
            ("유휴: runner 살아 있으면 안 끝남", idle_with_runner is False),
            ("유휴: runner 꺼짐 + 30분 무요청 → 끝", idle_without_runner is True),
            ("유휴: 최근 요청 있으면 안 끝남", fresh_without_runner is False),
            ("포트는 scan.py 와 공유", isinstance(BRIDGE_PORT, int) and 1024 < BRIDGE_PORT < 65536),
        ]
    finally:  # 예외가 나도 stdout 복구 · 서버 종료 · 임시 폴더 삭제
        sys.stdout = real_stdout
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(tmp, ignore_errors=True)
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
    if "--detach" in argv:
        sys.exit(0 if detach() else 1)
    serve()


if __name__ == "__main__":
    main(sys.argv[1:])
