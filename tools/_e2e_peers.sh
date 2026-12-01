#!/usr/bin/env bash
# 手动端到端：连接可见性 + 踢单路（辅助脚本，正式判据见 tools/_t_peers_exec.py）
#
# 前置：另开一个终端起 agent
#   .venv\Scripts\python.exe -m agent.agent --port 27699 --allow-exec --no-discovery
# 用法：
#   bash tools/_e2e_peers.sh [port]
#
# 判据（全部可观测，不是"没报错就算过"）：
#   1. 起两路流 -> /peers 报 n=2 且一路 control 一路 view
#   2. 踢掉 view 那一路 -> /peers 立刻只剩 control 那一路
#   3. 被踢的 curl **提前退出**（T1 ~4s），没被踢的跑满 20s（T2 ~20s）
#      —— 这条最关键：踢错人/把所有连接一起掐断都会在这里露馅
set -u
export NO_PROXY='*' no_proxy='*'
PORT="${1:-27699}"
BASE="http://127.0.0.1:${PORT}"
PY="C:/Users/Administrator/WorkBuddy/CameraWall/.venv/Scripts/python.exe"

curl -s --noproxy '*' --max-time 20 "${BASE}/stream?fps=8&scale=0.5" -o /tmp/cw_s1.bin & P1=$!
curl -s --noproxy '*' --max-time 20 "${BASE}/stream?fps=60"          -o /tmp/cw_s2.bin & P2=$!
sleep 3

echo "=== before kick ==="
curl -s --noproxy '*' "${BASE}/peers"
echo

VID=$("${PY}" -c "
import json,urllib.request
o=urllib.request.build_opener(urllib.request.ProxyHandler({}))
d=json.load(o.open('${BASE}/peers'))
print([p['id'] for p in d['peers'] if p['kind']=='view'][0])")
echo "kick id=${VID}"
curl -s --noproxy '*' -X POST "${BASE}/peers" \
     -H 'Content-Type: application/json' -d "{\"op\":\"kick\",\"id\":${VID}}"
echo

sleep 1
echo "=== after kick ==="
curl -s --noproxy '*' "${BASE}/peers"
echo

SECONDS=0
wait "${P1}"; E1=$?; T1=${SECONDS}
wait "${P2}"; E2=$?; T2=${SECONDS}
echo "kicked   curl: exit=${E1} after ${T1}s   (expect: 提前退出, T1 << 20)"
echo "survived curl: exit=${E2} after ${T2}s   (expect: 跑满, T2 ~= 20)"

echo "=== audit tail ==="
"${PY}" -c "
import sys; sys.path.insert(0,'C:/Users/Administrator/WorkBuddy/CameraWall')
import agent.agent as A
for ln in A.audit_tail(6):
    print(ln.rstrip())"
