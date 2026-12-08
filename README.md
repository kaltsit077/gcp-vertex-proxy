# gcp-vertex-proxy

把 Vertex AI 变成任何设备都能用的 OpenAI 兼容接口。手机、平板、另一台电脑都能连，**本机不需要开机**，**全程不产生任何 JSON 私钥文件**。

```
手机 / 任意客户端  --HTTPS Bearer key-->  Cloud Run（本仓库，~130 MB 镜像）
                                              |
                                    运行时服务账号（ADC，metadata server 取短期 token）
                                              |
                                      Vertex AI  OpenAI 兼容端点
```

## 它有什么

| | 本仓库 | LiteLLM |
|---|---|---|
| 镜像体积 | ~130 MB（`python:3.12-slim`，零 pip 依赖） | ~2 GB |
| 冷启动 | 1–2 秒 | 十几秒起 |
| 代码量 | 一个单文件 `app.py`，只用标准库 | 上游项目（20 万行量级） |
| 模型 fallback | 有，链条「只许往便宜走」，启动时校验 | 有 |
| 用量与花费 | 每发请求一条结构化 JSON 日志，含 token 与金额 | 有，DB 落库 |
| 预算限流 | 有，进程内日预算，超限 402 | 有，跨实例 |
| 管理页 | 有，`/admin` 一个 HTML，手机可看 | 有 |
| 多 provider | 有，前缀路由，默认关闭 | 有 |
| 启动失败的面 | 只有「端口有没有在听」 | 入口、venv、依赖、secret 挂载、配置解析都可能断 |

它仍然不做：虚拟 key（多用户分账）、审计、DB 落库、跨实例预算。**单人单项目**是设计目标；要接入三个以上 provider 或多人共享，该换网关，不要两套并存。

## 一键部署

在 Cloud Shell 里：

```bash
git clone https://github.com/kaltsit077/gcp-vertex-proxy.git
cd gcp-vertex-proxy
export PROJECT_ID="你的项目ID"
bash deploy.sh
```

7 步全自动：启用 API → 建/复用运行时服务账号（只授 `roles/aiplatform.user`）→ 建**两把**密钥 Secret（入口 `sk-`、管理 `sk-admin-`）→ 建/复用镜像仓库 → Cloud Build 构建（自带构建账号，不碰项目默认禁用账号）→ 部署 Cloud Run → 打印地址与两把密钥。

脚本在构建前会先跑一遍 `python3 app.py --check`：**fallback 链里若出现「越换越贵」，这里就退出**，不浪费一次构建分钟。

结束时屏幕上是这些，抄到客户端即可：

```
Base URL   https://vertex-proxy-xxxxx-an.a.run.app/v1
API Key    sk-................................
管理页     https://vertex-proxy-xxxxx-an.a.run.app/admin?key=sk-admin-...
模型       gemini-4-hydrogen / gemini-4-carbon / gemini-4-argon / gemini-4-neon
           gemini-3.8-flash / gemini-3.5-flash
```

再跑自检（8 项，含流式、各型号可用性、管理页鉴权）：

```bash
bash smoke-test.sh "https://vertex-proxy-xxxxx-an.a.run.app" "sk-..." "sk-admin-..."
```

## 客户端里填什么

| 字段 | 值 |
|---|---|
| API 地址 / Base URL | `https://vertex-proxy-xxxxx-an.a.run.app/v1`（**必须带 `/v1`**） |
| API Key | `sk-...`，就是部署时打印的那把入口密钥 |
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

两点和旧模型不同，代理已经替你处理：

- **`temperature` / `top_p` / `top_k` 被移除**。客户端默认会带 `temperature: 1`，代理对 `gemini-4-*` 先剥掉这三个参数再转发，不用改客户端。
- **思考档位改成 `thinking_level`**（`LOW`/`MEDIUM`/`HIGH`/`XHIGH`），旧的 `thinking_budget` 不再生效。

`/v1/models` 返回 `MODELS` 环境变量里那份清单（默认 6 个），只影响客户端下拉框显示什么，不影响实际可调用范围。要改：`MODELS=a,b,c bash deploy.sh`。

## 型号 fallback：失败就换便宜的

某个型号在三个端点上都没成功（429 / 5xx / 该型号 404）时，代理按链换下一个型号重发。默认链写死在代码里，**成本只降不升**：

```
gemini-4-argon  -> gemini-4-carbon -> gemini-4-hydrogen -> gemini-3.8-flash
gemini-4-neon   -> gemini-4-hydrogen -> gemini-3.8-flash
gemini-4-carbon -> gemini-4-hydrogen -> gemini-3.8-flash
gemini-4-hydrogen -> gemini-3.8-flash
```

反向（flash → argon）会被**拒绝启动**（退出码 2）：静默升档会直接烧赠金，这条是硬约束，不是配置项。

发生降级时，客户端能看见：

- 响应头 `x-model-used: gemini-4-hydrogen`（真实型号）
- 响应体里的 `model` 字段被改写成实际型号（流式也是逐行改写）
- 日志里一条 `型号 X 在所有端点失败（429），fallback 到 Y`

要改链：

```bash
# 换成 carbon 优先，且不再降级到 flash
FALLBACK_CHAIN="gemini-4-argon=gemini-4-carbon" bash deploy.sh
```

格式 `起点=目标>目标;起点=目标`。链里出现「更贵的型号」或自我回环，`app.py --check` 直接报错。

## 用量与花费

每发请求一条 JSON 日志（stderr，Cloud Logging 直接收），一行一个事件：

```json
{"event":"chat","model_requested":"gemini-4-argon","model_used":"gemini-4-hydrogen",
 "fallback_from":"gemini-4-argon","provider":"vertex","endpoint":"global",
 "status":200,"prompt":1203,"completion":88,"total":1291,
 "latency_ms":2410,"cost_usd":0.0024645,"ts":"2026-12-05T14:20:11+0800"}
```

- `cost_usd` 为 `"n/a"` 表示**这个型号没有配单价**，不是 0 元。内置价（每百万 token，2026-12-05 核对）：

| 型号 | 输入 | 输出 |
|---|---|---|
| `gemini-4-argon` | $4.00 | $20.00 |
| `gemini-4-carbon` | $4.00 | $20.00 |
| `gemini-4-neon` | $3.00 | $15.00 |
| `gemini-4-hydrogen` | $1.50 | $7.50 |
| `gemini-3.8-flash` | $0.75 | $3.75 |
| `gemini-3.5-flash` | — | —（官方价格页已撤下，故意留空，日志记 `n/a`） |

价格会变，改法：

```bash
# 键名就是型号 ID，值是每百万 token 的输入/输出美元价
PRICE_TABLE='{"gemini-4-hydrogen":{"input":0.1,"output":0.4}}' bash deploy.sh
```

- 流式请求会自动加 `stream_options: {"include_usage": true}` 以拿到末尾的 usage 块。上游若不认这个字段（返回 400 且报错里提到 `stream_options`），代理会**同一个型号重发一次、不再带这个字段**，并在进程内记住不再加，之后流式日志的 token 就是 `null`。`STREAM_USAGE=0` 可从一开始就不加。
- 进程内只做当日累计（给管理页用），**不做聚合结论**——Cloud Run 会扩缩，进程内状态必丢。要报表就把日志 sink 到 BigQuery 或对 Logs Explorer 查询。

## 日预算

```bash
DAILY_BUDGET_USD=0.5 bash deploy.sh
```

- 超过上限返回 `402` / `type: budget_exceeded`，**且不向上游发请求**（token 是要花钱的，先拦再发）。
- 与容量型 `429 RESOURCE_EXHAUSTED` 明确区分：那个是可重试的容量抖动，这个是「今天不许再花」。
- 三个必须知道的限制：
  1. **只有配了单价的型号才计入预算**。用了没配价的型号，花费不进预算（启动日志会点名是哪些型号）。
  2. 计数在进程内存里，重启即清；所以开启预算时 `deploy.sh` 自动把 `--max-instances` 压到 1。
  3. 预算在请求前判断、请求后累加，最坏会超出一个请求的花费。
- UTC 零点重置（跟着 Cloud Run 的容器时钟走）。

## 管理页

手机浏览器打开部署时打印的那条 `/admin?key=sk-admin-...` 即可：

- 今日请求数 / 成功失败、今日花费、预算剩余、今日 token
- 按型号的请求量与花费
- 当前 fallback 链、端点顺序、哪些 provider 配了 key
- 最近 200 次请求（内存 `deque`，重启即清）
- 页面每 15 秒自动刷新；key 输过一次后存在 `sessionStorage`，并从地址栏 `history.replaceState` 抹掉

管理密钥 `ADMIN_KEY` 与客户端入口密钥是**两把独立的 Secret**：入口 key 会被填进各种 App 和备份里，不能同时具备管理权限。`/admin` 没有任何写操作，改配置一律走 `gcloud run services update`。没配 `ADMIN_KEY` 时管理页返回 503（关闭状态，不是 401）。

## 多 provider（默认关闭，按需开）

带前缀就路由到别的 provider，不带前缀仍然走 Vertex，行为与本改版之前完全一致：

| 前缀 | 上游 | 需要的环境变量 / Secret |
|---|---|---|
| 无前缀、`google/`、`vertex_ai/` | Vertex AI | 无（走 ADC） |
| `openai/` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `anthropic/` | `https://api.anthropic.com/v1` | `ANTHROPIC_API_KEY` |
| `deepseek/` | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` |

```bash
# 模型填 openai/gpt-4o、deepseek/deepseek-chat 这样
gcloud run services update vertex-proxy --region=asia-northeast1 \
  --update-secrets=OPENAI_API_KEY=openai-key:latest
```

未配 key 时返回 **400 并点名缺哪个变量**（不是 404 让客户端猜）；未知前缀也返回 400 并列出可用前缀。

**这一步会削弱「零私钥」叙事**：非 Vertex 的 key 是长期有效的 API key，会落到 Secret Manager 里。它和「Vertex JSON 私钥泄露触发风控」不是同一类风险，但确实是新增的一处长期密钥。不需要就别开——默认就不开。

## 免私钥到底免在哪

容器里的 `app.py` 每次启动只做一件事：向 `http://metadata.google.internal/.../token` 取 access token，`Metadata-Flavor: Google` 头即可，1 小时过期、提前 2 分钟自动刷新，401 时还会刷新重试一次。

token 由 Cloud Run 的实例身份签发，磁盘上从来没有 `*.json` 凭据文件，也不存在需要轮换的长期密钥。这就是「切断私钥泄露风控」的实质：不是换个地方存 key，是根本不生成 key。

## 计费与赠金

- **Vertex 调用**：按 token 计费，账单挂在 `PROJECT_ID` 上，**GCP 试用赠金直接抵扣**，不需要额外开通。
- **Cloud Run**：`--min-instances=0`，没人调用时缩到零，不产生计算费用。
- **Cloud Build / Artifact Registry**：构建消耗少量构建分钟，镜像存 130 MB，都在免费额度内。
- 想控成本：默认就选 `gemini-4-hydrogen`，别把 `argon` 设成默认；开 `DAILY_BUDGET_USD` 兜底。
- **赠金能不能覆盖 4 系列**：代理这层管不着，得看账单。调用几次后去 Billing → Reports，筛 Vertex AI、按 SKU 看是被 `Credits` 抵扣还是落成实际扣款。

## 和「免费 Gemini API key」的关系

两条路互不冲突，建议都配上，客户端里 Vertex 当主力、AI Studio 直连当兜底：

| | 本代理（Vertex） | Gemini API key（AI Studio） |
|---|---|---|
| 依赖电脑开机 | 否 | 否 |
| 依赖 GCP 项目 | 是（有赠金即可） | 否 |
| 额度 | 项目级配额，比免费层宽 | 免费层量化到「次/天 + 次/分」 |
| 是否需要暴露 key 到手机 | 是（`sk-` 入口密钥） | 是（`AIza...`） |
| 数据是否可能被用于训练 | 否（Vertex 付费服务条款） | 免费层可能被用于改进产品 |

## 429 怎么治

`429 RESOURCE_EXHAUSTED` 在随用随付下**不代表配额用完了**。Google 自己的 429 文档把它写成「分配给处理请求的容量被超了」，标准随用随付页更直接：429 不代表固定配额被耗尽，只表示某个共享资源当下竞争激烈。所以同一句请求 10:00:03 失败、10:00:05 就可能成功，跟赠金余额无关。

代理做三件事，按顺序：

1. **端点轮换**。`ENDPOINTS = global -> us -> eu`，某端点 429 立刻换下一个；400/404 这类跟端点无关的错误不重试。4 族只铺在这三个多区域端点，三者算力池不同步。
2. **指数退避**。三个端点全 429 时停 0.6s 再来一轮，共 2 轮（`RETRY_ROUNDS` 可调），带随机抖动。
3. **型号降级**。整个型号都打不动时，按成本下降链换型号（见上）。

端点主机名不一样，代理按 `us`/`eu` 自动切代表端点：

| location | 主机 |
|---|---|
| `global` | `aiplatform.googleapis.com` |
| `us` | `aiplatform.us.rep.googleapis.com` |
| `eu` | `aiplatform.eu.rep.googleapis.com` |
| 单区（`us-central1` 等） | `us-central1-aiplatform.googleapis.com` |

几个已知事实，避免误判：

- 4 族**不支持单区**端点。`404 就换 us-central1` 只对 2.5/3.x 成立，对 4 族是错的。
- 429 不计费，失败请求也基本不产生 token 费用，放心重试。
- 客户端自己再叠固定间隔重试只会一直踩在限流上；交给代理的轮换就够。
- 2026 年 11 月中旬起，4 族在 global 上的 429 是社区普遍现象，不是你的配置问题。

## 排错表

| 现象 | 原因 | 处理 |
|---|---|---|
| 部署报 `container failed to start and listen on the port` | 容器没起来，日志里有真因 | 脚本自动打印最近 40 条日志，先看那段 |
| 日志 `缺少 PROXY_API_KEY` | Secret 没挂上 | 检查 `--set-secrets=PROXY_API_KEY=<secret>:latest` 与 secret 版本 |
| 部署前 `配置自检未通过` | fallback 链成本上升 / 价格表 JSON 坏了 | 按输出改 `FALLBACK_CHAIN` 或 `PRICE_TABLE` |
| 调用 401 | key 不对，或没带 `Authorization: Bearer` | `gcloud secrets versions access latest --secret=vertex-proxy-key` 核对 |
| 调用 402 `budget_exceeded` | 今日预算用完 | 调高 `DAILY_BUDGET_USD`，或等 UTC 零点 |
| 调用 404 `model not found` | 该端点没铺这个型号；4 族只在 global/us/eu | 换 ID，或 `VERTEX_LOCATION=us bash deploy.sh` |
| 调用 429 `RESOURCE_EXHAUSTED` | 共享池当下挤，非配额用尽 | 代理已轮换端点 + 降级型号；仍 429 就是全满，隔几秒重试 |
| 调用 403 `permission` | 三种：运行时账号缺 `roles/aiplatform.user`、`aiplatform.googleapis.com` 刚 enable 权限还没传播、服务用了被禁用的默认 SA | 管理页「最近请求」状态列下方现在会直接显示上游原话，按原话判：`has not been used in project` = API 未启用/传播中；`Permission ... denied` = 缺 IAM；`gcloud run services describe vertex-proxy --region=asia-northeast1 --format='value(spec.template.spec.serviceAccountName)'` 核对跑的是哪个 SA |
| 返回 502 `上游不可达` | 容器出网断了 | 看日志里的 `上游不可达（loc）` 后面那半句异常 |
| `/admin` 返回 503 | 没配 `ADMIN_KEY` | 建 secret 并 `--update-secrets=ADMIN_KEY=...` |
| `/admin` 返回 401 | 用了入口 key 而不是管理 key | 两把 key 分开的，用 `sk-admin-` 那把 |
| 客户端一直转圈 | 客户端没开流式，或被中间层缓冲 | `smoke-test.sh` 第 5 项验服务端流式 |
| `bash deploy.sh` 第一句就报 `: invalid option nameet: pipefail` | 脚本是 CRLF 检出：bash 读到的最后一行是 `set -o pipefail\r`，`\r` 让终端把报错刷成了这行乱码 | 新版脚本会自动转 LF 后重跑一次；旧版执行 `sed -i 's/\r$//' deploy.sh smoke-test.sh` |
| 构建报 `PERMISSION_DENIED: iam.serviceAccounts.get` | 用了项目默认 Compute 账号（新项目默认 disabled） | 脚本始终传 `--service-account=<完整资源名>` |

## 换 key / 清理

```bash
# 换入口 key（旧 key 立即失效，Cloud Run 滚动新版本）
printf '%s' "sk-$(openssl rand -hex 24)" | gcloud secrets versions add vertex-proxy-key --data-file=-
gcloud run services update vertex-proxy --region=asia-northeast1 \
  --update-secrets=PROXY_API_KEY=vertex-proxy-key:latest

# 换管理 key
printf '%s' "sk-admin-$(openssl rand -hex 24)" | gcloud secrets versions add vertex-proxy-admin-key --data-file=-
gcloud run services update vertex-proxy --region=asia-northeast1 \
  --update-secrets=ADMIN_KEY=vertex-proxy-admin-key:latest

# 用完清掉
gcloud run services delete vertex-proxy --region=asia-northeast1 --quiet
gcloud secrets delete vertex-proxy-key --quiet
gcloud secrets delete vertex-proxy-admin-key --quiet
gcloud iam service-accounts delete litellm-vertex@<PROJECT_ID>.iam.gserviceaccount.com --quiet
gcloud iam service-accounts delete litellm-builder@<PROJECT_ID>.iam.gserviceaccount.com --quiet
```

## 安全边界

- 地址公网可达，安全边界全在入口 `sk-` key 上：48 位十六进制，`openssl rand -hex 24` 生成，不进 Git。
- 管理页是**另一把** key（`ADMIN_KEY`），与入口 key 彻底隔离；HTML 和日志里不出现任何 key，访问日志里的 `?key=` 会被抹成 `?<redacted>`。
- 泄露处置：发新 secret 版本 + `update-secrets`，旧 key 立刻失效。
- 要更严：去掉 `--allow-unauthenticated`，改用 `gcloud run services proxy` 或内网 LB；也可加 Cloud Armor 限速。
- 开了多 provider 就多几把长期 API key 躺在 Secret Manager 里，见上一节的风险说明。
- 本仓库没有任何凭据，`PROJECT_ID` 也不在代码里，全部运行时注入。

## 已验证 / 未验证

**已在本地验证（44 项桩测，`python -m unittest discover -s tests`，不 bind socket）**

- 纯函数：`vertex_host()` 三分支、型号前缀归一（三种写法）、4 族参数剥离、provider 路由与未知前缀 400、fallback 链单调性校验（反向链 / 自环都被拒）、`cost()` 定价（有价返定值、无价返 `None`）、usage 解析。
- 端点轮换：429/429/200 的请求主机序列正好 global→us→eu；首枪 400 只发一次；全 429 两轮共 6 次、退避由桩替代。
- fallback：argon 全 429 → 客户端 200 且 `x-model-used: gemini-4-hydrogen`、响应体 `model` 被改写、日志有 `fallback_from`；404 model not found 同样降级；400 客户端错误不降级、只发一次；整链耗尽返回最后一次失败码。
- 用量：非流式 usage 落日志、`x-cost-usd` 精确到 6 位；无单价型号记 `n/a` 而不是 0；流式末尾 usage 块被采集且型号逐行改写；上游拒 `stream_options` 时同型号重发一次并停用。
- 预算：日预算 0.001 USD 时第二次请求 402 `budget_exceeded` 且 `urlopen` 调用次数不增加；预算关闭时无影响；无单价型号不会被误拦。
- 管理页：无 key 401、header 或 `?key=` 均 200、未配 `ADMIN_KEY` 时 503、HTML 源码里 grep 不到 `sk-`、summary 计数与流量一致。
- 基础表面：`/healthz`、`/v1/models`、错误 key 401 且请求体被 drain（坑 9、10 的回归）、`/v1/embeddings` 501、缺 key 拒绝启动。

**未验证（别当成已知）**

- 真实 GCP 上的 Cloud Build / Cloud Run 部署与首次成功请求：**仍是零次**。`deploy.sh` 只做过 `bash -n`。
- 各型号在 `global`/`us`/`eu` 对用户项目的实际可用性；`smoke-test.sh` 第 6 项会给出 200/404/403/429。
- Vertex OpenAI 兼容端点**是否返回 `usage`**、**是否支持 `stream_options.include_usage`**。代码两条都做了兼容（没有就记 `n/a`/`null`，被拒就自动降级），但真实行为只有打一发才知道。
- `thinking_level` 能否经 OpenAI 兼容端点透传。
- 管理页在真机上（iOS Safari 地址栏、`sessionStorage`）的表现。

## 本地自检

```bash
python app.py --check                      # 只校验配置：链、价格表、预算、必填项
python -m unittest discover -s tests -v    # 44 项桩测
bash -n deploy.sh && bash -n smoke-test.sh
```
