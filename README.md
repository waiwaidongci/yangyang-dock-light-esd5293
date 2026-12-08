# 码头指示灯巡检异常筛选

环埠客运码头标识维护组，负责三个泊位的备用灯箱入库台的纯后端工作流。维修岗在恒定夹具焊接灯箱后做参考与实测两次照度读数。单点判断使同批多个偏差互相遮蔽，固定照度又混入参考源日内波动，工单缺少统计证据。向入库台交接基准归一残差、广义 ESD 顺位及需复校的灯箱条码。

## 目录结构

```text
├── backend/                   构建 FastAPI 服务和后台计算进程
│   ├── migrations/            PostgreSQL 建表脚本，定义用户、数据集、计算任务和审核记录
│   ├── scripts/               装载演示账号和样本数据
│   │   └── seed_demo.py       创建演示用户并导入本项目的样本批次
│   ├── src/                   API 和后台任务共用的 Python 源码
│   │   ├── app.py             FastAPI 应用入口，挂载路由和中间件
│   │   ├── worker.py          后台进程入口，领取并执行队列中的计算任务
│   │   ├── domain/            码头指示灯巡检异常筛选的输入约束、算法和样本生成逻辑
│   │   │   ├── contract.py    定义观测字段、取值范围和计算参数
│   │   │   ├── algorithm.py   实现广义 ESD 异常检测
│   │   │   ├── fixture.py     生成演示用的合成观测数据
│   │   │   └── shiftreview/   班段复核：零点标定、换表变点检测与全批复校分类
│   │   ├── models/            读写 PostgreSQL 中的用户、数据集、任务和审计记录
│   │   ├── routes/            提供登录、数据集导入、任务查询和结果审核接口
│   │   ├── schemas/           校验数据集和计算任务的请求字段
│   │   └── services/          处理数据导入、执行计算，并导出审核通过的结果
│   ├── Dockerfile             构建 API 和后台进程共用的镜像
│   └── requirements.txt       后端 Python 依赖
├── gateway/                   Nginx 入口配置，将 HTTP 请求转发至后端 API
└── docker-compose.yml         配置网关、API、后台进程、PostgreSQL 和 Redis
```

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18289/healthz
curl --fail http://127.0.0.1:18289/api/workflow
```

直接访问 API 使用端口 19289，通过网关使用 18289，PostgreSQL 映射至 17789。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `dock-indicator-optical-B3.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-dock-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/indicator-optical-checks` 定位 `dock-indicator-optical-B3.csv`。自有批次通过 `POST /api/indicator-optical-checks` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 广义 ESD 异常检测 指标 `retained_fit_probability`。门槛为 ≥ 0.01，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18289/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-dock-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 业务发布接口

审批通过后，`GET /api/runs/{id}/release/lamp-recheck-list` 发布码头指示灯巡检异常筛选的交接结果，主字段为 `relative_lux_error_pct`。
参数 `mode=all|routine|review` 用于筛选，`limit` 和 `offset` 用于分页。
按 `review` 返回分组数量和复核数，可把 `group_totals` 中的键传给 `group` 取得组内分页。
响应包含原始观测批次 SHA-256，便于下游追踪。

## 班段复核（换表零点依据与全批复校清单）

末班段换表后后段 16 盏照度整体抬升、其中 6 盏已确认灯体故障。换表时刻未记录时，只按换表前标准灯会让 10 盏正常灯白跑，只按换表后读数又可能漏掉变暗的灯。班段复核在入库流程中为每个班段独立标定仪表零位，换表段同时保留换表前后两套依据，再对全批每盏灯分类。

### 零点依据

- 每个班段用标准灯读数 `(standard_lux, measured_lux)` 做最小二乘标定：`measured = b1 * standard + b0`，`b0` 为零位、`b1` 为增益，并记录读数张数、RMSE、R² 与标准照度范围。
- 每段至少 4 张标准灯读数，且至少 2 个不同标准照度点；少一张整单 `paused`，统计严格按 `segment_code` 隔离，不从别段挪读数。
- 换表段若读数未标注前后，后端先对全局 OLS 残差做 Welch t 变点检测；分界两侧各 ≥4 张才形成 `pre`/`post` 双基准，否则暂停并要求补交带 `phase=pre|post` 的读数。已标注前后时直接分组标定。
- 灯的归一化残差 `relative_error_pct = (calibrated - reference_lux) / reference_lux * 100`，其中 `calibrated = (measured - b0) / b1`。

### 全批复校分类

| 分类 | 判定 | 是否派发复校单 |
|---|---|---|
| `confirmed_fault` | 在 `confirmed_fault_ids` 内的已确认故障灯（本批 6 盏） | 是，强制 |
| `dual_basis_outlier` | 换表前后两套依据残差都超门槛 | 是 |
| `post_change_dimming` | 仅换表后依据超差，捕获换表后变暗的灯 | 是 |
| `pre_change_only` | 仅换表前依据超差、换表后正常，属换表抬升假象（10 盏正常灯免白跑） | 否 |
| `normal` | 可用依据均在门槛内 | 否 |

### 接口与并发规则

1. 分析员 `POST /api/shift-review/orders` 入库，支持 `Idempotency-Key` 重试复用；缺标准灯的班段使整单进入 `paused`，返回 `blockers`。
2. `POST /api/shift-review/orders/{id}/late-readings` 按班段补交读数并重算，每次重算写入 `shift_basis_events` 新版本依据；暂停单不能派发或发布。
3. `POST /api/shift-review/orders/{id}/recheck-orders` 按当前清单派发复校单。`lamp_recheck_orders (shift_order_id, lamp_id)` 唯一约束加 `ON CONFLICT DO NOTHING`，重试不重复派发，返回 `dispatched` 与 `already_existed`。
4. 审核员 `POST /api/shift-review/orders/{id}/release` 冻结当前依据快照（含 SHA-256）。补交与发布并发时由订单行锁串行化：已发布单的补交只追加依据版本，冻结快照不变，原单仍可按当时依据查询；重复发布返回同一份快照，冻结后禁止再派发。
5. `GET /api/shift-review/orders/{id}` 一次返回全批清单、各班段零点依据、版本留痕与复校单。清单在计算时预计算为 JSONB 快照，四个班段并发查询为纯索引读取，实测 600 盏规模下并发响应低于 6 毫秒（目标 ≤3 秒）。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `reference_lux` | 20–1500 |
| `measured_lux` | 1–3000 |

调优字段为 `alpha`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
