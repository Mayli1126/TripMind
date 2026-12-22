# TripMind

一个旅行规划工具。你给它一个目的地和几天时间，或者粘一篇别人的攻略，它产出一份能照着走的行程：每天去哪些地方、几点出发、路上花多久、大概花多少钱。做完之后可以用自然语言继续改，改完会给你看差异，确认了才落新版本。

技术上是一句话可以说清的：**流程是确定性的工作流，模型只在两个地方做决策**——把候选地点分配到每一天，以及把你的修改要求翻译成结构化操作。时间轴、路线耗时、预算、校验全部是代码算的，不让模型报数字。

代码开源，欢迎直接跑起来用。测试套件和内部设计文档不随仓库分发，仓库里是运行所需的全部代码与配置模板。

## 你需要准备什么

- Python 3.12、Node.js 18+
- 一个高德地图 Key（Web 服务 + Web 端 JS API 两种，都要）
- 一个 OpenAI 兼容的模型端点（要支持工具调用；带截图导入的话还要一个视觉模型）
- 可选：Docker，用来起 Redis Stack

## 跑起来

后端：

```bash
cd backend
python -m venv venv
venv\Scripts\activate                    # Windows；Linux/macOS 用 source venv/bin/activate
pip install -r requirements.txt
copy .env.example .env                   # 填入 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL_ID / AMAP_API_KEY
python -m app.services.mcp_setup doctor  # 检查地图工具环境
python -m app.services.mcp_setup prepare # 首次准备地图 MCP 工具（离线预热）
python -m app.services.auth_service create-admin --username admin   # 首次运行，密码交互输入
python run.py                            # 默认 http://127.0.0.1:8000
# 等价的直接启动方式（run.py 就是它的薄壳，host/port 读 .env）：
uvicorn app.api.main:app --reload --port 8000
```

前端：

```bash
cd frontend
npm install
npm run dev                              # PowerShell 若禁用 npm.ps1，用 npm.cmd run dev
# 打开 http://localhost:5173
```

后端提供两个探针：`/health` 表示进程活着，`/health/ready` 表示规划依赖（模型、地图工具）就绪。接口文档在 `http://localhost:8000/docs`。

前端和后端要用同一个主机名访问（都 localhost 或都用同一个 IP），并把前端的完整 Origin（含协议和端口）写进后端的 `CORS_ORIGINS`。正式部署建议同域反向代理。

## Docker 方式

三个容器：Redis Stack、后端、Nginx 托管的前端。

```bash
copy .env.docker.example .env.docker     # 密钥与 backend/.env 保持一致
docker compose --env-file .env.docker build
docker compose --env-file .env.docker --profile tools run --rm mcp-prepare
docker compose --env-file .env.docker up -d
docker compose exec -T backend python -m app.services.auth_service create-admin
# 默认只绑 127.0.0.1:8080，对外暴露改 TRIPMIND_BIND_IP
```

容器里默认启用 Redis，所以断点续跑是可用的。数据落在 `app-data` / `redis-data` 卷，`docker compose down` 不会删数据。生产环境建议把 `MCP_PACKAGE_INDEX` 指到国内镜像源，否则容器内拉包可能失败导致 `/health/ready` 返回 503——重跑一次 `mcp-prepare` 就好。

## 怎么用

用管理员账号登录，其他人在登录页注册普通账号，各自的行程、攻略、偏好互不可见。

1. 直接在首页说一句想法，比如"下周去杭州玩三天"，系统会在对话里把日期、预算、偏好补齐，确认后再创建规划任务。
2. 也可以先导入攻略：粘贴正文、给一个公开链接，或者截图。系统提取出地点后逐个到高德核对坐标，核对不上的会明确标成"未确认位置"，不会编一个坐标塞进路线。之后在候选板上勾选必去、想去、可选、不去。
3. 生成过程中如果超出预算，会在同一个对话里问你"要不要降一档住宿重新生成"；想看几个方向再选，就说"比较几个方案"。你回答之后任务从断点继续，已经查过的资料不重跑。
4. 结果页可以看逐日时间轴、地图路线、费用构成；点"行程对话"能就地问答或生成修改草稿。草稿会列出改了哪几天、动了哪些地点，确认后才保存成新版本。
5. 历史版本随时可以回滚。满意的话能导出图片或 PDF，也能分享到广场；分享是实时引用——帖子始终指向你行程的当前版本，改动会同步，删掉行程分享自动失效，预算默认不公开。

## 架构

```
HTTP /api/trip/jobs
  → planning_application_service   准入、配额、服务端记忆
  → job_submission_service         幂等提交（同一份请求重试不会建两个任务）
  → planning_job_service           任务状态机
  → planning_worker                监督线程 + 独立执行进程（崩溃不带走 API 进程）
      → PlanningGraph              四路研究并行 → 骨架分配 → 物化 → 有界修复 → 收尾
      → RevisionGraph              修改要求 → PlanPatch → 代码应用与校验
  → 模型端点 / 高德 MCP / 高德 REST
  → SSE 推给前端 → 用户确认 → trip_store_service 写版本链
```

规划图里景点、天气、酒店、跨城交通四个节点并行跑，各自只写自己的那部分状态；某一路失败只降级那一路的数据，不影响其他路。需要用户决策的地方用 LangGraph 的 interrupt 暂停，状态落进 Redis Checkpointer，回答之后从断点续跑。

技术选型：

| 层 | 用什么 |
|---|---|
| Agent 编排 | LangGraph（并行扇出、reducer、interrupt + checkpointer 恢复） |
| 模型接入 | OpenAI 兼容 SDK，按模块分模型：主规划、攻略提取、修改解析、对话、视觉各自可配 |
| 地图数据 | 高德 MCP 服务（官方 MCP SDK，多会话并发）+ 高德 Web 服务 REST |
| 队列与状态 | Redis Stack：Stream 任务队列、任务状态、配额限流、重试与死信、Checkpointer |
| 持久化 | SQLite 单文件（行程与版本链、攻略来源与事实、会话与记忆、账号） |
| 后端 | Python 3.12 + FastAPI，进度用 SSE 推 |
| 前端 | Vue 3 + TypeScript + Vite + Ant Design Vue + 高德 JS API |

不带 Redis 也能跑：`REDIS_ENABLED=false`（默认值）会退到进程内队列，功能齐全，只是进程重启后任务不恢复，断点续跑需要 Redis。Redis 开启但连不上时会拒绝提交，不会偷偷降级到内存模式。

## 几个设计上的选择

**无攻略也能选点，但提名不等于事实。** 只说一句「去杭州三天」时，模型提名候选地点，每个名字都回高德核对一次：拿到 POI ID 和坐标才进候选池，核对不上的直接丢弃并留痕。推荐理由因此标注为 AI 提名，营业状态与游览价值并未核实。

**模型不碰事实。** 攻略里的地点名进系统后一律回流到高德核对，拿到坐标才算存在；查不到就是查不到。坐标、门票、住宿、交通费用都带来源标记（实时、估算、缓存、生成），估算就写估算。高德的 `biz_ext.cost` 是人均消费，不是门票也不是房价，所以不拿它乘人数当房费。

**改行程不让模型直接改数据。** 自然语言先被翻译成十几种预定义操作，代码在副本上应用并校验：没被点到的日期保持原样，地点的稳定 ID 不变，新增地点必须来自已经核对过的候选。越界（比如换城市、改天数）会退回整份重新生成，并在差异里说清楚。

**全局/破坏性修改必须有用户原话依据。** 修订里的预算、换酒店、整天对调这类操作，必须能在用户本轮要求里找到逐字片段；找不到就保留原计划并提示补充，不猜测、不部分应用。可用 `REVISION_GROUND_DANGEROUS_OPS=false` 关闭该校验。

**上游要限流。** 模型和高德都有配额，所以每次调用过一层按账号的分布式令牌桶（并发数加最小间隔），失败或 429 会触发冷却。道路耗时查询是并发的，但并发不放大对上游的压力——只改并行方式，不减查询次数。

**长任务要能停。** 页面点"取消生成"会终止执行进程树，状态走 cancelling 到 cancelled。已经发给外部服务的请求可能继续产生费用，这点没法保证。

## 想改代码的话

按"我要改什么"找，比按目录翻快。

| 要改的 | 文件 |
|---|---|
| 规划主流程、节点顺序、降级路径 | `backend/app/graphs/planning_graph.py` |
| 骨架提示词、分天分配与校验 | `backend/app/services/planner_arrangement_service.py` |
| 提示词怎么拼（含资料段与"当前指令优先"） | `backend/app/harness/context.py` |
| 候选景点从哪来、怎么核实 | `backend/app/services/tourism_research_service.py` |
| 某个地点算不算景点（类别过滤） | `backend/app/services/poi_type.py` |
| 候选变成行程卡片 | `backend/app/services/day_pipeline_service.py` |
| 名字换成坐标（同名优先，查不到不伪造） | `backend/app/services/place_resolver.py` |
| 修改要求 → Patch → 应用 | `backend/app/graphs/revision_graph.py`、`services/patch_service.py` |
| 时间轴、营业时间、预算汇总 | `backend/app/services/itinerary_schedule_service.py`、`trip_quality_service.py` |
| 道路耗时查询（并发 + 令牌桶） | `backend/app/services/road_route_service.py` |
| 结构化输出与降级 | `backend/app/infrastructure/structured_output.py` |
| 模型调用与用量计量 | `backend/app/infrastructure/llm_client.py` |
| 任务队列、租约、SSE 事件 | `backend/app/services/planning_worker.py`、`planning_job_service.py` |
| 建表与事务 | `backend/app/infrastructure/database.py`、`services/trip_store_service.py` |

改模型相关的东西前记住一件事：这个端点上**省略参数不等于关闭功能**。`enable_thinking` 的默认值是"开"，必须显式下发 `false`，否则你以为关掉了、其实没有。

## 接口

`POST /api/trip/jobs` 创建规划任务，`GET /api/trip/jobs/{id}/events` 订阅进度（SSE），`POST /api/trip/jobs/{id}/resume` 提交确认回答。
`POST /api/trip/revision-jobs` 自然语言改行程。
`POST /api/guide-sources` 导入攻略（正文 / 链接 / 截图 base64），`GET /api/guide-sources/candidates` 取合并后的候选池。
`/api/library/trips...` 行程库：列表、保存、版本、回滚、执行打卡、偏好。
`/api/planner-chat/messages` 需求对话，`/api/library/trips/{id}/assistant/...` 针对已保存行程的问答与修改草稿。
`/api/auth/register|login|logout|me`，`/api/admin/...` 管理员视图。

除登录注册外都要求登录，任务、SSE、断点恢复、行程版本、打卡都会校验记录归属。登录态放在 HttpOnly Cookie 里；HTTP 调试时保持 `AUTH_COOKIE_SECURE=false`，上 HTTPS 改成 `true`。

## 它做不到什么

这些不是"暂未支持"，是当前的边界，用之前值得知道：

- 只规划目的地内部的行程：不收集出发城市，不查跨城车票。旧的跨城路径只为兼容历史数据保留，新流程不走。
- 实时票务、库存、预约政策没有接入。攻略里提到的预约和闭馆信息会带到行程里并标注来源，但没有官方核验，未知一律显示为待核实。
- 小红书、微博这类前端渲染的页面读不了正文（静态抓回来是个空壳）。识别到会提示你改用粘贴正文或截图。
- 道路距离和耗时按高德查询结果算；查询失败、缺坐标或用尽额度时回退到估算并标注。地图上的连线是按坐标顺序示意，不等于导航路线。
- 公共交通票价是参考价，不是报价。车站接驳没有定位时按每人每段 15 元预留，机场接送实际会远高于这个数。
- 单机单进程部署，SQLite 存储。没有多实例、没有密码找回、没有面向匿名的只读分享链接。生产容量和并发没有经过验证，不要按这个代码去估性能。
- 仓库里的代码更新不等于已经部署。目前没有公网实例。

## 许可与致谢

CC BY-NC-SA 4.0。

用到 [LangGraph](https://github.com/langchain-ai/langgraph)、[高德地图开放平台](https://lbs.amap.com/) 与 [amap-mcp-server](https://github.com/sugarforever/amap-mcp-server)、[FastAPI](https://fastapi.tiangolo.com/)、[Vue 3](https://vuejs.org/)、[Ant Design Vue](https://antdv.com/)。
