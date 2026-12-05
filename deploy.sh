#!/usr/bin/env bash
# Vertex AI OpenAI 兼容代理 —— 一键部署到 Cloud Run
# 用法：
#   export PROJECT_ID="你的项目ID"
#   bash deploy.sh
#
# 可覆盖的参数（前面加环境变量即可）：
#   REGION=asia-northeast1    Cloud Run 区域
#   VERTEX_LOCATION=global    Vertex 端点（global / us / eu / us-central1）
#   VERTEX_FALLBACK=us:eu     主端点连续 429 时换着打的备用端点
#   SERVICE=vertex-proxy      服务名
#   SA_NAME=litellm-vertex    运行时服务账号（复用已有的，只有 aiplatform.user）
#   AR_REPO=litellm           镜像仓库（复用已有的）
#   KEY_SECRET=vertex-proxy-key  入口密钥的 Secret 名
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null | tr -d '\r' || true)}"
REGION="${REGION:-asia-northeast1}"
VERTEX_LOCATION="${VERTEX_LOCATION:-global}"
VERTEX_FALLBACK="${VERTEX_FALLBACK:-us:eu}"
SERVICE="${SERVICE:-vertex-proxy}"
SA_NAME="${SA_NAME:-litellm-vertex}"
BUILDER_NAME="${BUILDER_NAME:-litellm-builder}"
AR_REPO="${AR_REPO:-litellm}"
KEY_SECRET="${KEY_SECRET:-vertex-proxy-key}"
# 只影响 /v1/models 那份清单（客户端下拉框）；留空则用 app.py 里的默认清单
MODELS="${MODELS:-}"

if [[ -t 1 ]]; then
  C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_BAD=$'\033[31m'; C_DIM=$'\033[2m'; C_END=$'\033[0m'
else
  C_OK=""; C_WARN=""; C_BAD=""; C_DIM=""; C_END=""
fi
log()  { printf '\n%s==== %s%s\n' "$C_DIM" "$*" "$C_END"; }
ok()   { printf '  %sok%s  %s\n' "$C_OK" "$C_END" "$*"; }
warn() { printf '  %s!!%s  %s\n' "$C_WARN" "$C_END" "$*"; }
die()  { printf '  %sxx%s  %s\n' "$C_BAD" "$C_END" "$*" >&2; exit 1; }

log "0/7 检查环境"
if [[ -z "${PROJECT_ID}" ]]; then
  die "没有项目 ID。请先 export PROJECT_ID=\"你的项目ID\""
fi
if [[ ! "${PROJECT_ID}" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]]; then
  die "项目 ID 不合法：[${PROJECT_ID}]。它形如 my-project-123456，不能含中文或空格"
fi
command -v gcloud >/dev/null 2>&1 || die "找不到 gcloud，请在 Cloud Shell 里执行"
ok "项目 ${PROJECT_ID} / 区域 ${REGION} / Vertex 端点 ${VERTEX_LOCATION}（429 时回退 ${VERTEX_FALLBACK}）"
gcloud config set project "${PROJECT_ID}" --quiet >/dev/null
ok "当前账号 $(gcloud config get-value account 2>/dev/null | tr -d '\r')"

log "1/7 启用必要 API（已启用的会自动跳过，约 1 分钟）"
gcloud services enable \
  aiplatform.googleapis.com \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  --project="${PROJECT_ID}" --quiet
ok "API 就绪"

log "2/7 运行时服务账号（只授 aiplatform.user）"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
if gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  ok "已存在：${SA_EMAIL}"
else
  gcloud iam service-accounts create "${SA_NAME}" \
    --display-name="Vertex proxy runtime" --project="${PROJECT_ID}" --quiet
  for _ in $(seq 1 20); do
    gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1 && break
    sleep 3
  done
  ok "已创建：${SA_EMAIL}"
fi
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/aiplatform.user" --condition=None --quiet >/dev/null
ok "已授予 roles/aiplatform.user（只这一个）"

log "3/7 入口密钥（Secret Manager）"
if gcloud secrets describe "${KEY_SECRET}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  ok "Secret 已存在，沿用现有密钥：${KEY_SECRET}"
else
  NEW_KEY="sk-$(openssl rand -hex 24)"
  printf '%s' "${NEW_KEY}" | gcloud secrets create "${KEY_SECRET}" \
    --data-file=- --replication-policy=automatic --project="${PROJECT_ID}" --quiet
  ok "已生成新密钥并写入 ${KEY_SECRET}"
fi
gcloud secrets add-iam-policy-binding "${KEY_SECRET}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/secretmanager.secretAccessor" --project="${PROJECT_ID}" --quiet >/dev/null
ok "运行时账号可读取该 Secret"

log "4/7 镜像仓库"
if gcloud artifacts repositories describe "${AR_REPO}" \
     --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  ok "已存在：${AR_REPO}"
else
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format=docker --location="${REGION}" \
    --description="vertex-proxy images" --project="${PROJECT_ID}" --quiet
  ok "已创建：${AR_REPO}"
fi

IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/vertex-proxy:latest"

log "5/7 Cloud Build 构建镜像（约 1-3 分钟）"
# 新项目默认的 <项目号>-compute@developer.gserviceaccount.com 多数是 disabled，
# 不指定账号直接 submit 会在上传后失败；这里始终给构建一个专用账号。
BUILDER_EMAIL="${BUILDER_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
BUILDER_RESOURCE="projects/${PROJECT_ID}/serviceAccounts/${BUILDER_EMAIL}"
if gcloud iam service-accounts describe "${BUILDER_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  ok "构建账号已存在：${BUILDER_EMAIL}"
else
  gcloud iam service-accounts create "${BUILDER_NAME}" \
    --display-name="vertex-proxy image builder" --project="${PROJECT_ID}" --quiet
  for _ in $(seq 1 20); do
    gcloud iam service-accounts describe "${BUILDER_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1 && break
    sleep 3
  done
  ok "已创建构建账号：${BUILDER_EMAIL}"
fi
for r in roles/cloudbuild.builds.builder roles/artifactregistry.writer roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${BUILDER_EMAIL}" --role="${r}" \
    --condition=None --quiet >/dev/null
done
gcloud storage buckets add-iam-policy-binding "gs://${PROJECT_ID}_cloudbuild" \
  --member="serviceAccount:${BUILDER_EMAIL}" \
  --role="roles/storage.objectAdmin" --quiet >/dev/null 2>&1 \
  || warn "源暂存桶尚未存在，首次构建时由 Cloud Build 自动创建"
ME="$(gcloud config get-value account 2>/dev/null | tr -d '\r' || true)"
if [[ -n "${ME}" ]]; then
  gcloud iam service-accounts add-iam-policy-binding "${BUILDER_EMAIL}" \
    --member="user:${ME}" --role="roles/iam.serviceAccountUser" \
    --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || warn "actAs 绑定未成功，若构建报 7/permission denied 需要手工补"
fi
sleep 10   # 等 IAM 生效，省掉一次必然的重试
gcloud builds submit --tag "${IMAGE}" --project="${PROJECT_ID}" \
  --service-account="${BUILDER_RESOURCE}" --quiet .
ok "镜像就绪：${IMAGE}"

log "6/7 部署 Cloud Run"
# 环境变量里带逗号时 gcloud 会当成多个键，所以有 MODELS 时换 ^@^ 作分隔符
ENV_VARS="VERTEX_PROJECT=${PROJECT_ID},VERTEX_LOCATION=${VERTEX_LOCATION},VERTEX_FALLBACK=${VERTEX_FALLBACK},PYTHONUNBUFFERED=1"
if [[ -n "${MODELS}" ]]; then
  ENV_VARS="^@^VERTEX_PROJECT=${PROJECT_ID},VERTEX_LOCATION=${VERTEX_LOCATION},VERTEX_FALLBACK=${VERTEX_FALLBACK},MODELS=${MODELS},PYTHONUNBUFFERED=1"
fi
DEPLOY_RC=0
gcloud run deploy "${SERVICE}" \
  --image="${IMAGE}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --service-account="${SA_EMAIL}" \
  --port=8080 \
  --cpu=1 --memory=512Mi \
  --concurrency=80 \
  --min-instances=0 --max-instances=5 \
  --timeout=3600 \
  --cpu-boost \
  --ingress=all \
  --set-env-vars="${ENV_VARS}" \
  --set-secrets="PROXY_API_KEY=${KEY_SECRET}:latest" \
  --allow-unauthenticated \
  --quiet || DEPLOY_RC=$?

if [[ "${DEPLOY_RC}" != "0" ]]; then
  printf '\n  %s!!%s  部署失败，下面是容器最近 40 条日志（真因通常在里面）：\n' "$C_WARN" "$C_END"
  gcloud logging read \
    "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE}\"" \
    --limit=40 --freshness=20m --project="${PROJECT_ID}" \
    --format="value(textPayload)" 2>/dev/null | sed 's/^/  | /' || true
  cat <<'TIP'

  常见真因与对策：
    Missing PROXY_API_KEY / 退出码 2   -> Secret 没挂上，检查 --set-secrets 与 secret 版本
    denied / permission                -> 运行时账号缺 roles/aiplatform.user
    upstream unreachable               -> 容器能起但调不到 Vertex，看 VERTEX_LOCATION
    429 / resource exhausted           -> 共享池挤，代理会自动换 us/eu 端点，仍 429 就是当下全满，重试即可
TIP
  exit 1
fi
ok "部署完成"

log "7/7 访问信息"
URL="$(gcloud run services describe "${SERVICE}" --region="${REGION}" \
        --project="${PROJECT_ID}" --format='value(status.url)' | tr -d '\r')"
KEY="$(gcloud secrets versions access latest --secret="${KEY_SECRET}" \
        --project="${PROJECT_ID}" 2>/dev/null | tr -d '\r')"

printf '\n'
printf '  %sBase URL%s   %s/v1\n' "$C_OK" "$C_END" "$URL"
printf '  %sAPI Key%s    %s\n' "$C_OK" "$C_END" "$KEY"
printf '  %s模型%s       gemini-4-hydrogen / gemini-4-carbon / gemini-4-argon / gemini-4-neon\n' "$C_OK" "$C_END"
printf '               gemini-3.8-flash / gemini-3.5-flash（模型名不校验，其他 ID 也能直填）\n'
printf '\n'
printf '  自检：bash smoke-test.sh "%s" "%s"\n' "$URL" "$KEY"
printf '  换 key：printf %%s "sk-$(openssl rand -hex 24)" | gcloud secrets versions add %s --data-file=-\n' "$KEY_SECRET"
printf '\n'
printf '  %s注意%s：这个地址是公网可达的，安全边界全在这把 key 上。\n' "$C_WARN" "$C_END"
printf '        不要把 key 提交进任何 Git 仓库；泄露后立刻加新 secret 版本并重启服务：\n'
printf '        gcloud run services update %s --region=%s --update-secrets=PROXY_API_KEY=%s:latest\n\n' \
  "$SERVICE" "$REGION" "$KEY_SECRET"
