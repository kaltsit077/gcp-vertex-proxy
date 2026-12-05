# 交接文档：vertex-proxy

> 写给下一位接手这段代码的 AI。读完这份再动手，前面 8 小时的重复试错可以整段跳过。
> 仓库：https://github.com/kaltsit077/gcp-vertex-proxy （public）
> 最后更新：2026-12-05 · 当前提交 `670391a`

---

## 0. 先读这三样

1. 本文档第 4 节「踩坑账本」——里面每一条都是真实报错原文，重来一遍要再花几小时。
2. `app.py`（399 行，纯标准库）。函数索引见 2.2。
3. `README.md`——面向用户的口径，别写出跟它矛盾的结论。

**动手前必须确认的一件事：这套服务至今没有在真实 GCP 上成功部署过一次。** 所有「通过」都是本地语法校验和桩测试（3.4）。第一个里程碑是让它跑起来，不是加功能。

---

## 1. 原始命题

用户的原话（第 1 条消息）：

> Cloud Run 运行在 GCP 内部，可以直接绑定服务账号身份（ADC）来认证 Vertex AI，**全程无需创建或下载任何 JSON 私钥文件**，彻底切断「私钥疑似泄露」的风控触发条件……务必设置高强度的 LITELLM_MASTER_KEY，否则接口地址一旦暴露，任何人都可能盗刷你的 Vertex AI 结算额度……就这一这套模板，架设一套基于 GCP Cloud Run + LiteLLM 的 vertex 调用模式

后续追加的三条约束：

| 编号 | 约束 | 来源 |
|---|---|---|
| C1 | 不依赖电脑开机，手机（Cherry Studio 等）可直接用 | 第 12 条消息 |
| C2 | 费用走 GCP 赠金，不额外掏钱 | 第 12 条消息 |
| C3 | 要用 Gemini 4 系列 | 第 17 条消息 |

**硬约束的优先级**：零私钥 > 手机可用 > 省钱 > 功能丰富。任何方案若为了加功能而需要把 Vertex 的 JSON 私钥落到磁盘或写进客户端，直接否决。

---

## 2. 现状

### 2.1 文件

| 文件 | 行数 | 作用 |
|---|---|---|
| `app.py` | 399 | 全部服务逻辑，零第三方依赖 |
| `Dockerfile` | 11 | `python:3.12-slim` + `CMD ["python", "/app/app.py"]` |
| `deploy.sh` | 202 | 7 步一键部署（API/SA/Secret/AR/构建/部署/输出） |
| `smoke-test.sh` | 86 | 6 项自检，含逐型号可用性探针 |
| `README.md` | 175 | 用户视角文档 |

### 2.2 `app.py` 函数索引

```
38-61   配置常量（环境变量，见 2.3）
71       _fetch_token()          从 metadata server 取 access token
78       access_token(force)     提前 2 分钟刷新；401 时 force=True 重取
91       vertex_host(loc)        global / us / eu / 单区 → 主机名（三条分支，纯函数）
102      upstream_base(loc)      拼 {host}/v1/projects/{p}/locations/{loc}/endpoints/openapi
109      upstream_model(name)    剥前缀后拼 google/<id>，不校验型号
120      sanitize(payload)       对 gemini-4-* 剥掉 temperature/top_p/top_k
138      Handler                 请求处理
  165      _authorized()         Bearer / x-api-key，hmac.compare_digest
  174      _read_json()          读请求体，标记 _body_consumed
  186      _drain_request()      错误提前返回前把体吃掉（见坑 9、10，别删）
  217      do_GET()              /, /healthz, /v1/models, /v1/models/{id}
  241      do_POST()             /v1/chat/completions；/v1/embeddings 返回 501
  253      _chat()               鉴权 → 解析 → 归一型号 → 转发 → 流式/非流式回写
  321      _forward(body)        端点轮换 global→us→eu + 指数退避 + 401 刷新重试
382      main()                  无 PROJECT / 无 PROXY_API_KEY 时拒绝启动（退出码 2）
```

### 2.3 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `PROXY_API_KEY` | 无（必填） | 客户端 Bearer key，由 Secret Manager 挂载 |
| `VERTEX_PROJECT` | 无（必填） | GCP 项目 ID |
| `VERTEX_LOCATION` | `global` | 主端点 |
| `VERTEX_FALLBACK` | `us,eu` | 429 时的备用端点，逗号或冒号分隔 |
| `RETRY_ROUNDS` | `2` | 全部端点轮空后重来几轮 |
| `MODELS` | 6 个型号 | 只影响 `/v1/models` 返回，不影响可调用范围 |
| `VERTEX_BASE` / `ACCESS_TOKEN` | 空 | 仅供本地桩测覆盖上游 |
| `UPSTREAM_TIMEOUT` | `600` | 上游读超时 |

### 2.4 HTTP 表面

```
GET  /healthz                        → {"status":"ok","location":...,"endpoints":[...]}
GET  /v1/models                      → MODELS 清单
GET  /v1/models/{id}                 → 单条
POST /v1/chat/completions            → 主入口（唯一实现了的推理接口）
POST /v1/embeddings                  → 501，未实现
OPTIONS *                            → 204 + CORS
```

### 2.5 已验证 / 未验证

**已验证（可复现）**

- `python -m py_compile app.py`、`bash -n deploy.sh`、`bash -n smoke-test.sh` 全过。
- 前缀归一：`gemini-4-argon` / `google/...` / `vertex_ai/...` → `google/gemini-4-argon`；`gemini-3.8-flash` 保留 `temperature`。
- `vertex_host()`：`global`→`aiplatform.googleapis.com`、`us`/`eu`→`aiplatform.{us|eu}.rep.googleapis.com`、单区→`{region}-aiplatform.googleapis.com`。
- 桩测 `_forward()` 三分支（把 `urlopen` 换成按序列返回状态码的假函数）：
  - 429/429/200 → 成功，且请求 URL 序列正好是 global → us → eu；
  - 首枪 400 → 立即返回，请求次数 1；
  - 全 429 → 两轮共 6 次请求、退避约 0.8s、最终返回 429。

**未验证（红字，别当已知）**

- 真实 Cloud Build 构建 + Cloud Run 部署 + 首次成功请求：**零次**。
- `global` / `us` / `eu` 三个端点对用户项目内各型号的可用性。
- Vertex OpenAI 兼容端点的**响应体是否含 `usage`**、**流式是否支持 `stream_options.include_usage`**。这两条是「用量统计」能否实现的前提，必须先打一发真请求确认。
- `thinking_level` 是否能经 OpenAI 兼容端点透传。

### 2.6 本机环境的两个硬限制

1. **不能 bind socket**：本机跑 `HTTPServer` 会 `PermissionError: [WinError 10013]`。所以别再试「起个本地 HTTP 服务端到端联调」，用 2.5 里的桩测方式（monkeypatch `urllib.request.urlopen`）。
2. **`git push` 恒失败**：`CONNECT tunnel failed, response 502`（本机代理通道坏）。推代码走 GitHub API：建 blob → 建 tree（`base_tree`，脚本给 `mode: 100755`）→ 建 commit → `PATCH git/refs/heads/main`。仓库里有个已被删掉的 `.push.py` 就是干这个的，照抄其结构即可。

---

## 3. 决策记录

| # | 决策 | 理由 | 代价（必须承认） |
|---|---|---|---|
| D1 | 认证走 Cloud Run 运行时 SA 的 ADC，不生成 JSON 私钥 | 这是整个项目的立身之本（C1 之前的原始诉求） | 只能用 Vertex；换 provider 就得另配长期 key |
| D2 | 放弃 LiteLLM，改 300 行纯标准库代理 | 官方镜像在 Cloud Run 上两次入口加载失败（坑 4）；镜像数 GB、内存 2Gi、冷启动十几秒 | **模型 fallback、多 provider、用量统计、预算限流、管理界面全部缺失**——正是当前要补的五项 |
| D3 | 模型名不设白名单，原样透传 `google/<id>` | 4 族 ID 月月在变，白名单会让新模型直接不可用 | 填错型号只有上游 404，不提前拦 |
| D4 | 对 `gemini-4-*` 剥掉 `temperature`/`top_p`/`top_k` | 4 族已移除这三个参数，客户端默认带 `temperature: 1` | 客户端的采样意图被静默丢弃 |
| D5 | 端点轮换 global→us→eu + 指数退避 | 429 是共享池容量不足，不是配额耗尽（坑 16）；三池不同步 | 单请求最坏多花约 1.5s；跨区意味着 ML 处理可能落到 EU/US |
| D6 | 401 只在同一端点内刷新 token 重试一次 | 避免一次抖动放大成六次请求 | — |
| D7 | 鉴权与转发分成两个 Secret（`vertex-proxy-key` 与旧 `litellm-master-key`） | 旧 key 已出现在对话里，必须隔离 | 两把 key 两处维护 |
| D8 | 复用已有的 SA / 构建账号 / AR 仓库 / 区域 | 少建资源、少配 IAM，也少一处权限出错 | 命名带 `litellm` 前缀，读起来别扭 |

---

## 4. 踩坑账本

按时间顺序。**报错原文保留，便于搜索。**

| # | 报错原文（关键片段） | 根因 | 修法 |
|---|---|---|---|
| 1 | `Provided service account (...-compute@developer.gserviceaccount.com) is disabled` | 新项目默认 Compute SA 被禁用 | 自建构建账号，或走 docker 直推 |
| 2 | `Failed to parse resource name litellm-builder@...` | `gcloud builds submit --service-account` 要**完整资源名** | 传 `projects/<p>/serviceAccounts/<email>`；`gcloud run deploy --service-account` 则吃裸邮箱 |
| 3 | `dial tcp 142.251.x.x:443: connect: connection refused`（AR push） | Cloud Shell 到 `asia-northeast1-docker.pkg.dev` 的出网被拒 | 脚本改为 docker 失败自动回退 Cloud Build（`BUILD_MODE=auto`） |
| 4 | `failed to load /app/docker-entrypoint.sh: no such file or directory`；换 ENTRYPOINT 后变成 `failed to load /app/.venv/bin/python` | 文件**确实存在**（层 17、0755、LF），失败发生在「运行时把脚本作为入口加载」这一步；两类原因报错文本相同，极易误判成文件缺失 | 放弃官方镜像；自建 `python:3.12-slim` + `CMD python /app/app.py` |
| 5 | `container failed to start and listen on PORT=4000` | 容器没起来，真因在日志里 | `deploy.sh` 部署失败时自动 `gcloud logging read` 拉 40 条 |
| 6 | `iam.serviceAccounts.get denied` | 部署时没传 `--service-account` | 脚本始终传完整资源名 |
| 7 | 本机 `git push` → `CONNECT tunnel failed, response 502` | 本机代理通道坏，与 GitHub 无关 | Git Data API 直推（见 2.6） |
| 8 | magpie 调用 502，一度误判为用户网络 | 实为本机执行环境 `sandbox-cli.exe` 的 11809 代理 | 去代理环境变量重测，请求真到达 Google |
| 9 | 长连接下第二个请求报 `Bad request syntax` | 401 提前返回时没消费请求体，残留字节被当请求行解析 | `_drain_request()`；`_body_consumed` 标记防重复读 |
| 10 | 畸形 JSON 请求挂死到超时 | drain 与 `_read_json` 重复读体 | 同上，`_body_consumed` 前置判断 |
| 11 | 模型 404 `model not found` | `gemini-2.5-*` 全系已于 **2026-10-20 弃用** | 默认清单换 4 族 + 3.8/3.5 Flash |
| 12 | 填 `gemini-4-pro` 无响应 | 官方**没有**这个 ID；4 族现役是 `neon`/`hydrogen`/`carbon`/`argon` | 用真 ID |
| 13 | 4 族请求带 `temperature` 被拒 | 4 族移除了 `temperature`/`top_p`/`top_k`（思考档位改为 `thinking_level`） | `sanitize()` 针对 `gemini-4-*` 剥离 |
| 14 | 4 族在 `us-central1` 404 | **4 族只铺在 `global` / `us` / `eu` 三个多区域端点**，单区没有；此前「404 就换 us-central1」的建议只对 2.5/3.x 成立 | 端点集合限定 global/us/eu |
| 15 | 填 `us` 得到不存在的主机 | 多区域端点是 `aiplatform.us.rep.googleapis.com`，不是 `us-aiplatform.googleapis.com` | `vertex_host()` 三条分支 |
| 16 | `429 RESOURCE_EXHAUSTED`（Argon） | 随用随付下是**共享池当下没容量**，不是配额用尽（官方原文 `Resource exhausted, please try again later`）；2026-11 中旬起 4 族在 global 的普遍现象 | 端点轮换 + 退避；429 不计费，重试不烧钱 |

补充事实（来自官方文档与第三方汇总，写代码时不要再推一遍）：

- Gemini API 免费层是 **1,500 次/天 / 15 次/分**（不是 250）。
- `global` 端点比单区端点**便宜约 10%**（Gemini 3 及以后）。
- Argon 价格：2026-12-01 起 **输入 $4 / 输出 $20 每百万 token**（导入价 $2/$10 已于 11-30 到期）。
- 3.8 Flash：**$0.75 / $3.75**（至 2026-12-31，2027-01-01 起 $1.50 / $7.50）。
- 4 族的思考 token **计入输出计费**。

---

## 5. 要补的五项能力

用户明确要保留 LiteLLM 的那五项能力，等于把 D2 的代价补回来。下面每项都写了「现状缺口 / 方案 / 数据 / 验收 / 风险」——按此实现，不要另起炉灶。

### F1 模型 fallback（优先级最高，改动最小）

- **现状缺口**：`_forward()` 只换端点不换模型；`payload["model"]` 在进入 `_forward` 前已固定。
- **需求**：请求在某型号上彻底失败（所有端点 429 / 5xx / 该型号 404）时，按链换下一个型号重发。
- **设计**：默认链写在代码里，成本**只降不升**：
  ```
  gemini-4-argon → gemini-4-carbon → gemini-4-hydrogen → gemini-3.8-flash
  gemini-4-neon  → gemini-4-hydrogen → gemini-3.8-flash
  ```
  反向（flash → argon）必须禁止：静默升档会直接烧赠金。实现位置在 `_chat()` 里包一层循环，`_forward()` 保持只负责「同一型号换端点」。
- **必须暴露**：响应头 `x-model-used`，并把响应体里的 `model` 字段改写为实际所用型号。否则客户端以为还是 argon，答案质量变化无从察觉。
- **验收**：桩上游对 argon 恒 429、对 hydrogen 返回 200 → 客户端拿到 200、`x-model-used: gemini-4-hydrogen`、日志有一条 fallback 记录；反向链配置被代码拒绝（启动时校验并退出码 2）。
- **风险**：静默降级；需要缓存/重放的客户端可能把两个型号的输出混在一起，所以 header 是硬要求。

### F2 多 provider 聚合（最后做）

- **现状缺口**：`upstream_model()` 无条件拼 `google/`；`upstream_base()` 只认 Vertex。
- **需求**：同一入口调 OpenAI / Anthropic / DeepSeek 等。
- **设计**：显式前缀路由表，默认只有 Vertex：
  ```
  google/*  或裸名        → Vertex（保持现状，零改动路径）
  openai/*               → https://api.openai.com/v1，key 从 Secret 挂 env
  anthropic/*            → https://api.anthropic.com/v1
  deepseek/*             → https://api.deepseek.com/v1
  ```
  未知前缀 → 400 并说明可用前缀（不要 404 让客户端猜）。
- **风险与前置决策**：这会把**长期 API key** 引入到原本「零私钥」的系统里。非 Vertex 的 key 与「Vertex JSON 私钥泄露被风控」不是同一类风险，但必须让用户明确接受，并写进 README 的安全边界一节。
- **验收**：三个 provider 各一发 200；`openai/xxx` 在未配 key 时返回 400 并指明缺哪个 secret。

### F3 用量与花费统计

- **现状缺口**：完全无采集。`_chat()` 把响应体原样透传，流式逐块转发，从不解析。
- **先验证再写代码**（这条最容易踩空）：
  1. 非流式响应里有没有 `usage: {prompt_tokens, completion_tokens, total_tokens}`；
  2. 流式请求加 `stream_options: {"include_usage": true}` 后，末尾是否多一个 usage 块。
  若两条都不成立，只能改走原生 `generateContent`（`usage_metadata`）或估 token——后者不可靠，不要做。
- **设计**：一发成功请求 → 一条固定 schema 的结构化 JSON 日志：
  ```
  {ts, model_requested, model_used, prompt, completion, total,
   endpoint, latency_ms, status, fallback_from}
  ```
  汇总查询交给 Cloud Logging / Logs Explorer，或 sink 到 BigQuery。不要在服务进程里做聚合——Cloud Run 会扩缩，进程内状态必丢。
- **价格表**：显式配置（env 或 Secret JSON），**不要硬编码猜测**。已知值见第 4 节末尾四条；其余型号查官方价格页后填入，填之前金额显示 `n/a` 而不是 0。
- **金额计算写成纯函数**：`cost(usage, price_table) -> float`，配单测（给定量与价，返回定值）。
- **验收**：一次真请求后日志里出现含 usage 的记录；`cost()` 单测通过；对缺失价格的型号返回 `n/a` 且日志标注。

### F4 预算限流

- **现状缺口**：无状态；Cloud Run 默认多实例。
- **方案对比**：

  | 方案 | 实现 | 优点 | 缺点 |
  |---|---|---|---|
  | A Firestore 原子自增 | REST + 现成 SA token，`budget/{yyyymmdd}` 文档 `spent_usd` | 多实例安全、跨重启保留 | 新增 API 与 `roles/datastore.user`；需确认 metadata token 的 scope 涵盖 `datastore` |
  | B `--max-instances=1` + 内存计数 | 一个 dict | 零依赖、十分钟能写完 | 冷启动/重启即丢；牺牲并发 |
  | C 日志告警 | Logging 告警策略 | 不占资源 | 只能事后知道，拦不住 |

- **推荐**：单人场景先上 B（够用、可立刻验证），同时把 `spent_usd` 写进 F3 的日志，日后迁 A 时历史数据已在日志里。
- **区分两种 429**：容量不足是 `RESOURCE_EXHAUSTED`（retryable），预算超限必须用 `402 payment_required` 或 `429` + `type: budget_exceeded`，且**不向上游发请求**（省掉无谓 token）。
- **验收**：日预算设 $0.01 → 第二次请求返回 `budget_exceeded`，上游请求次数不增加（桩测断言 `urlopen` 未被调用）。

### F5 Web 管理界面

- **需求**：手机浏览器打开就能看今日用量/花费、型号可用性、最近 N 次请求、当前 fallback 链。
- **设计**：`GET /admin` 直接返回内联 HTML 字符串（无构建步骤、无 CDN、单文件、`<meta name="viewport">` 适配手机）；数据走 `GET /admin/api/summary` 与 `/admin/api/recent`。
- **鉴权必须独立**：单独的 `ADMIN_KEY`（另一个 Secret）。客户端 key 会被填进各种 App 和备份里，不能同时具备管理权限。
- **最近请求**：内存 `deque(maxlen=200)`，重启即清；要持久就落 Firestore，与 F4 共用连接。
- **安全**：HTML 里绝不出现任何 key；`/admin` 无 key 返回 401；不要给 `/admin` 开写操作（改配置一律走 `gcloud run services update`）。
- **验收**：无 key → 401；正确 key → 200 且能看到当天条数；页面源码里 grep 不到 `sk-`。

---

## 6. 路线选择（必须先定，再动手）

| | A 继续自写（推荐） | B 改回 LiteLLM（自建镜像，不用官方镜像） |
|---|---|---|
| 五项能力 | 逐条实现，约 400–600 行 | 开箱即用（fallback/router/budget/UI 全有） |
| 镜像 | 130 MB | 700 MB–1.2 GB |
| 内存 | 512 Mi 够 | 至少 1 Gi，实测常需 2 Gi |
| 冷启动 | 1–2 秒 | 5–15 秒（**手机第一次请求会明显卡**） |
| 4 族兼容 | 已处理（参数剥离、端点轮换） | 未知，可能需要写 custom callback；这是最大风险 |
| 可控性 | 每行都能读 | 出问题要读别人的 20 万行 |
| 适合场景 | 单人 + 单 provider + 手机 | 多 provider、多用户、要现成报表 |

**建议走 A。** 理由：这套系统的两个真实痛点是「手机上冷启动」和「4 族兼容」，B 在这两点上都更差；而 B 的价值（fallback / budget / UI）在单人单 provider 场景下的实现量都不到 150 行。等真要接 3 个以上 provider，再整体换成 LiteLLM 或 New-API 一类网关，**不要两套并存**。

如果用户坚持要 B，先把坑 4 解决掉再谈：自建镜像 + `pip install litellm[proxy]` + `ENTRYPOINT ["python","-m","litellm.proxy.proxy_cli"]`，并在 Cloud Shell 里先验一次容器能否在 8080 起监听。

---

## 7. 实施顺序

| 里程碑 | 内容 | 完成判据 |
|---|---|---|
| M0 | 让现有代码在真 GCP 上跑起来 | `bash deploy.sh` 成功；`smoke-test.sh` 前 5 项全过；手机客户端发一条消息拿到回复 |
| M1 | 型号可用性摸底 | `smoke-test.sh` 第 6 项对每个型号给出 200/404/403/429；把结果写进 README |
| M2 | F1 模型 fallback | 桩测：argon 恒 429 → 客户端 200 且 `x-model-used: hydrogen`；真机验证一次 |
| M3 | F3 usage 采集 | 先验两条前提（见 F3），再上日志 schema + `cost()` 单测 |
| M4 | F4 预算限流 | 日预算设 $0.01，第二次请求被拦且上游零请求 |
| M5 | F5 管理页 | 手机上打开 `/admin` 能看到当天条数与金额 |
| M6 | F2 多 provider | 三个 provider 各 200；未配 key 时 400 指明缺哪个 secret |

M0 之前不要动任何代码。没有一次成功的真机部署，后面所有功能都建在假设上。

---

## 8. 需要用户提供 / 决策的事项

下一位 AI 在动手前把这五项问清楚（这些是 agent 无法自取的）：

1. `PROJECT_ID` 与是否已在 Cloud Shell 完成过一次成功部署。
2. 是否接受在 Secret Manager 存放**非 Vertex 的长期 API key**（F2 的前提，会削弱「零私钥」叙事）。
3. 日/月预算上限的具体金额（F4 的参数）。
4. 管理页是否单独一把 `ADMIN_KEY`（建议是）。
5. 是否允许为 F4 启用 Firestore（会新增 API 与 SA 角色 `roles/datastore.user`）。

---

## 9. 禁忌清单

- 不要生成、下载、写入任何 Vertex JSON 私钥。Vertex 一律走 metadata server 的 ADC。
- 不要删 `_drain_request()` 与 `_body_consumed`（坑 9、10 会立刻回来）。
- 不要把 `temperature` / `top_p` / `top_k` 传给 `gemini-4-*`。
- 不要用单区端点（`us-central1`）跑 4 族。
- 不要让 fallback 链成本上升（flash → argon 必须被代码拒绝）。
- 不要在 `/admin` 的 HTML 或日志里写 key。
- 不要把「本地桩测通过」当成「线上可用」上报。
- 本机改完代码用 Git Data API 推，不要反复试 `git push`（注定 502）。

---

## 10. 一句话交接

一个 399 行的纯标准库代理，解决了「手机可用 + 零私钥 + 赠金 + 4 族」四件事里的前三件半；**它从未真正部署成功过**，而用户现在要的五个能力正是当初放弃 LiteLLM 时丢掉的那五个。先把 M0 跑通，再按 F1→F3→F4→F5→F2 的顺序补，别推翻重来。
