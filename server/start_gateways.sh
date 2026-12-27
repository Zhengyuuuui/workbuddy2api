#!/usr/bin/env bash
# 一键启动 workbuddy2api 双区网关（CN 8787 + Globe 8788）。
#
# 为什么不用 `pkill -f "server/codebuddy_proxy.py"`：
#   pkill -f 匹配**完整命令行**，而执行这条脚本的 shell 自身命令行里就含有
#   这段字符串 → pkill 会把当前 shell 一起杀掉，命令看起来"没反应"就退出了。
#   这里改为按端口定位 PID（lsof），只杀真正监听 8787/8788 的进程。
#
# 用法：
#   bash server/start_gateways.sh          # 重启两个区
#   bash server/start_gateways.sh --keep   # 只启动缺失的，不重启已运行的
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="$ROOT/.venv/bin/python3"
[ -x "$PY" ] || PY="$(command -v python3)"

KEEP=0
[ "${1:-}" = "--keep" ] && KEEP=1

mkdir -p logs

kill_port() {
  local port="$1" pids
  pids="$(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null || true)"
  [ -z "$pids" ] && return 0
  # 连带结束其子进程（uv/uvicorn 包装）
  for pid in $pids; do
    pkill -P "$pid" 2>/dev/null || true
  done
  for pid in $pids; do
    kill "$pid" 2>/dev/null || true
  done
  sleep 1
  for pid in $pids; do
    kill -9 "$pid" 2>/dev/null || true
  done
}

port_alive() {
  lsof -nP -iTCP:"$1" -sTCP:LISTEN -t >/dev/null 2>&1
}

start_cn() {
  if [ "$KEEP" = "1" ] && port_alive 8787; then
    echo "CN 8787 已在运行，跳过"
    return 0
  fi
  kill_port 8787
  nohup "$PY" server/codebuddy_proxy.py --desensitize \
    > logs/proxy-8787.log 2>&1 < /dev/null &
  echo "CN 8787 启动中 (pid $!)"
}

start_globe() {
  if [ "$KEEP" = "1" ] && port_alive 8788; then
    echo "Globe 8788 已在运行，跳过"
    return 0
  fi
  kill_port 8788
  nohup "$PY" server/codebuddy_proxy.py \
    --port 8788 \
    --endpoint https://www.workbuddy.ai \
    --platform workbuddy-ai \
    --session-file "$HOME/.workbuddy-ai-session.json" \
    --log-file logs/proxy-intl.jsonl \
    --desensitize \
    > logs/proxy-8788.log 2>&1 < /dev/null &
  echo "Globe 8788 启动中 (pid $!)"
}

wait_health() {
  local port="$1" i
  for i in $(seq 1 40); do
    sleep 1
    if curl -fsS -m 3 "http://127.0.0.1:$port/health" >/dev/null 2>&1; then
      echo "  ✅ $port 健康"
      return 0
    fi
  done
  echo "  ❌ $port 未就绪（看 logs/proxy-$port.log）"
  return 1
}

start_cn
start_globe

echo ""
echo "等待服务就绪..."
wait_health 8787
wait_health 8788

echo ""
echo "=== 状态 ==="
for port in 8787 8788; do
  printf "  %s: " "$port"
  curl -fsS -m 5 "http://127.0.0.1:$port/health" 2>/dev/null || echo "无响应"
  echo
done

cat <<'EOF'

控制台:
  CN    http://127.0.0.1:8787/console
  Globe http://127.0.0.1:8788/console

日志:
  tail -f logs/proxy-8787.log
  tail -f logs/proxy-8788.log
EOF
