#!/usr/bin/env python3
"""
盤中常駐迴圈(intraday.yml 用它取代原本「每輪重開一支 python」的 bash 迴圈)

- 一整天只登入永豐一次:sjquote 的連線一直留著,每輪不用重開程式、重新登入、重新下載合約。
  連線斷了 sjquote 會自己重新登入;登入不了就照舊用鉅亨。
- 每輪對齊 5 分K 收盤:每根收完後 35 秒跑一輪(多空規則馬上用剛收完的那根判斷),兩根中間再補一輪
  (所以是 2、3 分鐘交錯);09:15 前每分鐘一輪(開盤爆量最需要快)。
- 啟動時把 .py 複製到暫存目錄,整趟行程都從那份載入。每輪只快轉 git,以便推送資料;
  盤中新推進 main 的程式要等下一趟 job 才會執行(公開 repo 不能在握著永豐金鑰時跑剛拉下來的程式)。
  sjquote 不重載,保住連線。跑完只提交 data/,衝突時 data 留這一輪,不 reset --hard。
- 每輪另外寫 data/stamp.json(只有更新時間),網頁每 15 秒看一次這個小檔,有新資料才整包重抓。

手動測試:python loop.py --once   (只跑一輪,不 commit)
"""

import hashlib
import importlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
ROOT = os.path.dirname(os.path.abspath(__file__))
START_HM, END_HM = (8, 55), (13, 40)
WAIT_MAX_SEC = 3600        # 離 08:55 超過 1 小時就不等(intraday.yml 接力最早 08:10 叫醒,要等得到)
OFFSET_SEC = 35            # 5 分K 收盤後幾秒跑(intraday.K5_SETTLE_SEC 是 30 秒,要比它晚一點)
FAST_UNTIL = 9 * 60 + 15   # 這個時間(分鐘)之前每分鐘一輪
ROUND_TIMEOUT = 200        # 一輪硬上限(秒),超過就放棄這一輪;平時靠下面的查詢截止,不要拖到這裡
ROUND_BUDGET_SECONDS = 50  # 永豐 1 分K / 逐筆整輪共用的截止(09:15 前每分鐘一輪,超過 60 秒就會吃掉下一輪)
STAMP_FILE = os.path.join("data", "stamp.json")
TOUCH_MEMO = {}            # 觸及回測的結果跨輪沿用(intraday 每輪重載,放在它裡面會消失)
KEEP_MODULES = {"sjquote", "loop", "__main__"}
PIN_DIR = os.path.join(tempfile.gettempdir(), "tw-signal-pinned-src")


class RoundTimeout(BaseException):
    """繼承 BaseException:intraday.py 裡很多「加分功能」用 except Exception 包著,不能讓逾時被它們吞掉。"""


def now():
    return datetime.now(TAIPEI)


def next_slot(t):
    """t 之後的下一個排程時間:每分鐘的第 35 秒,09:15 前每分鐘都跑,之後只在分鐘尾數 0、2、5、7 跑。"""
    c = t.replace(second=OFFSET_SEC, microsecond=0)
    if c <= t:
        c += timedelta(minutes=1)
    while c.hour * 60 + c.minute >= FAST_UNTIL and c.minute % 5 not in (0, 2):
        c += timedelta(minutes=1)
    return c


def git(*args):
    """git 子程序;逾時或執行不了都回傳 1(不能讓網路卡住讓整天的迴圈當掉)。
    hooksPath 指到空目錄,避免 pull 到的 commit 用 hook 在還握著金鑰的行程裡跑程式。"""
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=ROOT, capture_output=True, text=True, timeout=90,
        ).returncode
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"git {args[0]} 失敗: {type(e).__name__}")
        return 1


def git_out(*args):
    try:
        r = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=ROOT, capture_output=True, text=True, timeout=90,
        )
        return r.returncode, r.stdout
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"git {args[0]} 失敗: {type(e).__name__}")
        return 1, ""


def pin_sources():
    """把啟動當下的 .py 複製出來。後面即使快轉到新的 main,這一趟行程仍 import 這份。"""
    os.makedirs(PIN_DIR, exist_ok=True)
    for name in os.listdir(PIN_DIR):
        if name.endswith(".py"):
            os.remove(os.path.join(PIN_DIR, name))
    for name in os.listdir(ROOT):
        if name.endswith(".py"):
            shutil.copy2(os.path.join(ROOT, name), os.path.join(PIN_DIR, name))
    while PIN_DIR in sys.path:
        sys.path.remove(PIN_DIR)
    sys.path.insert(0, PIN_DIR)


def pull():
    """只快轉到 origin/main,好讓下一輪推得上去。不在這裡重新載入程式。"""
    if git("fetch", "origin", "main") != 0:
        print("fetch失敗,沿用目前資料")
        return
    if git("merge", "--ff-only", "origin/main") != 0:
        print("無法快轉(本地還有沒推上去的提交),沿用目前版本")


def _rebase_keep_round():
    """把本地提交接到 origin/main。data/ 衝突留下這一輪,其他檔用遠端。
    接不上就中止 rebase,不 reset --hard,這一輪的 commit 還在。"""
    if git("fetch", "origin", "main") != 0:
        return False
    if git("rebase", "origin/main") == 0:
        return True
    code, names = git_out("diff", "--name-only", "--diff-filter=U")
    if code != 0 or not names.strip():
        git("rebase", "--abort")
        return False
    for name in names.splitlines():
        # rebase 時 --theirs 是正在重放的這一輪,--ours 是 origin/main
        side = "--theirs" if name.startswith("data/") else "--ours"
        if git("checkout", side, "--", name) != 0 or git("add", "--", name) != 0:
            git("rebase", "--abort")
            return False
    env = os.environ.copy()
    env["GIT_EDITOR"] = "true"
    try:
        r = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "rebase", "--continue"],
            cwd=ROOT, capture_output=True, text=True, timeout=90, env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        git("rebase", "--abort")
        return False
    if r.returncode != 0:
        git("rebase", "--abort")
        return False
    return True


def publish():
    """叫網站發布。GITHUB_TOKEN 推的提交不會觸發 on: push,要自己叫;叫不動就等下一輪。"""
    if not os.environ.get("GH_TOKEN"):
        return
    try:
        r = subprocess.run(["gh", "workflow", "run", "pages.yml", "--ref", "main"], cwd=ROOT, capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            print("叫網站發布失敗,下一輪再試")
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"叫網站發布失敗: {type(e).__name__}")


def commit_push(t):
    git("add", "-A", "data/")
    if git("diff", "--quiet", "--cached") == 0:
        return
    if git("commit", "-m", f"盤中報價更新 {t:%Y-%m-%d %H:%M}") != 0:
        print("commit 失敗,這一輪先留在工作區")
        return
    for _ in range(3):
        if git("push") == 0:
            publish()
            return
        if not _rebase_keep_round():
            break
    print("push失敗,這一輪留在本地,下一輪再試")


def fresh_intraday():
    """把盤中模組丟掉重載。只從啟動時複製的目錄載,sjquote 留著以保住永豐連線。"""
    roots = {os.path.abspath(ROOT), os.path.abspath(PIN_DIR)}
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if name not in KEEP_MODULES and f and os.path.dirname(os.path.abspath(f)) in roots:
            del sys.modules[name]
    importlib.invalidate_caches()
    import intraday
    intraday.TOUCH_MEMO = TOUCH_MEMO
    return intraday


def write_stamp():
    """網頁輪詢用的小檔:intraday_latest.json 的更新時間。沒有新資料(休市略過)就不改,不會多出 commit。"""
    try:
        with open(os.path.join("data", "intraday_latest.json"), encoding="utf-8") as f:
            d = json.load(f)
        stamp = {"checked_at": d.get("checked_at"), "data_as_of": d.get("data_as_of")}
        old = None
        if os.path.exists(STAMP_FILE):
            with open(STAMP_FILE, encoding="utf-8") as f:
                old = json.load(f)
        if stamp != old:
            with open(STAMP_FILE, "w", encoding="utf-8") as f:
                json.dump(stamp, f, ensure_ascii=False)
    except (OSError, ValueError) as e:
        print(f"[警告] stamp 寫入失敗: {e}")


def _alarm(signum, frame):
    raise RoundTimeout()


def _term(signum, frame):
    """job 逾時或被取消時送 SIGTERM:轉成正常結束,atexit 才會登出永豐(不會在伺服器留下沒登出的連線)。"""
    print("收到結束訊號,登出後結束")
    sys.exit(0)


def _sha(path):
    try:
        with open(os.path.join(ROOT, path), "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()
    except OSError:
        return None


def run_round():
    t0 = time.time()
    try:
        import sjquote
        sjquote.STATS.update({"rows": 0, "asked": 0, "seconds": 0.0, "kbars": 0})
        sjquote.ROUND_DEADLINE = time.time() + ROUND_BUDGET_SECONDS
    except ImportError:
        sjquote = None
    signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(ROUND_TIMEOUT)
    try:
        fresh_intraday().main()
    except RoundTimeout:
        print(f"這一輪超過 {ROUND_TIMEOUT} 秒,放棄,下一輪再試")
    except Exception:  # noqa: BLE001  任何錯誤都不能讓迴圈停掉
        print("這一輪抓取失敗,下一輪再試:")
        traceback.print_exc(limit=5)
    finally:
        signal.alarm(0)
    write_stamp()
    if sjquote is not None:
        print(f"[永豐] 這一輪 {sjquote.STATS},整輪 {time.time() - t0:.1f} 秒")


def main():
    os.chdir(ROOT)
    pin_sources()
    if ROOT not in sys.path:
        sys.path.append(ROOT)
    signal.signal(signal.SIGTERM, _term)
    sj_sha = _sha("sjquote.py")
    if "--once" in sys.argv:
        run_round()
        return
    t = now()
    start = t.replace(hour=START_HM[0], minute=START_HM[1], second=0, microsecond=0)
    end = t.replace(hour=END_HM[0], minute=END_HM[1], second=0, microsecond=0)
    if t > end:
        print("已過收盤時間,結束")
        return
    if t < start:
        wait = (start - t).total_seconds()
        if wait > WAIT_MAX_SEC:
            print("離開盤太久,結束")
            return
        print(f"還沒到開盤時間,等待 {wait:.0f} 秒")
        time.sleep(wait)
    while True:
        rt = now()
        pull()
        if sj_sha and _sha("sjquote.py") != sj_sha:
            print("[提醒] sjquote.py 有更新,但為了保住永豐連線不重新載入,明天才會生效")
            sj_sha = _sha("sjquote.py")
        run_round()
        commit_push(rt)
        slot = next_slot(now())
        if slot > end:
            break
        time.sleep(max(0.0, (slot - now()).total_seconds()))
    print("收盤,迴圈結束")


if __name__ == "__main__":
    main()
