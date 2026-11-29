#!/usr/bin/env bash
# 紧凑留存重启自测：
#   1. 跑完整 compact-e2e（QUIC 实传、登记、取回、预算、与普通演练一致性）；
#   2. 重启服务进程（容器/裸跑通用：优先 docker compose，否则本机 uvicorn）；
#   3. 重启后凭演练号取回末段，校验字节与重启前完全一致、记录仍在、正文仍未落盘。
# 用法: scripts/compact-restart-check.sh [base_url]
#   docker compose 部署时，数据卷在容器内，可用以下方式在容器里跑断言：
#     docker compose exec drill bash -lc \
#       'PYTHON=python3 DRILL_DATA_DIR=/app/data scripts/compact-restart-check.sh'
#   （需要先把 scripts/ 放进镜像；默认镜像不含脚本，可挂载进去或在裸跑环境使用）
set -euo pipefail
BASE="${1:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
STATE="$(mktemp -t compact-restart.XXXXXX.json)"
trap 'rm -f "$STATE"' EXIT

# 容器内默认数据目录是 /app/data；裸跑默认 ./data
DATA_DIR="${DRILL_DATA_DIR:-data}"
run_e2e() {
  "$PY" "$HERE/compact-e2e.py" --base "$BASE" --data-dir "$DATA_DIR" "$@"
}
echo "############ 阶段 1：重启前完整自测 ############"
run_e2e --restart-before "$STATE"

echo
echo "############ 阶段 2：重启服务 ############"
if docker compose ps >/dev/null 2>&1; then
  echo "检测到 docker compose，重启 drill 服务……"
  docker compose restart drill
else
  echo "未检测到 docker compose，重启本机 uvicorn 进程……"
  # "[u]vicorn" 括号技巧：模式不会匹配到本脚本/pkill 自身的命令行
  pkill -f "[u]vicorn app.main:app" || true
  for _ in $(seq 1 20); do
    if ! pgrep -f "[u]vicorn app.main:app" >/dev/null 2>&1; then break; fi
    sleep 0.5
  done
  # setsid + 全量重定向：服务进入新会话，脚本退出时不会因子进程而挂住
  ( cd "$HERE/.." && setsid env DRILL_DATA_DIR="$DATA_DIR" "$PY" -m uvicorn app.main:app \
      --host 0.0.0.0 --port 8000 </dev/null >/tmp/drill-uvicorn.log 2>&1 & )
fi
for i in $(seq 1 30); do
  if curl -s -m 2 "$BASE/api/health" >/dev/null 2>&1; then
    echo "服务已恢复（第 ${i} 次探测）"
    break
  fi
  sleep 1
done
curl -s "$BASE/api/health" >/dev/null

echo
echo "############ 阶段 3：重启后取末段校验 ############"
run_e2e --restart-after "$STATE"
echo
echo "紧凑留存重启自测全部通过 ✅"
