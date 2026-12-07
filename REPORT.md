# 验收报告：辩论赛导播短队名表 + 候问服务

日期：2026-12-07　工作区：`/workspace`（git 分支 `main`，基线提交 `7cc72ee`）

本次在既有“短队名表”服务上**增量交付候问能力**：已上屏场次的候问提交/支持、
导播同题关系（含撤销）、并查集同题组与组内观众去重、按支持人数排序的候问榜、
主持人取题与整组下榜，以及支持/同题/取题的并发线性化。队名表原有功能与测试全部保持不变。

## 0. 本次新增需求逐条落实

| 原题要求 | 落实位置与做法 |
|---|---|
| 给已上屏场次加候问 API，观众可提交问题 | `POST /api/questions`（`app/qna.py::submit_question`）：校验场次存在且 `registered_at` 非空，否则 `404 MATCH_NOT_FOUND` / `409 MATCH_NOT_SCREENED`；题目落 `questions` 表，编号 `AUTOINCREMENT` 单调分配 |
| 观众可用观众编号支持已有问题 | `POST /api/questions/{id}/supports`：`question_supports(question_id,audience_id)` 主键去重；支持不存在的题号 `404 QUESTION_NOT_FOUND` |
| 导播可把两道原题标为同题，标错可撤销这条关系 | `POST /api/questions/links`（无向边，规范化 low/high，重复幂等，自链 `400 SELF_LINK`）；`DELETE /api/questions/links/{link_id}` 删边撤销，重复撤销 `404 LINK_NOT_FOUND` |
| 能沿同题关系连起来的原题算一组 | `qna._components` 并查集求连通分量，组根取组内最小题号；边可传递（A-B、B-C → A/B/C 同组），撤销即删边后重算 |
| 同一观众在组内只计一次支持 | 支持入账时在事务内查该观众是否已支持同组任意题：是则幂等返回 `idempotent:true` 且不新增；榜单 `support_count` 为组内各题支持观众集合并集大小 |
| 候问榜按支持人数从高到低列出各组及原题 | `GET /api/questions/board`：`support_count` 降序、并列按组根升序；每组含全部原题及各自的支持明细 |
| 主持人按原题编号取题，成功即记为已问 | `POST /api/questions/{id}/pick`：置 `questions.asked_at/asked_seq`，写 `question_picked` 事件 |
| 组里只要有题问过，整组从榜上隐藏，直接取题也被退回 | 榜单过滤 `any_asked` 的组（并在响应给 `hidden_group_count`）；取题时组内已有已问题 → `409 QUESTION_GROUP_ALREADY_ASKED`，本题自身已问 → `409 QUESTION_ALREADY_ASKED`，均留 `question_pick_rejected` 事件 |
| 拆组后没有题问过的组恢复上榜 | 撤销删边后分量重算，`_board_view` 自动把不含已问题的新分量重新纳入榜单（实测段落 [5] 与 `test_undo_link_splits_group_and_restores_board`） |
| 支持、改同题关系和取题可同时提交 | 三者都是独立连接 + `BEGIN IMMEDIATE` 写事务，SQLite 写锁串行化；真线程/HTTP 并发实测见 §4.3、§4.4 |
| 榜单取自同一份已入账状态 | 榜单在单个只读快照事务 `db.read_tx`（`BEGIN`…`COMMIT`）内一次性装配三表，不读中间态 |
| 取题以入账时的分组和已问记录为准 | 取题事务在拿写锁后重新加载同题边、并查集分组与已问集合再判断，不使用请求外的缓存 |
| 用 SQLite 保存，重载或清空赛程后旧问题编号失效 | 新增 `questions/question_supports/question_links` 三表（WAL、外键级联）；`setup/seed/reset` 同事务清空三表且**不重置** `AUTOINCREMENT` 序列——旧号永久 404、新号不复用；进程重启数据保留（实测 §4.4 重启验证） |
| 用现有 Docker Compose 启动，在 /docs 演示 | 未改 compose/Dockerfile（新代码随 `COPY app` 进镜像，无新依赖）；6 个新路径全部注册进 OpenAPI，归入「候问」标签；首页 `/` 增只读候问榜面板 |
| 交付前核对改动，实测撤销同题和并发取题，写明功能/结果/余项 | 本报告；35 个 pytest 全绿；`scripts/live_qna_check.py` 真实 uvicorn HTTP 实测 39 项断言全 PASS，含撤销同题与并发取题专项 |

## 1. 原有需求落实（队名表，保持不变）

| 原题要求 | 落实位置与做法 |
|---|---|
| FastAPI 接收对阵和最多 16 支队伍（含候补），每队至多 3 个简称 | `app/models.py`：`SetupIn.teams` 1..16、`TeamIn.aliases` 1..3，Pydantic 校验 + 去重保序/非空/长度；`alternate` 标记候补；`POST /api/setup` |
| 排出队名表：同队跨场同一简称；同场两队不重名 | 求解器按“队伍”建变量，一名一值（跨场天然一致）；每条比赛边是 `!=` 约束；`app/solver.py` 精确 CSP |
| 上屏前提交画面的对阵和简称，与现用表相符才放行 | `POST /api/register`：严格比对场次双方 id 与两个简称（字段级 problems + expected 回显），不符 `409 REGISTRATION_MISMATCH`，零写入 |
| 放行并锁定两队简称 | 登记成功同事务置 `matches.registered_at/reg_payload` 与 `team_names.locked=1/locked_at`；求解器对锁定队固定取值，换队不可改 |
| 临时换队一次调整多场未上屏对阵 | `POST /api/swaps` 的 `changes` 可含多场；目标场任一已登记即 `409 SWAP_TARGET_SCREENED` 整批退回；新对阵 = 旧对阵叠加变更 |
| 保住锁定简称，使换队前后都参赛的队改名数最少，列出改名队和新简称 | 目标集合 `R = P_old ∩ P_new`；字典序优化 `(R 中改名数, 全表变动数)`；精确分支限界求全局最优；响应 `renamed=[{team_id,team_name,old_short,new_short}]` |
| 排不出就退回，继续用原对阵和队名表 | 求解失败抛 `InfeasibleError` → `409 SWAP_INFEASIBLE/SETUP_INFEASIBLE`；校验/求解/写入在同一 `BEGIN IMMEDIATE` 事务，异常 ROLLBACK；退回事件留 `swap_rejected` 审计 |
| 登记与换队同时提交，按各自入账时状态判断 | 每写请求独立连接 + `BEGIN IMMEDIATE` 写锁，SQLite 串行化；后入账事务在锁释放后读到先入账已提交状态；`events.seq` 单调记录入账顺序 |
| SQLite 保存状态 | 表 `teams/matches/team_names/events/meta`，WAL、外键、`busy_timeout=30s`；文件路径 `DEBATE_DB` |
| 可启动的 Docker Compose，在 /docs 演示 | `Dockerfile`（python:3.11-slim，钉版依赖，非 root，HEALTHCHECK）+ `docker-compose.yml`（端口 8000、命名卷 `debate-data:/data`、空库自动播种）；`/docs` Swagger + `/redoc` + 首页状态面板 + 5 个演示动作接口 |
| 收尾核对改动，实测跨场改名和登记撞换队，写明功能/结果/余项 | 本报告；`tests/` 21 用例；`scripts/live_check.py` 真实 uvicorn HTTP 实测，转录 `docs/live_check_transcript.txt` |

## 2. 做成的功能

1. **受理与初排**：整单提交队伍（≤16，含候补标记，每队 ≤3 简称）与场次；引用完整性、id 唯一、同队不成场等校验；初次排表取确定性最优可行解（偏好报名顺序）。
2. **现用队名表查询**：`GET /api/table`、`GET /api/state`（含锁定状态、登记时间、事件流）。
3. **上屏登记**：四项严格相符核验；通过后登记场次并锁定两队简称；同画面重复提交幂等；冲突返回字段级差异与期望值。
4. **多场换队 + 最小改名**：
   - 支持一个批次调整任意多场未上屏对阵（含候补上场、重新配对）；
   - 锁定队简称作为硬约束；
   - 精确求解最小化“换队前后都参赛队”的改名数，次目标最小化全表变动并保证确定性；
   - 返回改名队清单（旧→新）、最优值、搜索节点数与新全量快照；
   - 不可行/目标场已上屏/参数非法均整批退回，原表原样保留，且退回原因进审计事件。
5. **并发线性化**：SQLite 立即写锁 + 每请求事务，登记/换队赛跑的每种结局都满足线性化不变量（测试与 HTTP 实测双覆盖）。
6. **持久化与演示**：SQLite 文件 + Docker 命名卷；容器首启自动载入 14 队 11 场内置剧情；`/docs` 可一键播种、跨场换队、两种撞车路径、锁保换队；首页有实时表格。
7. **可观测**：`events` 审计流（setup/seed/register/swap/swap_rejected/reset +
   `question_submitted/question_supported/question_linked/question_link_undone/question_picked/question_pick_rejected`，
   完整 payload/result + 自增 seq + UTC 时间）。

### 2.1 本次新增：候问（8 个 HTTP 端点 + 3 张表）

1. **提交候问**：仅受理已上屏场次；题目文本/观众编号非空校验（≤500/≤64 字）；返回新题号与即时榜单。
2. **观众支持**：按观众编号支持任意原题；**同题组内同一观众只计一次**，重复支持（含改投组内
   另一题）幂等并回指首次支持的题号；新观众支持才入账并写事件。
3. **同题关系**：导播把两道原题标为同题，无向、服务端规范化存储、重复提交幂等；并查集支持
   任意深度的传递并组。撤销按 `link_id` 删一条边，分量自动重算——含已问题的分量继续隐藏，
   不含已问题的分量立即恢复上榜。
4. **候问榜**：单快照事务装配；按组输出（组根、去重后支持人数与观众列表、原题明细、每题支持
   人数、已问标记），支持人数降序、组根升序；另给 `hidden_group_count/total_question_count`
   与现行同题边。`GET /api/questions` 提供导播全量视角（含已问/已隐藏题与组根）。
5. **主持人取题**：入账时重读分组与已问记录；成功记 `asked_at/asked_seq`；题已问或组内有题
   已问分别返回 `409 QUESTION_ALREADY_ASKED` / `409 QUESTION_GROUP_ALREADY_ASKED`，
   退回同事务留痕，业务状态不变。
6. **生命周期与编号**：`setup/seed/reset` 在同一事务清空候问三表（外键 `ON DELETE CASCADE`），
   `AUTOINCREMENT` 不重置，旧编号随后一律 404；SQLite 文件持久化，进程重启候问与支持均保留。
7. **并发线性化**：支持/同题/取题共用 `BEGIN IMMEDIATE` 写锁模型，与队名表写入互相串行；
   并发取题恰好一次成功，重复支持在并发下仍只落一条。

## 3. 算法与关键剧情（已被实测锁定）

求解器不是贪心：16 变量 × 每域 ≤3 值，位掩码表示值域，`!=` 边做单值传播至不动点，
MRV + 度优先选变量，值序优先沿用现用简称，分支限界按 `(主改名数, 全表变动数)` 剪枝，
返回全局最优。40 个随机小实例与 `itertools.product` 暴力枚举比对最优值全部一致。

内置剧情故意构造了**跨场连锁**（见 `app/seed.py`）：

- `t_xf1 星火一队`、`t_xf2 星火二队` 首选简称都是“星火”，初始不同场 → 旧表允许同简称；
- 换队批次把 m7 改为 `t_xf1 vs t_xf2`，旧表下 m7 双双“星火”；
- 贪心改 `t_xf2` 第二简称“燎原”会与 m11 对手 `t_yh`（首选“燎原”）撞名；
  改 `t_xf1` 的“燧光/星”分别在 m9 撞 `t_zf=燧光`、m10 撞 `t_lx=星`；
- 全局唯一的“仅改 1 个保留队”最优解：**`t_xf2：星火 → 火`**；
  新简称“火”同时用于 m7（星火 vs 火）和 m11（火 vs 燎原），体现同队跨场同名。
- 求解仅探索 76 个搜索节点（初始排表 42）。

## 4. 实测结果（本环境真实执行）

环境：Python 3.11.2，依赖按 `requirements.txt` 钉版安装（fastapi 0.115.6 / pydantic 2.10.4 /
uvicorn 0.34.0 / httpx 0.28.1）；工作区 `/workspace`。

### 4.1 自动化测试 `pytest -q`

```
35 passed, 1 warning in 2.46s
```

覆盖：求解器约束/最优性/锁定/不可行/40 例暴力比对（`tests/test_solver.py`，8 例）；
API 全流程与各类 4xx/409、回滚、幂等、持久化（`tests/test_api.py`，11 例）；
**候问 API 10 例**（`tests/test_qna.py`：上屏门槛、提交与编号、支持去重/幂等、
同题校验与传递分组、榜单排序、取题下榜、撤销拆组恢复、404、重置/重受理编号失效、
服务层直调）；真线程并发 6 例（`tests/test_concurrency.py`：原 2 例 + 候问 4 例）。

候问并发测试（服务层真线程 + 同一 SQLite 文件，屏障同时提交）：

```
[qna race] {'pick_before_link': 4, 'link_before_pick': 4}
6 passed
```

- 6 线程同时取同一题：**恰好 1 次成功**，其余 5 次 `QUESTION_ALREADY_ASKED`，库内仅 1 条已问记录；
- 支持/同题/取题三写并发 8 轮：三笔均成功入账，两种入账顺序 4:4 都出现，
  逐轮对账“同组再取必被整组退回、独立题不受影响、同观众仅一条支持”等不变量；
- 8 个相同观众并发支持同一题：主键约束 + 入账判断下只落 1 条支持。

### 4.2 HTTP 端到端实测 `python scripts/live_check.py`

脚本以与 Dockerfile 相同的命令 `python -m uvicorn app.main:app --host 127.0.0.1 --port <随机端口>`
启动真实服务（独立临时 SQLite，`AUTO_SEED=0`），跑完 8 个段落，**退出码 0，全部断言 PASS**；
完整转录：`docs/live_check_transcript.txt`，服务日志 `docs/uvicorn_live.log`（运行时生成，无 ERROR/Traceback）。

关键实测输出（摘录）：

```
[2] POST /api/demo/cross-swap -> HTTP 200
  renamed = [{"team_id":"t_xf2","team_name":"星火二队","old_short":"星火","new_short":"火"}]
  renamed_count=1 optimal_renamed_retained=1 explored_nodes=76 event_seq=2
  [PASS] 改名清单恰为 t_xf2 星火→火
  [PASS] m7 画面 ('星火','火') 符合跨场结果 ('星火','火')
  [PASS] m11 画面 ('火','燎原') 符合跨场结果 ('火','燎原')
  [PASS] 全部 11 场同场不重名

[3] 顺序碰撞 A（登记先）：登记 m1 -> 200 锁定 [t_qf,t_my]
    race-swap -> 409 SWAP_TARGET_SCREENED（已上屏场次，整批退回）
    [PASS] 退回后 m1 原对阵不变且仍已上屏
    lock-preserve-swap(m5: qf vs 青鸾) -> 200 renamed=[]
    [PASS] 清风锁定简称仍为「清风」；m1/m5 跨场同为清风；m5 显示 清风 vs 青鸾

[4] 顺序碰撞 B（换队先）：race-swap -> 200（m1 = 清风 vs 白虎）
    旧画面登记 -> 409 REGISTRATION_MISMATCH（details.expected 回显 qf/bh、清风/白虎）
    按新表重提 -> 200，锁定 {t_qf,t_bh}

[5] 排不出：infeasible 种子 + 把单简称同为「同阈」的 t_y/t_z 配成 m2
    -> 409 SWAP_INFEASIBLE
    [PASS] 退回后原对阵完全不变 / 原队名表完全不变；events 留 swap_rejected

[6] 重启 uvicorn（同一 DB 文件、新端口）：
    [PASS] 状态仍在（t_y/t_z=同阈）；[PASS] 审计事件跨重启保留

[7] HTTP 并发赛跑 8 轮（屏障 + 每线程独立 httpx 客户端；存档转录为最终一次运行）：
    轮1、轮4：register=200 / swap=409 SWAP_TARGET_SCREENED（登记先，2 轮）
    轮2/3/5/6/7/8：register=409 REGISTRATION_MISMATCH / swap=200（换队先，6 轮）
    并发赛跑入账顺序分布: {'register_first': 2, 'swap_first': 6}
    [PASS] 8 轮全部满足线性化不变量
    （同一会话此前一次 HTTP 运行分布为 6:2；服务层 10 轮真线程测试为 4:6——
      先后比例随调度波动，但每轮结局都符合“后入账者按入账时状态判断”的不变量）
[8] /api/events 可见 seed/register/swap_rejected 与自增 seq
实测完成：全部断言通过（40 项 PASS，退出码 0）
```

另核验：`/openapi.json` 200，18 个路径全部注册（原 12 + 候问 6）；
`/docs` 200 且引用 openapi；`python -m compileall app scripts tests` 通过；
`docker-compose.yml` 经 YAML 解析合法。

### 4.3 候问 HTTP 端到端实测 `python scripts/live_qna_check.py`

与 Dockerfile 相同的 uvicorn 启动命令、独立临时 SQLite（`AUTO_SEED=0`），9 个段落
**39 项断言全部 PASS、退出码 0**；完整转录 `docs/live_qna_transcript.txt`，
服务日志 `docs/uvicorn_qna_live.log`（无 ERROR/Traceback）。其中两项指定实测：

**(a) 撤销同题关系（段落 [5]）**

```
[3] q1/q2 标同题，v1/v2 支持 q1、v3 支持 q2、v1 改支持 q2 被幂等去重
    [PASS] 榜单按支持人数降序：组q1=3人在前，组q3=1人在后
[4] 取 q1 -> 200；[PASS] q1 组整组下榜仅 q3 在榜（hidden_group_count=1）
    取 q2 -> 409 QUESTION_GROUP_ALREADY_ASKED；重取 q1 -> 409 QUESTION_ALREADY_ASKED
[5] DELETE /api/questions/links/1
    [PASS] q2 拆出后恢复上榜（q1 仍隐藏，q3 在榜），榜单 roots=[2,3]
    [PASS] 隐藏组只剩 q1；拆组后 q2 可以正常取题；重复撤销 404 LINK_NOT_FOUND
```

**(b) 并发取题（段落 [6]，6 线程屏障同时 `POST /api/questions/{q4}/pick`）**

```
成功=[5] 被拒=[(0,'QUESTION_ALREADY_ASKED'),(1,...),(2,...),(3,...),(4,...)]
[PASS] 并发取题恰好 1 次成功
[PASS] 其余 5 次均为 QUESTION_ALREADY_ASKED
[PASS] 库内已问记录恰好 3 条（q1/q2/q4）
```

段落 [7] 另做 3 轮“支持 + 标同题 + 取题”三写 HTTP 并发：每轮三笔全部 200 入账，
随后同组另一题取题均被 `QUESTION_GROUP_ALREADY_ASKED` 退回、独立题保持在榜。
段落 [8]/[9] 验证清空赛程后旧题号 `404 QUESTION_NOT_FOUND`、榜单归零，
以及六类 `question_*` 审计事件齐全。

### 4.4 SQLite 跨重启持久化（候问专项）

另起两次 uvicorn 进程共用同一 DB 文件实测：第一次进程提交候问与支持后终止，
第二次进程 `GET /api/questions/board` 仍读到原题目、支持人数与分组，并可成功取题；
验证候问状态与队名表一样由 SQLite 文件承载、重载不丢（而“清空/重开赛程”才使旧编号失效）。

## 5. 本次改动清单（相对基线 `7cc72ee`）

```
app/db.py        schema 新增 questions/question_supports/question_links 三表（AUTOINCREMENT、
                 外键 ON DELETE CASCADE、索引）；新增只读快照事务 read_tx
app/models.py    新增 QuestionIn / SupportIn / QuestionLinkIn（Pydantic 非空/长度校验）
app/qna.py       【新增】候问事务层：提交/支持/同题/撤销/并查集分组/榜单/取题，约 330 行
app/service.py   setup_competition 与 reset_state 在同一事务清空候问三表（不清 AUTOINCREMENT 序列）
app/main.py      注册 6 个候问路由（「候问」标签）；首页增只读候问榜面板；标题/版本升至 1.1.0
tests/test_qna.py           【新增】10 个候问 API/服务层用例
tests/test_concurrency.py   新增 4 个候问真线程并发用例（并发取题/三写赛跑/重复支持去重）
scripts/live_qna_check.py   【新增】候问真实 uvicorn HTTP 实测（含撤销同题、并发取题）
scripts/live_check.py       启动子进程时保留外部 PYTHONPATH（仅便于无系统依赖的本机实测，容器无影响）
docs/live_qna_transcript.txt    【新增】候问实测完整转录（39 PASS）
docs/uvicorn_qna_live.log       候问实测服务日志（运行产物）
README.md        增候问功能说明、/docs 演示路径、API 表与示例、并发/持久化模型、目录
.gitignore       增 .pylibs/（本机引导安装的依赖目录，不入库）
```

队名表既有路由、求解器、演示剧情与 21 个原始用例行为零变化（本次后全量 35 用例通过）。
Dockerfile / docker-compose.yml / requirements.txt **未改动**：新代码随镜像既有的
`COPY app ./app` 进入，未引入第三方新依赖（仅用标准库 `sqlite3` 与现有 FastAPI/Pydantic）。

## 6. 余项与已知限制

1. **未在本机实际 `docker compose up`**：该沙箱无 docker/podman/nerdctl 等运行时、
   无 `/var/run/docker.sock`、当前用户无免密 sudo，无法构建/启动镜像。本机 Python 3.11.2
   也无系统级 pip/venv，故把与 `requirements.txt` 一致的钉版依赖引导安装到仓库内
   `.pylibs/`（已 gitignore），用 Dockerfile 中同一 uvicorn 启动命令完成全部 HTTP 实测；
   Compose YAML 已解析校验、OpenAPI 18 路径已核验。有 Docker 的环境执行
   `docker compose up --build` 即可做镜像级确认（镜像内 `pip install` 需可访问 PyPI 或镜像源）。
2. 服务定位为单赛事导播工具：单 SQLite 文件、单进程 uvicorn；WAL + IMMEDIATE 事务保证
   并发正确性，建议 `--workers 1`（compose 当前即单 worker）；多实例共享 SQLite 不在范围。
3. 鉴权/多用户/操作权限未在原题范围内：观众编号、导播动作均无身份认证，
   `/api/demo/*` 含重置/播种，生产部署应关 `AUTO_SEED` 并在网关加鉴权。
4. 候问文本上限 500 字、观众/场次 id 上限 64 字、单批无分页（赛事规模内足够）；
   榜单为全量装配（并查集 O(nα(n))），未做游标分页，若题量过万再加分页与物化分组表。
5. 并发赛跑的**入账先后分布随调度波动**（本次三写赛跑为 4:4，重跑比例可能不同）；
   产品保证的是“无论谁先入账，都按入账时的分组/已问状态正确判定、不变量恒成立”，
   两种顺序已由屏障并发测试强覆盖（要求各至少出现 1 次）。
6. 同题关系允许在“已有题问过”的组上继续加边（加边后新并入题随组下榜），原题未禁止该操作；
   撤销仍可随时拆组恢复。若业务上希望已问组冻结改边，可再加一条校验，当前按最小约束实现。
7. 题目未要求提交 git commit，改动保留在工作区未提交；如需可按分支提交并附 Co-Authored-By 署名。
