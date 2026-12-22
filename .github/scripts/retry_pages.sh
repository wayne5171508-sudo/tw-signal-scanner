#!/bin/bash
# 網站發布(GitHub Pages)失敗就重跑,最多 3 次。2026-12-22 13:41 發布逾時,收盤後沒有新 commit,網頁停在舊資料。
# 已經有更新的一次發布時就不重跑,免得舊版蓋掉新版。
# 用法: RUN_ID=失敗的run REPO=owner/repo bash .github/scripts/retry_pages.sh(要 GH_TOKEN,actions: write)
set -u
PAGES=pages-build-deployment
for i in 1 2 3; do
  sleep "${RETRY_WAIT:-30}"
  newest=$(gh run list -R "$REPO" --workflow "$PAGES" --limit 1 --json databaseId --jq '.[0].databaseId')
  if [ -n "$newest" ] && [ "$newest" != "$RUN_ID" ]; then
    echo "已有更新的發布 #${newest},不重跑"
    exit 0
  fi
  echo "第 ${i} 次重跑發布 #${RUN_ID}"
  gh run rerun "$RUN_ID" -R "$REPO" --failed || continue
  sleep "${RETRY_WAIT:-30}"   # 等狀態從 completed 變回執行中,不然 watch 會讀到上一次的結果
  if gh run watch "$RUN_ID" -R "$REPO" --exit-status --interval 15 > /dev/null; then
    echo "發布成功"
    exit 0
  fi
done
echo "重跑 3 次仍失敗"
exit 1
