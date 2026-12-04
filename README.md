> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 运河船闸通航公告索引（`berthnotice`）

面向**内河航运调度员**的纯 Python 3.11 标准库后端服务，围绕**船闸检修与水位限行通告批次**提供在线检索、目录暂存发布与回滚、禁售与窗口校验、双时点遥测兼容及回执审计能力，最终输出**撤单回滚后按生效世代可检索的通航闸室列表**。

## 核心特性

- **零第三方依赖**：全程仅使用 Python 3.11 标准库（`sqlite3`、`http.server.ThreadingHTTPServer`、`dataclasses`、`argparse`、`unittest`），无需联网装包。
- **持久化状态与版本传播**：内置 SQLite WAL 账本与原子 JSON 回执导出，维护 `lexicon`、`catalog`、`restriction`、`telemetry` 四维世代号。
- **双形态交互**：提供结构化 CLI 子命令与 JSON HTTP API，内置 `sample_data/baseline_seed.json` 与 `sample_data/dirty_scenario.json`。

## 模块结构

- **M1 `canal_parser`（航道通告词条解析）**：规范船闸别称与航段缩写并保留字符偏移映射。
- **M2 `notice_staging`（通告增量暂存与撤单）**：隔离坏行通告、乐观锁发布增量并在撤单回滚时递增世代。
- **M3 `draft_restriction`（吃水限行与禁航覆盖）**：按半开检修窗口执行禁航硬拦截，回滚不复活已封闸室。
- **M4 `lock_indexer`（航段倒排与闸型召回）**：在当前生效世代上构建航段倒排与吨级适配双路召回。
- **M5 `waterlevel_feed`（水位站双时点观测）**：读取采样与入库双合法的水深观测并在断传时兜底。
- **M6 `passage_planner`（过闸候选排序编排）**：按吃水余量、通航窗口与匹配度生成可通航闸室清单；`route_finder` 额外提供封航后路线检索（额定吨级硬门槛、直达优先与分级放宽、绕航/等待双侧代价排序、词典胜出闸名与原词位置引用）。
- **M7 `bulletin_receipt`（调度回执与世代核对）**：登记调度查询回执，世代更新或禁航变更后拒绝过期复用。

## 快速开始

```bash
# 1. 初始化数据并检查状态
PYTHONPATH=src python3 -m berthnotice init-db
PYTHONPATH=src python3 -m berthnotice status

# 2. 执行常规查询与脏数据退化演示
PYTHONPATH=src python3 -m berthnotice search-locks --query "三线深水闸 3000吨" --at "2026-12-02T10:00:00Z"
PYTHONPATH=src python3 -m berthnotice demo-dirty

# 2b. 封航后过闸路线检索（吨级硬门槛 + 直达优先 + 分级放宽 + 代价排序）
PYTHONPATH=src python3 -m berthnotice find-route \
  --query "苏北干线的三千吨船找封航后的可走闸室" \
  --at "2026-12-02T10:00:00Z"
# 词典重叠别称按优先级改判后，以胜出闸名召回并标注原词位置：
PYTHONPATH=src python3 -m berthnotice find-route --query "三线深水闸 3000吨" --zone "苏北干线"
# 等价 HTTP 接口：POST /api/v1/passage/route ；GET /api/v1/passage/route?q=...&zone=...
```

## 封航后过闸路线检索（`find-route` / `/api/v1/passage/route`）

面向「苏北干线三千吨船在封航后的可走闸室」这类调度问题，在 M1–M7 现有链路之上新增
`passage_planner.route_finder` 决策层，口径如下：

- **吨级硬门槛**：从查询解析要求额定吨级（`3000吨`、`三千吨`、全角 `３０００吨`、`2千吨` 均可）；
  闸室额定吨级依次从 `extra_meta.rated_tonnage` 等结构化字段、标题/标签的 `N吨级` 声明、
  文本 `N吨` 表述解析。**额定不足或不明的闸室一律不得放行**，并在 `screening` 中给出
  `LCK_TONNAGE_INSUFFICIENT` / `LCK_TONNAGE_UNKNOWN` 原因。
- **复用封航拦截**：M3 半开检修窗口、目录有效期与授权可见性快照继续作为硬拦截；
  被封航的通告记录不会进入候选。
- **词典改判与原词位置**：重叠别称（如「三线深水闸」同时映射 C-01/C-02）按评估时点生效规则的
  `priority` 取胜出词；`lexicon_verdict` 列出全部竞争规则与改判结果，路线条目 `citations`
  用 `orig_start/orig_end` 标出原词（别名、吨级、航段）在查询中的字符区间，召回以胜出闸名为准。
- **先直达再放宽**：直达 = 可见 + 吨级合格 + 同航段 + 命中胜出闸名。**有合格直达命中时只列直达闸室**，
  不产生放宽步骤。直达为空才分级放宽，并在 `relaxation_steps` 与 `relaxation_summary` 中
  交代松了哪项条件：第 1 层松「闸名直达限定」（保留本段，对应等白班、少走一程），
  第 2 层松「航段范围限定」（纳入邻近航段，对应绕一程赶夜航）。
- **双侧代价排序**：放宽候选按 `综合代价 = 绕航代价（每程默认 6h，可由 meta `detour_legs`/
  `detour_cost_h` 覆盖）+ 到最近可用班期的等待代价（默认白班 08:00–18:00、夜航 20:00–次日06:00，
  本地时区默认 UTC+8，可由 `--tz-offset` / `tz_offset_hours` 调整；meta `wait_hours`、
  `operation_windows` 可覆盖）升序排列，`ranking_rationale` 同时对比本段等待与邻段绕航两边代价。
- **空清单契约**：所有层级都没有「可见且额定吨级≥要求」的闸室时，返回
  `outcome_code=ROUTE_NO_QUALIFIED_LOCK`、`routes=[]`（序列化别名 `open_locks=[]`）与中文 grounded answer。
- `search-locks` / `POST /api/v1/locks` 的响应新增 `passage_route` 块；其经典 `open_locks`
  主排序在查询含吨级要求时同样执行吨级硬门槛（默认不传吨级的旧调用行为不变）。

```bash
# 3. 启动 HTTP 服务（默认端口 18242）
PYTHONPATH=src python3 -m berthnotice serve --host 0.0.0.0 --port 18242
```

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

## Docker Compose 部署

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18242/healthz
```

更多契约与运维细节请参阅 `docs/SPEC.md`、`docs/DEPTH.md` 与 `docs/RUNBOOK.md`。
