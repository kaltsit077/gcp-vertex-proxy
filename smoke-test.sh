#!/usr/bin/env bash
# 部署后自检：bash smoke-test.sh <BaseURL> <APIKey>
# 例：bash smoke-test.sh https://vertex-proxy-xxxx-an.a.run.app sk-xxxxxxxx
set -uo pipefail

URL="${1:-}"; KEY="${2:-}"
if [[ -z "${URL}" || -z "${KEY}" ]]; then
  echo "用法：bash smoke-test.sh <BaseURL> <APIKey>" >&2
  exit 2
fi
URL="${URL%/}"
MODEL="${MODEL:-gemini-2.5-flash}"
PASS=0; FAIL=0
say() { printf '  %s\n' "$*"; }
good() { printf '  \033[32mok\033[0m  %s\n' "$*"; PASS=$((PASS+1)); }
bad() { printf '  \033[31mxx\033[0m  %s\n' "$*"; FAIL=$((FAIL+1)); }

echo "==== 1/5 健康检查"
CODE=$(curl -sS --max-time 20 -o /tmp/vp_health.json -w '%{http_code}' "${URL}/healthz" || echo 000)
if [[ "${CODE}" == "200" ]]; then good "GET /healthz -> 200  $(cat /tmp/vp_health.json)"; else bad "GET /healthz -> ${CODE}"; fi

echo "==== 2/5 鉴权（故意用错 key，期望 401）"
CODE=$(curl -sS --max-time 20 -o /tmp/vp_401.json -w '%{http_code}' \
  -H "Authorization: Bearer wrong-key" -H "Content-Type: application/json" \
  -X POST "${URL}/v1/chat/completions" \
  -d "{\"model\":\"${MODEL}\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}" || echo 000)
if [[ "${CODE}" == "401" ]]; then good "错 key -> 401（鉴权生效）"; else bad "错 key -> ${CODE}，鉴权可能没开"; fi

echo "==== 3/5 模型列表"
CODE=$(curl -sS --max-time 20 -o /tmp/vp_models.json -w '%{http_code}' \
  -H "Authorization: Bearer ${KEY}" "${URL}/v1/models" || echo 000)
if [[ "${CODE}" == "200" ]]; then
  good "GET /v1/models -> $(python3 -c "import json;d=json.load(open('/tmp/vp_models.json'));print(len(d['data']),'个:',', '.join(x['id'] for x in d['data']))" 2>/dev/null || echo '解析失败')"
else
  bad "GET /v1/models -> ${CODE}"
fi

echo "==== 4/5 非流式推理"
CODE=$(curl -sS --max-time 120 -o /tmp/vp_chat.json -w '%{http_code}' \
  -H "Authorization: Bearer ${KEY}" -H "Content-Type: application/json" \
  -X POST "${URL}/v1/chat/completions" \
  -d "{\"model\":\"${MODEL}\",\"messages\":[{\"role\":\"user\",\"content\":\"只回复两个字：通了\"}],\"max_tokens\":64}" || echo 000)
if [[ "${CODE}" == "200" ]]; then
  good "POST /v1/chat/completions -> $(python3 -c "
import json;d=json.load(open('/tmp/vp_chat.json'))
print(repr(d['choices'][0]['message']['content'])[:60], 'model=', d.get('model'))" 2>/dev/null || echo '解析失败')"
else
  bad "POST -> ${CODE}：$(head -c 400 /tmp/vp_chat.json)"
  say "  404 / 400 且提示 model not found -> 该模型不在当前 Vertex 端点，换 VERTEX_LOCATION=us-central1 重部署"
  say "  403 permission                      -> 运行时账号缺 roles/aiplatform.user 或项目未开通 Vertex"
fi

echo "==== 5/5 流式（应看到递增的 data: 块）"
CODE=$(curl -sS --max-time 120 -o /tmp/vp_stream.txt -w '%{http_code}' \
  -H "Authorization: Bearer ${KEY}" -H "Content-Type: application/json" \
  -X POST "${URL}/v1/chat/completions" \
  -d "{\"model\":\"${MODEL}\",\"stream\":true,\"messages\":[{\"role\":\"user\",\"content\":\"数到三\"}],\"max_tokens\":64}" || echo 000)
CHUNKS=$(grep -c '\"delta\"' /tmp/vp_stream.txt 2>/dev/null || echo 0)
if [[ "${CODE}" == "200" && "${CHUNKS}" -gt 0 ]]; then
  good "流式 -> 200，收到 ${CHUNKS} 个 delta 块"
elif [[ "${CODE}" == "200" ]]; then
  bad "流式 -> 200 但没有 delta 块，客户端可能表现为一直转圈"
else
  bad "流式 -> ${CODE}"
fi

echo
echo "结果：通过 ${PASS} 项，失败 ${FAIL} 项"
[[ "${FAIL}" == "0" ]] || exit 1
