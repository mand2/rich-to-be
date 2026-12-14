# Task 6 report
- runner.py: MODEL, ALLOWED_TOOLS, worker_prompt, worker_argv, stage_from_event, failure_reason + selftest (48 PASS, rc 0).
- Write(notes/**) verification (spike-write-scope.jsonl, sonnet, dontAsk, ms-spike-3 worktree): notes/invest/000000_x.html created (hook committed it), scripts/x.txt denied (permission_denials has Write). Worktree/branch removed, no remote branch.
- argv order per controller decision. stage_from_event matches notes path by regex (^|/)notes/<dir>/ since real file_path is absolute; Edit also counts as 작성 중.
- failure_reason: transcript.py Bash tool_result with is_error or "자막 없음"/"자막이 비어" -> 자막 없음; then permission_denials -> "권한 거부: <tool>"; then last non-empty line of result; then "exit N". (Real transcript.py failure = sys.exit(msg) -> Bash is_error with msg; failure event not captured live, fixture modeled on that wording.)
- worker_prompt/argv run jobs.validate, so bad values raise JobError.
