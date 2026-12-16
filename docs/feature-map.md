# Response recovery verification

T-260926-017, Athena, 2026-09-26 KST.

- Prerequisites: Python 3, temporary state/SQLite files and mocked local model and Telegram transports.
- Entry: `python3 -m unittest discover -s tests -q`.
- Steps: submit one question with malformed model content, flush its failure response, submit another with a valid answer, then reopen the bridge using the same temporary state.
- Expected: the failed question is absent from conversation history; the next answer is saved and sent through the mock transport; restart has no pending question to replay. Non-object JSON is reported as a safe connection error without including response bodies or URLs.
- Evidence: `tests/test_response_recovery.py` covers response shapes and `test_malformed_answer_does_not_replay_or_block_next_request` in `tests/test_runtime_regressions.py` covers queue/history recovery. Normal provider paths remain covered by existing tests.
- Boundary: no real model inference, Telegram send or production state modification. Actual network delivery and process restart require approved rollout; these tests do not guarantee exactly-once delivery across ambiguous network failures.

# Windows lock, installer, and console

- Prerequisites: Python 3.9+ . No real bot token and no Telegram network.
- Entry: `python -m unittest discover -s tests -v` (Linux: `python3`).
- Steps: two processes contend for one exclusive lock and the holder is killed; an open file is replaced; a temporary current-user logon task starts a sleeping `pythonw` and uninstall stops that process; the terminal prints Korean as UTF-8, exits on Ctrl+C, and restores the previous console code page. Closing the console window stops the process.
- Expected: only one lock succeeds, and the lock can be taken again after the holder dies. Replacing an open file leaves the new bytes. The temporary task is gone and that `pythonw` process is gone. Ctrl+C exits 0. On Windows the console output code page matches the value from before that process started. No process still has that config on its command line. Closing the console window also leaves no matching process. Installing starts the bridge immediately and again at the next logon. `--uninstall` stops the bridge if it is running.
- Evidence: `tests/test_file_lock.py`, `tests/test_install_windows.py`, `tests/test_console.py`, and `tests/test_bridge.py`. Linux Python 3.12.3: 81 tests, OK, 5 skipped. Linux Python 3.9.25: 81 tests, OK, 5 skipped. Windows Python 3.12.10: 81 tests, OK, 3 skipped. Commands and skip names are in the pull request.
- Boundary: PTY checks run on macOS and Linux only. macOS was not re-run. A Windows Python 3.9 portable was not available, so that run was not done. The program does not open a microphone or audio capture device. A Windows microphone-handle listing was not done. Closing the console used `EndTask` without force, not a mouse click on the title-bar button. A file opened on Windows without delete sharing still cannot be replaced; the open-file test grants delete sharing. The test workflow could not be pushed with the available token, so it is quoted in the pull request and was not run by GitHub Actions.
