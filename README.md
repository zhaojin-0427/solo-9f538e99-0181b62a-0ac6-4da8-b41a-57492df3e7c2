# 社区电台周播节目单服务（FastAPI + SQLite）

管理社区电台栏目周播节目单的 HTTP 服务。栏目保存 **IANA 时区、首周周一、播出周数**；
每期按周次（1 起）编号，常规时段保存为**当地星期 + 时分**，并显式处理夏令时：

- 春令时跳变中**不存在的当地时刻 → 该期停播**（`skipped`）；
- 秋令时回拨中**重复的当地时刻 → 取较早一刻**（`fold=0`）；
- 编辑可从指定周起修改常规时段；也可按期号把单期改到指定 **UTC 时刻**或停播，
  **单期安排优先，期号不变**；
- 同一 UTC 时刻撞期时**整笔事务退回，旧表照用**；
- 按 UTC 半开区间 `[start, end)` 查询实际播出时刻，走索引，**不从首周逐周展开**；
- **每次启动按当前 IANA 时区数据校核全台**：重新解析所有栏目的常规时段，整表替换；
  期号、单期改定的 UTC 时刻、停播安排保持原样；撞期或时区数据不可用时旧表继续可查，
  `/health` 报出栏目/期号/时刻并暂停排期写入。

## 目录结构

```
radio/
  scheduling.py   # 纯逻辑：周次日期、DST gap/fold 解析、时区数据源、单期落位
  db.py           # SQLite schema、WAL、事务内物化重建、全台校核与状态
  schemas.py      # Pydantic 请求/响应模型
  seed.py         # /docs 演示数据（含美/欧 2026 两次 DST 切换）
  main.py         # FastAPI 路由、启动校核、写入门禁
tests/            # pytest + TestClient，24 个用例
Dockerfile, docker-compose.yml
```

## 数据模型与关键设计

| 表 | 作用 |
| --- | --- |
| `shows` | 栏目：名称、IANA 时区、首周周一（任意日期自动归一到当周周一）、周数 |
| `slot_rules` | 常规时段规则，`valid_from_week` 起生效；同栏目可多条，按周次取最新一条 |
| `episode_overrides` | 单期安排：`reschedule`（固定 UTC 时刻）/ `cancel`（停播）/ `clear`（清除） |
| `episodes` | **物化表**：每次编辑在同一事务内按该栏目重建，存最终状态与实际 UTC 时刻 |
| `check_state` | 单行：最近一次全台校核的 phase / 明细 / 时区目录与版本 |

`episodes` 上的部分唯一索引保证同一时刻不可能有两期同时播出：

```sql
CREATE UNIQUE INDEX ux_episodes_air_utc
    ON episodes(air_utc) WHERE air_utc IS NOT NULL;
```

- **查询不展开**：`GET /schedule` 只是对物化表做一次带索引的区间扫描
  （`EXPLAIN QUERY PLAN` 可见 `SEARCH episodes USING INDEX ux_episodes_air_utc`），
  停播/跳过的期号 `air_utc IS NULL`，天然不进结果。
- **校验期间仍可查旧表**：SQLite 开 **WAL**，写事务（`BEGIN IMMEDIATE`）不阻塞读连接；
  撞期时事务回滚，物化表与规则表都恢复原样，旧节目单继续可用。
  应用层另有显式撞期预检查，返回带冲突明细的 `409`；唯一索引是并发下的硬兜底。
- **单期优先、期号不变**：重建时先查 `episode_overrides`，命中即按 override 落位，
  常规时段再怎么改，被改期的那一期仍固定在约定 UTC 时刻，编号始终保留。

## 启动校核（时区数据更新后重排常规节目）

物化表 `episodes` 里的 UTC 时刻来自某个版本的 IANA 数据。镜像更新时区数据后，仅靠
重启不会刷新它，所以每个进程启动都会做一次**全台校核**：

1. 先把 `check_state.phase` 置为 `checking` 并提交；此后 `/health` 标明正在校核，
   `GET /schedule`、`/shows/.../episodes` 仍返回**旧表**（WAL 下读写互不阻塞）。
2. 用**当前时区数据**按 `shows` + `slot_rules` + `episode_overrides` 在内存中重建
   *所有*栏目，得到候选全台时刻；期号、`reschedule` 的固定 UTC、`cancel` 原样保留。
3. **按全台重算后的时刻判撞**（跨栏目也在内）；通过后在同一事务里 `DELETE FROM episodes`
   再整表写入，并把 phase 原子地提交为 `ok`。撞期或时区数据不可用则事务整体回滚，
   旧表一行不动。

失败时：

- `phase=collision`：`/health` 的 `check.conflicts` 按 UTC 时刻分组列出
  `show_name + episode_no + status + air_utc`；
- `phase=failed`（缺时区文件/损坏）：`check.reason=timezone_data` 与错误信息；
- 两种情况下 `status=degraded`、`writes_allowed=false`，所有排期写入
  （建栏目、改常规时段、单期改期/停播）返回 `503` 且事务内再校验一次 phase。
  容器 HEALTHCHECK 也会因 `status != ok` 标记不健康。
- `check.tz_path`/`tz_version` 始终描述**当前仍在使用的那份表**所依据的数据源；
  被拒绝的候选目录/版本记录在 `check.reason/message` 与 `POST /admin/recheck` 响应里，
  不会让 /health 误以为活动数据已经换掉。

校核模式由 `RADIO_STARTUP_CHECK` 控制：`sync`（默认，校核完成后才开始服务）或
`background`（立即服务旧表、phase 先显示 `checking`，校核在后台完成）。

**恢复**：换回可用（且不撞期）的时区数据并重启即可自动恢复；也可在保留 SQLite 卷的
服务上用 `POST /admin/recheck` 指定一个目录先校验并应用，无需重启：

```bash
curl -X POST localhost:8000/admin/recheck \
  -H 'content-type: application/json' -d '{"tz_path":"/tzdata"}'
# 不带 tz_path：用当前已选中的时区源重新校核
```

`applied=true` 表示校验通过且整表已替换、活动时区源已切到该目录；`applied=false`
则什么都没改，`conflicts` 给出原因。

时区源选择：默认用镜像内 `tzdata` wheel；设置 `RADIO_TZPATH=/dir[:/dir2]` 可改用外部
编译好的 zoneinfo 目录（`zoneinfo` 文件 + 可选 `tzdata.zi`）。该变量一旦设置即为
权威来源，文件缺失/损坏会如实报错，不会悄悄回退到 wheel。

## 接口

| 方法/路径 | 说明 |
| --- | --- |
| `POST /shows` | 建栏目，带首条常规时段（校核未过时 503） |
| `GET /shows`、`GET /shows/{id}` | 栏目信息 |
| `PUT /shows/{id}/slot` | 从 `valid_from_week` 起改常规时段（撞期 409，整笔回退） |
| `GET /shows/{id}/slot-rules` | 查看常规时段规则 |
| `PUT /shows/{id}/episodes/{n}` | 单期改到 UTC 时刻 / 停播 / 清除安排 |
| `GET /shows/{id}/episodes` | 该栏目全部期号与落位（含 skipped/cancelled） |
| `GET /schedule?start=…Z&end=…Z` | UTC 半开区间节目单，含起点不含终点 |
| `POST /admin/recheck` | 全台重新校核；可选 `{"tz_path": "/dir"}` 校验并切换时区目录 |
| `GET /health`、`GET /docs` | 健康/校核状态、Swagger 演示页 |

写入类接口在校核未通过时返回 `503`（`detail.error = schedule_check_<phase>`，
并附当前 `check` 状态）。`/admin/recheck` 与校核并发时返回 `409 check_in_progress`。

时间参数必须带时区（如 `2026-03-15T23:00:00Z`），无时区返回 422。

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs （根路径 / 会自动跳转）
```

容器首次启动且数据库为空时会写入演示数据（`RADIO_SEED=1`），数据保存在命名卷
`radio-data` 中；之后重启不会重复播种，但**每次启动都会按当前时区数据校核全台**。

演练“更新时区数据后保留卷重启”（假设把新的编译目录放在 `./tzdata`）：

```bash
# 叠加 docker-compose.tzdata.yml：挂载目录并设置 RADIO_TZPATH=/tzdata
RADIO_TZDIR=./tzdata docker compose \
  -f docker-compose.yml -f docker-compose.tzdata.yml up -d --build
curl -s localhost:8000/health | python -m json.tool   # 看 check.tz_version / phase
# 撞期时：旧节目单仍可查，/health 列出冲突，排期写入 503；
# 修好目录后（无需重启）：
curl -X POST localhost:8000/admin/recheck -H 'content-type: application/json' \
     -d '{"tz_path":"/tzdata"}'
```

也可以直接在 `docker-compose.yml` 的 `environment` 里写 `RADIO_TZPATH: /tzdata`
并加一条只读绑定挂载。

## 本地开发（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 本环境用 get-pip.py 引导了 pip
.venv/bin/pip install -r requirements.txt pytest httpx
RADIO_DB_PATH=/tmp/radio.db RADIO_SEED=1 \
  .venv/bin/uvicorn radio.main:app --reload --port 8000

# 测试
RADIO_DB_PATH=/tmp/test.db .venv/bin/python -m pytest tests/ -v
```

## 演示数据（2026 年，首周周一 2026-01-05，共 52 周）

- **Midnight Wave**（America/New_York，周日 02:30）
  - 第 9 期（2026-03-08）落在春令时缺口 → `skipped`；
  - 第 43 期（2026-11-01）回拨日重复时刻 → 取较早一刻（EST，UTC-5）`07:30Z`；
  - 第 45 期起常规时段改为周六 21:00；第 5 期单期改到 `2026-02-10T23:00Z`；第 30 期停播。
- **World Music Hour**（Europe/Berlin，周日 02:30）
  - 第 12 期（2026-03-29）缺口 → `skipped`；第 42 期（2026-10-25）取较早一刻（CEST，UTC+2）`00:30Z`。
