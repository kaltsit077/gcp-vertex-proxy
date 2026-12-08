#!/usr/bin/env bash
# 部署后自检：bash smoke-test.sh <BaseURL> <APIKey> [AdminKey]
# 例：bash smoke-test.sh https://vertex-proxy-xxxx-an.a.run.app sk-xxxxxxxx sk-admin-xxxxxxxx
# 第三项（管理页密钥）可省略；给了就多验两项管理页。
[ -z "${__LF_FIXED:-}" ] && [ "$(head -c 512 "$0" | tr -cd '\015' | wc -c | tr -d '[:space:]')" != "0" ] && { sed -i 's/\r$//' "$0" && exec env __LF_FIXED=1 bash "$0" "$@"; }  # 若脚本是 CRLF 检出（Windows 克隆或编辑器），就地转 LF 后重跑一次
set -uo pipefail

URL="${1:-}"; KEY="${2:-}"; ADMIN="${3:-}"
if [[ -z "${URL}" || -z "${KEY}" ]]; then
  echo "用法：bash smoke-test.sh <BaseURL> <APIKey> [AdminKey]" >&2
  exit 2
fi
URL="${URL%/}"
MODEL="${MODEL:-gemini-4-hydrogen}"          # 主测试型号，可 MODEL=gemini-3.8-flash 覆盖
PROBE_MODELS="${PROBE_MODELS:-gemini-4-argon gemini-4-carbon gemini-4-hydrogen gemini-4-neon gemini-3.8-flash}"
PASS=0; FAIL=0; SKIP=0
say() { printf '  %s\n' "$*"; }
good() { printf '  \033[32mok\033[0m  %s\n' "$*"; PASS=$((PASS+1)); }
bad() { printf '  \033[31mxx\033[0m  %s\n' "$*"; FAIL=$((FAIL+1)); }
skip() { printf '  \033[2m--\033[0m  %s\n' "$*"; SKIP=$((SKIP+1)); }
hdr() { printf '\n\033[2m==== %s\033[0m\n' "$*"; }

hdr "1/8 健康检查"
CODE=$(curl -sS --max-time 20 -o /tmp/vp_health.json -w '%{http_code}' "${URL}/healthz" || echo 000)
if [[ "${CODE}" == "200" ]]; then good "GET /healthz -> 200  $(cat /tmp/vp_health.json)"; else bad "GET /healthz -> ${CODE}"; fi

hdr "2/8 鉴权（故意用错 key，期望 401）"
CODE=$(curl -sS --max-time 20 -o /tmp/vp_401.json -w '%{http_code}' \
  -H "Authorization: Bearer wrong-key" -H "Content-Type: application/json" \
  -X POST "${URL}/v1/chat/completions" \
  -d "{\"model\":\"${MODEL}\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}" || echo 000)
if [[ "${CODE}" == "401" ]]; then good "错 key -> 401（鉴权生效）"; else bad "错 key -> ${CODE}，鉴权可能没开"; fi

hdr "3/8 模型列表"
CODE=$(curl -sS --max-time 20 -o /tmp/vp_models.json -w '%{http_code}' \
  -H "Authorization: Bearer ${KEY}" "${URL}/v1/models" || echo 000)
if [[ "${CODE}" == "200" ]]; then
  good "GET /v1/models -> $(python3 -c "import json;d=json.load(open('/tmp/vp_models.json'));print(len(d['data']),'个:',', '.join(x['id'] for x in d['data']))" 2>/dev/null || echo '解析失败')"
else
  bad "GET /v1/models -> ${CODE}"
fi

hdr "4/8 非流式推理（同时看 x-model-used / x-cost-usd 响应头）"
CODE=$(curl -sS --max-time 120 -D /tmp/vp_chat.hdr -o /tmp/vp_chat.json -w '%{http_code}' \
  -H "Authorization: Bearer ${KEY}" -H "Content-Type: application/json" \
  -X POST "${URL}/v1/chat/completions" \
  -d "{\"model\":\"${MODEL}\",\"messages\":[{\"role\":\"user\",\"content\":\"只回复两个字：通了\"}],\"max_tokens\":64}" || echo 000)
if [[ "${CODE}" == "200" ]]; then
  good "POST /v1/chat/completions -> $(python3 -c "
import json;d=json.load(open('/tmp/vp_chat.json'))
print(repr(d['choices'][0]['message']['content'])[:60], 'model=', d.get('model'))" 2>/dev/null || echo '解析失败')"
  USED=$(grep -i '^x-model-used:' /tmp/vp_chat.hdr | tr -d '\r' | cut -d' ' -f2-)
  COST=$(grep -i '^x-cost-usd:' /tmp/vp_chat.hdr | tr -d '\r' | cut -d' ' -f2-)
  if [[ -n "${USED}" ]]; then
    good "x-model-used: ${USED}$( [[ "${USED}" != "${MODEL}" ]] && printf ' （发生了 fallback，不是原型号）' )"
  else
    bad "没有 x-model-used 响应头，客户端无法察觉型号被降级"
  fi
  say "x-cost-usd: ${COST:-（缺失）}；无单价的型号显示 n/a 属正常"
else
  bad "POST -> ${CODE}：$(head -c 400 /tmp/vp_chat.json)"
  say "  404 且提示 model not found      -> 该端点未铺这个型号。4 族只有 global/us/eu，单区（us-central1）没有"
  say "  429 / resource exhausted       -> 共享池当下挤，不是配额用尽；代理已自动轮换 us/eu 并降级型号，仍 429 就是全满"
  say "  402 / budget_exceeded          -> 今日预算用完了，调高 DAILY_BUDGET_USD 或等第二天"
  say "  403 permission                 -> 运行时账号缺 roles/aiplatform.user 或项目未开通 Vertex"
fi

hdr "5/8 流式（应看到递增的 data: 块）"
CODE=$(curl -sS --max-time 120 -D /tmp/vp_stream.hdr -o /tmp/vp_stream.txt -w '%{http_code}' \
  -H "Authorization: Bearer ${KEY}" -H "Content-Type: application/json" \
  -X POST "${URL}/v1/chat/completions" \
  -d "{\"model\":\"${MODEL}\",\"stream\":true,\"messages\":[{\"role\":\"user\",\"content\":\"数到三\"}],\"max_tokens\":64}" || echo 000)
CHUNKS=$(grep -c '"delta"' /tmp/vp_stream.txt 2>/dev/null || echo 0)
if [[ "${CODE}" == "200" && "${CHUNKS}" -gt 0 ]]; then
  good "流式 -> 200，收到 ${CHUNKS} 个 delta 块"
elif [[ "${CODE}" == "200" ]]; then
  bad "流式 -> 200 但没有 delta 块，客户端可能表现为一直转圈"
else
  bad "流式 -> ${CODE}"
fi

hdr "6/8 各型号可用性（逐个打一发，只看 200 与否，不计入失败）"
for m in ${PROBE_MODELS}; do
  C=$(curl -sS --max-time 90 -o /tmp/vp_probe.json -w '%{http_code}' \
    -H "Authorization: Bearer ${KEY}" -H "Content-Type: application/json" \
    -X POST "${URL}/v1/chat/completions" \
    -d "{\"model\":\"${m}\",\"messages\":[{\"role\":\"user\",\"content\":\"回复一个字：好\"}],\"max_tokens\":64,\"temperature\":0.7}" || echo 000)
  case "${C}" in
    200) say "$(printf '\033[32m可用\033[0m')  ${m}" ;;
    402) say "$(printf '\033[33m预算停\033[0m') ${m}  （今日预算已用完，型号没探到）" ;;
    404) say "$(printf '\033[33m不存在\033[0m') ${m}  （该端点没铺这个型号；4 族只在 global/us/eu）" ;;
    429) say "$(printf '\033[33m全满\033[0m') ${m}  （三个端点当下都没容量，重试）" ;;
    403) say "$(printf '\033[33m无权限\033[0m') ${m}  （项目/账号没开通该模型）" ;;
    *)   say "$(printf '\033[33m%s\033[0m' "${C}")  ${m}  $(head -c 200 /tmp/vp_probe.json)" ;;
  esac
done

hdr "7/8 管理页鉴权（无 key 期望 401；未配 ADMIN_KEY 则 503）"
CODE=$(curl -sS --max-time 20 -o /tmp/vp_admin.txt -w '%{http_code}' "${URL}/admin" || echo 000)
case "${CODE}" in
  401) good "GET /admin 无 key -> 401" ;;
  503) skip "GET /admin -> 503（服务端没配 ADMIN_KEY，管理页已关闭）" ;;
  *)   bad "GET /admin 无 key -> ${CODE}，管理页可能没鉴权" ;;
esac

hdr "8/8 管理页数据（需要第三个参数 AdminKey）"
if [[ -z "${ADMIN}" ]]; then
  skip "没传 AdminKey，跳过。要验：bash smoke-test.sh \"${URL}\" \"<APIKey>\" \"<AdminKey>\""
else
  CODE=$(curl -sS --max-time 20 -o /tmp/vp_summary.json -w '%{http_code}' \
    -H "x-api-key: ${ADMIN}" "${URL}/admin/api/summary" || echo 000)
  if [[ "${CODE}" == "200" ]]; then
    good "GET /admin/api/summary -> $(python3 -c "
import json;d=json.load(open('/tmp/vp_summary.json'))
b=d.get('budget',{})
print('今日', d.get('requests'), '条 /', d.get('ok'), '成功 / 花费', d.get('cost_usd'),
      '/ 预算', ('关' if not b.get('enabled') else str(b.get('limit_usd'))))" 2>/dev/null || echo '解析失败')"
    if grep -q 'sk-' /tmp/vp_summary.json; then
      bad "summary 里出现了 sk- 开头的字符串，检查是否泄露 key"
    else
      good "summary 里没有 key 字样"
    fi
  else
    bad "GET /admin/api/summary -> ${CODE}（AdminKey 不对？还是入口 key 被当成了管理 key？）"
  fi
fi

echo
echo "结果：通过 ${PASS} 项，失败 ${FAIL} 项，跳过 ${SKIP} 项"
[[ "${FAIL}" == "0" ]] || exit 1
