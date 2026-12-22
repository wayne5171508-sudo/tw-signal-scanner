import os
import subprocess

# 假的 gh:list 回 NEWEST;rerun 記一筆;watch 在第 OK_AT 次重跑後才成功
GH = """#!/bin/bash
case "$2" in
  list) echo "$NEWEST";;
  rerun) echo x >> "$LOG";;
  watch) [ "$(wc -l < "$LOG")" -ge "$OK_AT" ];;
esac
"""


def run(tmp_path, newest="7", ok_at="1"):
    (tmp_path / "gh").write_text(GH)
    (tmp_path / "gh").chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "LOG": str(log), "NEWEST": newest, "OK_AT": ok_at,
           "RUN_ID": "7", "REPO": "o/r", "RETRY_WAIT": "0"}
    r = subprocess.run(["bash", ".github/scripts/retry_pages.sh"], env=env, capture_output=True, text=True)
    return r.returncode, log.read_text().count("x")


def test_retries_until_success_then_stops(tmp_path):
    assert run(tmp_path, ok_at="2") == (0, 2)


def test_gives_up_after_three(tmp_path):
    assert run(tmp_path, ok_at="99") == (1, 3)


def test_newer_deploy_is_not_overwritten(tmp_path):
    assert run(tmp_path, newest="8") == (0, 0)
