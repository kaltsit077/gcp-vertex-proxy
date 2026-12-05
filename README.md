# gcp-vertex-proxy

把 Vertex AI 变成任何设备都能用的 OpenAI 兼容接口。手机、平板、另一台电脑都能连，**本机不需要开机**，**全程不产生任何 JSON 私钥文件**。

```
手机 / 任意客户端  --HTTPS Bearer key-->  Cloud Run（本仓库，~130 MB 镜像）
                                              |
                                    运行时服务账号（ADC，metadata server 取短期 token）
                                              |
                                      Vertex AI  OpenAI 兼容端点
```

## 它和 LiteLLM 那套的区别

| | 本仓库 | LiteLLM |
|---|---|---|
| 镜像体积 | ~130 MB（`python:3.12-slim`，零 pip 依赖） | ~2 GB |
| 冷启动 | 1–2 秒 | 十几秒起 |
| 配置 | 3 个环境变量 | `config.yaml` + Secret 挂载 + 四段配置 |
| 代码量 | 一个 300 行的 `app.py`，只用标准库 | 上游项目 |
| 提供的能力 | `chat/completions`（含流式）+ `models` | 虚拟 key、预算、审计、多 provider 路由、fallback |
| 启动失败的面 | 只有「端口有没有在听」 | 入口、venv、依赖、secret 挂载、配置解析都可能断 |

它不做的：虚拟 key、用量统计、多 provider 路由。单人要的就是「一眼能看懂、坏了能立刻定位」，多余能力都是失败面。

## 一键部署

在 Cloud Shell 里：

```bash
git clone https://github.com/kaltsit077/gcp-vertex-proxy.git
cd gcp-vertex-proxy
export PROJECT_ID="你的项目ID"
bash deploy.sh
```

7 步全自动：启用 API → 建/复用运行时服务账号（只授 `roles/aiplatform.user`）→ 建入口密钥 Secret → 建/复用镜像仓库 → Cloud Build 构建（自带构建账号，不碰项目默认禁用账号）→ 部署 Cloud Run → 打印地址与密钥。

结束时屏幕上是这三行，抄到客户端即可：

```
Base URL   https://vertex-proxy-xxxxx-an.a.run.app/v1
API Key    sk-................................
模型       gemini-4-hydrogen / gemini-4-carbon / gemini-4-argon / gemini-4-neon
           gemini-3.8-flash / gemini-3.5-flash
```

再跑一次自检（6 项，含流式与各型号可用性探针）：

```bash
bash smoke-test.sh "https://vertex-proxy-xxxxx-an.a.run.app" "sk-..."
```

## 客户端里填什么

| 字段 | 值 |
|---|---|
| API 地址 / Base URL | `https://vertex-proxy-xxxxx-an.a.run.app/v1`（**必须带 `/v1`**） |
| API Key | `sk-...`，就是部署时打印的那把 |
| 模型 ID | `gemini-4-hydrogen` |

模型名会自动归一：填 `gemini-4-hydrogen`、`google/gemini-4-hydrogen`、`vertex_ai/gemini-4-hydrogen` 都被转成上游要的 `google/gemini-4-hydrogen`。**模型名不校验**——官方目录里有什么就能填什么，代理不拦。

Gemini 4 族现役四个 ID（2026 年 10–11 月 GA）：

| 型号 ID | 定位 |
|---|---|
| `gemini-4-neon` | 高性能编码、多步推理，延迟低，偏 agentic |
| `gemini-4-hydrogen` | 速度与效率优先，日常编码 / 工具调用（原来的 flash 位） |
| `gemini-4-carbon` | 前沿模型，复杂长任务、金融法律安全科学 |
| `gemini-4-argon` | 最强，统一 1M 上下文、最长 1M 解码 |

`gemini-3.8-flash` / `gemini-3.5-flash` 仍在可用期（到 2027 年），`gemini-2.5-*` 已于 2026-10-20 全系弃用，别再填。

两点和旧模型不同，代理已经替你处理了：

- **`temperature` / `top_p` / `top_k` 被移除**。客户端默认会带 `temperature: 1`，代理对 `gemini-4-*` 会先剥掉这三个参数再转发，不用改客户端。
- **思考档位改成 `thinking_level`**（`LOW`/`MEDIUM`/`HIGH`/`XHIGH`，后三个里 XHIGH 只有 neon/hydrogen 支持），旧的 `thinking_budget` 不再生效。

`/v1/models` 返回的是 `MODELS` 环境变量里那份清单（默认上面 6 个），只影响客户端下拉框显示什么，不影响实际可调用范围。要改清单：`MODELS=a,b,c bash deploy.sh`。

## 免私钥到底免在哪

容器里的 `app.py` 每次启动只做一件事：向 `http://metadata.google.internal/.../token` 取 access token，`Metadata-Flavor: Google` 头即可，1 小时过期、提前 2 分钟自动刷新，401 时还会刷新重试一次。

token 由 Cloud Run 的实例身份签发，磁盘上从来没有 `*.json` 凭据文件，也不存在需要轮换的长期密钥。这就是「切断私钥泄露风控」的实质：不是换个地方存 key，是根本不生成 key。

## 计费与赠金

- **Vertex 调用**：按 token 计费，账单挂在 `PROJECT_ID` 上，**GCP 试用赠金（免费试用额度）直接抵扣**，不需要额外开通。
- **Cloud Run**：`--min-instances=0`，没有人调用时实例缩到零，不产生计算费用；每月免费额度足够个人使用。
- **Cloud Build / Artifact Registry**：构建消耗少量构建分钟，镜像存 130 MB，都在免费额度内。
- 想控成本就选 `gemini-4-hydrogen` 或 `gemini-3.5-flash`，别把 `argon` 设成默认。
- **赠金能不能覆盖 4 系列**：代理这层管不着，得看账单。调用几次之后去 Billing → Reports，筛选 Vertex AI、按 SKU 看是被 `Credits` 抵扣还是落成实际扣款；4 族在官方文档里标的是「可短期限购买」，属于新上架 GA 型号，抵扣规则以账单为准。

## 和「免费 Gemini API key」的关系

两条路互不冲突，建议**都配上**，客户端里 Vertex 当主力、AI Studio 直连当兜底：

| | 本代理（Vertex） | Gemini API key（AI Studio） |
|---|---|---|
| 依赖电脑开机 | 否 | 否 |
| 依赖 GCP 项目 | 是（有赠金即可） | 否 |
| 额度 | 项目级配额，比免费层宽 | 免费层量化到「次/天 + 次/分」 |
| 是否需要暴露 key 到手机 | 是（`sk-` 入口密钥） | 是（`AIza...`） |
| 数据是否可能被用于训练 | 否（Vertex 付费服务条款） | 免费层可能被用于改进产品 |

## 排错表

| 现象 | 原因 | 处理 |
|---|---|---|
| 部署报 `container failed to start and listen on the port` | 容器没起来，日志里有真因 | 脚本已经自动打印最近 40 条日志；先看那一段 |
| 日志里 `缺少 PROXY_API_KEY` | Secret 没挂上 | 检查 `--set-secrets=PROXY_API_KEY=<secret>:latest`，以及 secret 是否有新版本 |
| 调用返回 401 | key 不对，或客户端没带 `Authorization: Bearer` | 用 `gcloud secrets versions access latest --secret=vertex-proxy-key` 核对 |
| 调用返回 404 / `model not found` | 该端点没铺这个型号。**Gemini 4 族只有 `global` / `us` / `eu` 三个多区域端点**，单区 `us-central1` 上没有 | 换模型 ID，或 `VERTEX_LOCATION=us bash deploy.sh`（4 族别用单区） |
| 调用返回 429 `RESOURCE_EXHAUSTED` | 随用随付下这是**共享池当下挤**，不是配额用尽（官方 429 文档：Resource exhausted, please try again later） | 代理已内置端点轮换 + 退避，见下节 |
| 调用返回 403 `permission` | 运行时账号缺 `roles/aiplatform.user`，或项目没开通 Vertex | `gcloud projects add-iam-policy-binding ... --role=roles/aiplatform.user` |
| 返回 502 `上游不可达` | 容器到 Vertex 的出网断了 | 本项目内网调用一般不会；若是 `VERTEX_LOCATION` 拼错会直接 404，不是 502 |
| 客户端一直转圈，无输出 | 客户端没开流式，或走的是非流式但被中间层缓冲 | `bash smoke-test.sh` 第 5 项验证服务端流式正常，问题在客户端 |
| 构建报 `PERMISSION_DENIED: iam.serviceAccounts.get` | 用了项目默认 Compute 账号（新项目里默认 disabled） | 本脚本始终传 `--service-account=<完整资源名>`；手敲命令时别漏这个参数 |

## 429 怎么治

`429 RESOURCE_EXHAUSTED` 在随用随付下**不代表配额用完了**。Google 自己的 429 文档把它写成「分配给处理请求的容量被超了」，标准随用随付页更直接：429 不代表固定配额被耗尽，只表示某个共享资源当下竞争激烈。所以同一句请求 10:00:03 失败、10:00:05 就可能成功，跟你的赠金余额没关系。

代理这层做了两件事：

1. **端点轮换**。`ENDPOINTS = global -> us -> eu`，某个端点回 429 立刻换下一个再打；400/404 这类跟端点无关的错误不重试，直接返回。Gemini 4 族只铺在这三个多区域端点，且三者算力池不同步，global 挤的时候 us/eu 经常还有余量。
2. **指数退避**。三个端点全 429 时停 0.6s 再来一轮，共 2 轮（`RETRY_ROUNDS` 可调），带随机抖动避免和别的客户端同拍。

端点主机名不一样，代理已按 `us`/`eu` 自动切到代表端点：

| location | 主机 |
|---|---|
| `global` | `aiplatform.googleapis.com` |
| `us` | `aiplatform.us.rep.googleapis.com` |
| `eu` | `aiplatform.eu.rep.googleapis.com` |
| 单区（`us-central1` 等） | `us-central1-aiplatform.googleapis.com` |

几个已知事实，避免误判：

- 4 族**不支持单区**端点。之前 `404 就换 us-central1` 的建议对 4 族是错的，只对 2.5/3.x 成立。
- 429 不计费，失败请求也基本不产生 token 费用，放心重试。
- 客户端自己再叠一层固定间隔重试会把情况弄更糟（持续重试会一直踩在限流上），交给代理的一次轮换就够。
- 2026 年 11 月中旬起，Gemini 4 族在 global 上的 429 是社区普遍现象，Google 开发者论坛有专门的长帖；这不是你项目的配置问题。

## 换 key / 清理

```bash
# 换一把新 key（旧 key 立即失效，Cloud Run 滚动新版本）
printf '%s' "sk-$(openssl rand -hex 24)" | gcloud secrets versions add vertex-proxy-key --data-file=-
gcloud run services update vertex-proxy --region=asia-northeast1 \
  --update-secrets=PROXY_API_KEY=vertex-proxy-key:latest

# 用完清掉，不再占项目资源
gcloud run services delete vertex-proxy --region=asia-northeast1 --quiet
gcloud secrets delete vertex-proxy-key --quiet
gcloud iam service-accounts delete litellm-vertex@<PROJECT_ID>.iam.gserviceaccount.com --quiet
gcloud iam service-accounts delete litellm-builder@<PROJECT_ID>.iam.gserviceaccount.com --quiet
```

`roles/aiplatform.user` 和镜像仓库如果还被别的服务用着（比如那套 LiteLLM），别急着删。

## 安全边界

- 地址是公网可达的，安全边界全在 `sk-` 那把 key 上：48 位十六进制，`openssl rand -hex 24` 生成，不进 Git。
- 泄露的处置是发新 secret 版本 + `update-secrets`，旧 key 立刻失效。
- 要更严：把 `--allow-unauthenticated` 去掉，改成 `--no-allow-unauthenticated` 后用 `gcloud run services proxy` 或内网负载均衡调用；也可以加 Cloud Armor 限速。
- 本仓库没有任何凭据，`PROJECT_ID` 也不在代码里，全部运行时注入。

## 已验证 / 未验证

**已在本地验证（用桩上游 + 真实 HTTP 往返）**：健康检查、模型列表、错误 key 401、缺 key 拒绝启动、缺项目拒绝启动、模型名前缀归一（三种写法都落到 `google/xxx`）、非流式推理、流式 SSE（3 个 delta 块 + `[DONE]`）、上游不可达时的 502 JSON、404、501、CORS 预检、同一条长连接上 401→200 连续复用、畸形 JSON 400、客户端中途断开不影响后续请求。`deploy.sh` / `smoke-test.sh` 通过 `bash -n`，`app.py` 通过 `py_compile`。

**未验证**：真实 GCP 上的构建与部署（这里没有你的项目凭据），以及 Vertex 在 `global` 端点对你账号的实际模型可用性。这两项以 `deploy.sh` 与 `smoke-test.sh` 在 Cloud Shell 里的输出为准。
