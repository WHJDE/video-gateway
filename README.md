# Video Gateway

[![tests](https://github.com/WHJDE/video-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/WHJDE/video-gateway/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.10%2B-3776ab)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

给视频生成模型套一层**带 API Key、配额、异步任务与 Webhook 的外部接口**：调用方提交 prompt 拿到 `job_id`，网关负责排队、限流、计量、回调，并在后台对接真实的视频模型供应商。

默认使用内置的 Mock Provider——**不花钱、不联网**就能把整条链路跑通；填上供应商的 Key 即可切换为真实生成。

> **English summary**: An API gateway for video-generation models: hashed & revocable API keys, four-dimensional quotas (daily jobs, monthly seconds, concurrency, max duration), `202` async jobs with polling and webhooks, mock + Zhipu providers, built-in console, 13 end-to-end tests.

![Video Gateway 控制台：签发 Key、查看配额用量、沙盒下单](docs/screenshot.png)

## 特性

- **API Key 管理**：签发 / 吊销，Key 只存 SHA-256 哈希，明文只在创建时返回一次
- **四维配额**：每日条数、每月秒数、最大并发、单条时长上限，超额返回 `429` + `Retry-After`
- **失败不计费**：供应商侧失败（submit/poll 异常）不扣条数也不扣秒数
- **异步任务**：`POST /v1/videos` 返回 `202 + job_id`，轮询 `GET /v1/videos/{job_id}` 取结果
- **Webhook 回调**：任务成功后向 `callback_url` POST 结果，回调状态落库可查
- **可插拔 Provider**：`providers.py` 里只需实现 `submit()` / `poll()` 两个方法
- **零构建控制台**：打开 `http://localhost:8000` 即可签发 Key、看用量、下单测试
- **13 个端到端测试**：`pytest` 一条命令跑完，不依赖外网

## 架构

```
  其他 AI / 调用方                你的网关                        视频模型
  ────────────────              ──────────────                ──────────────
  POST /v1/videos   ──Key──▶    ① 鉴权（Key 哈希校验）
                               ② 配额校验（日条数 / 月秒数 / 并发）
                               ③ 写入 job（queued）
                                   │
                                   ▼
                              worker 轮询
                               ④ queued → 调 provider.submit() → 写 provider_job_id
                               ⑤ running → 调 provider.poll()
                                      │ succeeded
                                      ├─▶ 写 video_url / 状态落库
                                      └─▶ POST callback_url（可选）
  GET /v1/videos/{id} ◀──返回──── ⑥ 查 job 状态与成品地址
```

## 快速开始

需要 Python 3.10+。

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

打开 <http://localhost:8000>：

1. 右上角 Admin Token 填默认值 `dev-admin-token`，点保存
2. 「签发 API Key」填个名字，拿到 `vg_...` 开头的 Key
3. 「沙盒下单」把 Key 贴进去，提交一条 prompt，看状态从 `排队中 → 生成中 → 已完成`

## API

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/admin/keys` | `X-Admin-Token` | 签发 Key（返回明文一次） |
| GET | `/admin/keys` | `X-Admin-Token` | Key 列表 |
| POST | `/admin/keys/{id}/revoke` | `X-Admin-Token` | 吊销 Key |
| GET | `/admin/usage` | `X-Admin-Token` | 所有 Key 的用量快照 |
| POST | `/v1/videos` | `Authorization: Bearer vg_...` | 提交生成任务，返回 202 |
| GET | `/v1/videos/{job_id}` | 同上 | 查询任务状态 / 成品地址 |
| GET | `/v1/videos` | 同上 | 最近 50 条任务 |
| GET | `/v1/usage` | 同上 | 当前 Key 的用量与限额 |
| GET | `/healthz` | 无 | 健康检查 |

```bash
# 1. 签发 Key
curl -s -X POST http://localhost:8000/admin/keys \
  -H "X-Admin-Token: dev-admin-token" \
  -H "Content-Type: application/json" \
  -d '{"name":"client-a","daily_limit":20,"monthly_seconds":300,"max_concurrent":2,"max_duration":10}'

# 2. 提交任务
curl -s -X POST http://localhost:8000/v1/videos \
  -H "Authorization: Bearer vg_你的Key" \
  -H "Content-Type: application/json" \
  -d '{"prompt":"江南古镇烟雨，行人撑油纸伞缓缓踱步","duration":10,"resolution":"720p","aspect_ratio":"16:9"}'

# 3. 轮询结果
curl -s http://localhost:8000/v1/videos/job_xxx -H "Authorization: Bearer vg_你的Key"
```

## 配额规则

| 维度 | 判定 | 超额错误码（`429`） |
|---|---|---|
| 单条时长 | `duration > max_duration` | `422 duration_exceeds_limit` |
| 每日条数 | 今日（UTC）未失败任务数 ≥ `daily_limit` | `daily_limit_exceeded` |
| 每月秒数 | 本月未失败任务的秒数之和 + 本条 > `monthly_seconds` | `monthly_seconds_exceeded` |
| 最大并发 | `queued + running` 任务数 ≥ `max_concurrent` | `concurrency_limit_exceeded` |

> 设计取舍：配额在**提交时校验**、按 job 时长**预占**，失败任务从统计中剔除；不设账本表的目的，是让额度规则一眼能看懂，方便按业务再扩展（比如加预扣、退款流水）。

## 配置

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `GATEWAY_DB` | `data/gateway.db` | SQLite 文件路径 |
| `GATEWAY_ADMIN_TOKEN` | `dev-admin-token` | 管理接口令牌，**上线必须改** |
| `GATEWAY_PROVIDER` | `mock` | `mock` 或 `zhipu` |
| `MOCK_DELAY` | `0.6` | Mock 模拟生成耗时（秒） |
| `WORKER_INTERVAL` | `0.1` | worker 轮询间隔（秒） |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Mock 返回链接使用的前缀 |
| `ZHIPU_API_KEY` | 空 | 切 `zhipu` 时必填 |
| `ZHIPU_MODEL` | `cogvideox-flash` | 智谱视频模型名 |

## 接入真实供应商

`app/providers.py` 中的 `ZhipuProvider` 是一个**实验性适配器**（按智谱 BigModel 视频生成接口编写，请求字段请以官方文档核对后再用于生产）：

```bash
export GATEWAY_PROVIDER=zhipu
export ZHIPU_API_KEY=你的Key
uvicorn app.main:app
```

换别家也只需两步：

1. 写一个类，实现 `async submit(job) -> provider_job_id` 和 `async poll(pid) -> (status, video_url, error)`
2. 在 `build_provider()` 里加上分支

> 注意：对外转售视频生成能力前，先确认模型供应商的条款是否允许代理/转售，以及生成内容的安全合规责任归属。

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

覆盖：Key 签发与吊销、鉴权失败、时长/日条数/月秒数/并发四类配额、任务隔离、Webhook 投递、管理接口鉴权。

## 目录结构

```
video-gateway/
├── app/
│   ├── main.py        # FastAPI 路由、鉴权、worker
│   ├── db.py          # SQLite：api_keys / jobs / 配额统计
│   ├── providers.py   # Provider 协议 + MockProvider + ZhipuProvider
│   ├── schemas.py     # 请求模型与校验
│   └── config.py      # 环境变量配置
├── static/index.html  # 控制台（原生 JS）
└── tests/             # 13 个端到端测试
```

## Roadmap

- [ ] 按 Key 的真实扣费流水与月度账单导出
- [ ] Redis 队列 + 多 worker：替换进程内 asyncio 轮询
- [ ] Webhook 失败重试与签名校验
- [ ] Docker Compose 一键部署

## License

MIT
