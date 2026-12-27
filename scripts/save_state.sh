#!/bin/bash
# GitHub の上で動かすとき用。在庫を書きかえる直前に「これから書く」の記録を push する。
# push できなければ失敗で終わり、呼び出した側(--before-write)は在庫を書きかえない。
# こうしておくと、途中で止まったり、最後の保存に失敗したりしても、次の回が二重に数えない。
set -euo pipefail

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add data/state.json
if git diff --cached --quiet; then
  exit 0
fi
git commit -m "在庫の記録を更新(書きかえの前)"
git push
