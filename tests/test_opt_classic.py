"""經典版網頁(classic.html)的更新機制:用 node 跑網頁裡的 script(假的 DOM 與 fetch),不需要瀏覽器。"""
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = open(os.path.join(ROOT, "classic.html"), encoding="utf-8").read()

STUB = r"""
const assert = require('assert');
class Element {
  constructor(){ this.style = {}; this.dataset = {}; this.writes = 0; this.textContent = ''; this.classList = {toggle(){}}; this._in = ''; }
  get innerHTML(){ return this._in; } set innerHTML(v){ this._in = v; this.writes++; }
  querySelectorAll(){ return []; } querySelector(){ return null; } contains(){ return false; }
  addEventListener(){} getBoundingClientRect(){ return {height: 0, bottom: 0}; }
}
const els = {}, reqs = [], files = {}; let down = false, hidden = false;
const window = {scrollTo(){}, scrollBy(){}};
const document = {body: new Element(), get hidden(){ return hidden; }, addEventListener(){}, querySelectorAll(){ return []; }, getElementById(id){ return els[id] = els[id] || new Element(); }};
const setInterval = () => 0;
const console = {error(){}, log: globalThis.console.log};
const fetch = async (p, o) => {
  reqs.push(p.replace(/^data\/|\.json$/g, '')); assert.strictEqual(o.cache, 'no-cache');
  if(down) throw new Error('offline');
  const f = files[p]; return {ok: !!f, status: f ? 200 : 404, text: async () => f};
};
const quotes = at => JSON.stringify({checked_at: at, data_as_of: at, indices: [], watchlist_quotes: []});
files['data/intraday_latest.json'] = quotes('2026-12-22T10:00:00+08:00');
files['data/intraday_history.json'] = '{"points":[]}';
files['data/stamp.json'] = '{"checked_at":"2026-12-22T10:00:00+08:00"}';
"""

CHECKS = r"""
const taken = () => reqs.splice(0).sort().join();
const meta = () => els.pageMeta.textContent;
(async () => {
  while(LOADING) await new Promise(r => setImmediate(r));
  assert(INTRADAY && !LOAD_ERR.length); taken();

  await checkNew(); assert.strictEqual(taken(), 'stamp');                       // 沒有新的一輪:只看 stamp
  files['data/stamp.json'] = '{"checked_at":"2026-12-22T09:00:00+08:00"}';
  await checkNew(); assert.strictEqual(taken(), 'stamp');                       // stamp 比較舊也不重抓
  files['data/stamp.json'] = '{"checked_at":"2026-12-22T10:02:00+08:00"}';
  files['data/intraday_latest.json'] = quotes('2026-12-22T10:02:00+08:00');
  await checkNew(); assert.strictEqual(taken(), 'health,intraday_history,intraday_latest,market_scan,stamp');
  hidden = true; FULL_AT = 0; await checkNew(); assert.strictEqual(taken(), ''); hidden = false;   // 背景不抓

  document.body.dataset.tab = 'more';
  await loadAll({silent: true, round: true}); assert(!taken().includes('intraday_history'));       // 用不到走勢就不抓

  down = true; await loadAll({silent: true});
  assert(meta().includes('更新失敗') && meta().includes('舊資料') && els.freshBar.innerHTML.includes('更新失敗'));
  assert.strictEqual(INTRADAY.checked_at, '2026-12-22T10:02:00+08:00');         // 舊資料還在
  down = false; TRY_AT = 0; await checkNew(); assert(!meta().includes('失敗'));  // 自動恢復

  const x = parseSafe('{"a":"<img src=x onerror=\'1\'>\\u003cb\\u003e \\"q\\" S&P \\\\","n":-1.5}');
  assert(!/[<>"']/.test(x.a) && x.a.endsWith('S&P \\') && x.n === -1.5);

  const el = new Element(); el.html = 'a'; el.html = 'a'; assert.strictEqual(el.writes, 1);        // 內容一樣不重畫
  el.html = 'b'; assert.strictEqual(el.writes, 2);
  console.log('OK');
})().catch(e => { console.log(e.stack); process.exit(1); });
"""


def test_classic_update_flow(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("沒有安裝 node")
    js = "\n".join(re.findall(r"<script>(.*?)</script>", HTML, re.S))
    f = tmp_path / "classic_test.js"
    f.write_text(STUB + js + CHECKS, encoding="utf-8")
    r = subprocess.run([node, str(f)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "OK" in r.stdout, (r.stdout + r.stderr)[-1500:]


def test_classic_no_uncached_fetch():
    assert "no-store" not in HTML and "?t=" not in HTML
