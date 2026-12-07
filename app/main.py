"""FastAPI 应用：辩论赛导播短队名表。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
交互演示：http://localhost:8000/docs （Swagger UI）
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError

from . import db, qna, seed, service
from .config import AUTO_SEED, DB_PATH
from .models import (
    QuestionIn,
    QuestionLinkIn,
    RegisterIn,
    SeedIn,
    SetupIn,
    SupportIn,
    SwapIn,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db(db.connect(DB_PATH))
    if AUTO_SEED:
        conn = db.connect(DB_PATH)
        try:
            db.init_db(conn)
            count = conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0]
        finally:
            conn.close()
        if count == 0:
            service.seed_canonical(DB_PATH)
    yield


app = FastAPI(
    title="辩论赛导播 · 短队名表与候问服务",
    description=(
        "接收对阵与至多 16 支队伍（含候补，每队至多 3 个简称），排出跨场一致、"
        "同场不重名的队名表；上屏登记核验相符后锁定两队简称；临时换队可一次调整"
        "多场未上屏对阵，在保住锁定简称前提下最小化保留队改名数，排不出则整体退回。"
        "另为已上屏场次提供候问：观众提交问题/支持，导播维护同题关系（可撤销），"
        "同题连通分量成组、组内同一观众只计一次支持，候问榜按支持人数排序，"
        "主持人取题成功即已问、组内有题已问则整组下榜。"
        "状态持久化于 SQLite，写事务以 BEGIN IMMEDIATE 线性化并发。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


@app.exception_handler(service.ApiError)
async def api_error_handler(request: Request, exc: service.ApiError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@app.exception_handler(ValidationError)
async def pydantic_error_handler(request: Request, exc: ValidationError):
    return JSONResponse(status_code=422, content={"error": {"code": "VALIDATION_ERROR",
                                                           "message": "请求参数校验失败",
                                                           "details": exc.errors()}})


@app.get("/healthz", tags=["运维"], summary="健康检查")
def healthz():
    ok = True
    try:
        conn = db.connect(DB_PATH)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception:
        ok = False
    return {"status": "ok" if ok else "degraded", "db": DB_PATH, "auto_seed": AUTO_SEED}


@app.get("/api/state", tags=["队名表"], summary="获取完整赛况、现用队名表、锁定状态与审计事件")
def get_state():
    return service.get_state(DB_PATH)


@app.get("/api/table", tags=["队名表"], summary="只取队名表与每场画面简称")
def get_table():
    snap = service.get_state(DB_PATH)
    return {
        "competition_name": snap["competition_name"],
        "teams": [
            {"team_id": t["team_id"], "team_name": t["team_name"],
             "short": t["short"], "locked": t["locked"], "aliases": t["aliases"]}
            for t in snap["teams"]
        ],
        "matches": snap["matches"],
        "locked_teams": snap["locked_teams"],
    }


@app.get("/api/events", tags=["审计"], summary="入账事件流（seq 即提交入账顺序）")
def get_events(limit: int = 100):
    return {"events": service.list_events(limit=min(limit, 500), db_path=DB_PATH)}


@app.post("/api/setup", tags=["受理"], summary="提交对阵与队伍（≤16，每队≤3 简称）并排出队名表")
def setup(payload: SetupIn):
    return service.setup_competition(payload, db_path=DB_PATH)


@app.post("/api/register", tags=["上屏登记"], summary="导播提交画面对阵+简称；与现用表相符才放行并锁定两队")
def register(payload: RegisterIn):
    return service.register_match(payload, db_path=DB_PATH)


@app.post("/api/swaps", tags=["临时换队"], summary="一次调整多场未上屏对阵；最小化保留队改名并返回改名清单")
def swap(payload: SwapIn):
    return service.apply_swap(payload, db_path=DB_PATH)


# ---- 候问：提交 / 支持 / 同题关系 / 候问榜 / 主持人取题 ----

@app.post("/api/questions", tags=["候问"],
          summary="观众向已上屏场次提交候问（原题），返回新问题编号与最新榜单")
def submit_question(payload: QuestionIn):
    return qna.submit_question(payload, db_path=DB_PATH)


@app.get("/api/questions/board", tags=["候问"],
         summary="候问榜：按支持人数从高到低列出各同题组及原题（组内有题已问则整组隐藏）")
def question_board():
    return qna.get_board(db_path=DB_PATH)


@app.get("/api/questions", tags=["候问"],
         summary="导播视角：全部原题（含已问/已隐藏）与同题边，便于核对与撤销")
def list_questions():
    return qna.list_questions(db_path=DB_PATH)


@app.post("/api/questions/{question_id}/supports", tags=["候问"],
          summary="观众用本人编号支持已有原题；同题组内同一观众只计一次（重复支持幂等）")
def support_question(question_id: int, payload: SupportIn):
    return qna.support_question(question_id, payload, db_path=DB_PATH)


@app.post("/api/questions/links", tags=["候问"],
          summary="导播把两道原题标为同题（无向，重复提交幂等）")
def link_questions(payload: QuestionLinkIn):
    return qna.create_link(payload, db_path=DB_PATH)


@app.delete("/api/questions/links/{link_id}", tags=["候问"],
            summary="撤销一条同题关系；拆组后没有题问过的组恢复上榜")
def unlink_questions(link_id: int):
    return qna.undo_link(link_id, db_path=DB_PATH)


@app.post("/api/questions/{question_id}/pick", tags=["候问"],
          summary="主持人按原题编号取题；成功记为已问，组内有题已问则整组退回")
def pick_question(question_id: int):
    return qna.pick_question(question_id, db_path=DB_PATH)


# ---- /docs 演示一键动作（等价于用固定剧情调用上面的通用接口） ----

@app.post("/api/demo/seed", tags=["演示"], summary="载入内置 14 队 11 场演示赛程（会重置当前数据）")
def demo_seed(body: SeedIn | None = None):
    scenario = body.scenario if body else "canonical"
    if scenario == "infeasible":
        return service.setup_competition(seed.INFEASIBLE_SETUP, db_path=DB_PATH, event_type="seed")
    return service.seed_canonical(DB_PATH)


@app.post("/api/demo/reset", tags=["演示"], summary="清空全部状态")
def demo_reset():
    return service.reset_state(DB_PATH)


@app.post("/api/demo/cross-swap", tags=["演示"], summary="执行跨场改名批次 CROSS_SWAP（5 场调整，唯一最优改 t_xf2→火）")
def demo_cross_swap():
    return service.apply_swap(seed.cross_swap(), db_path=DB_PATH)


@app.post("/api/demo/race-swap", tags=["演示"], summary="执行撞击登记的 m1 换队批次 RACE_SWAP")
def demo_race_swap():
    return service.apply_swap(seed.race_swap(), db_path=DB_PATH)


@app.post("/api/demo/lock-preserve-swap", tags=["演示"], summary="执行含锁定队清风的 m5 调整批次")
def demo_lock_preserve_swap():
    return service.apply_swap(seed.lock_preserve_swap(), db_path=DB_PATH)


_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>辩论赛导播 · 短队名表与候问</title>
<style>
  body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#0f172a;color:#e2e8f0}
  header{padding:20px 28px;background:#1e293b;border-bottom:1px solid #334155}
  h1{font-size:20px;margin:0 0 6px}
  a{color:#7dd3fc;margin-right:16px}
  main{padding:20px 28px;max-width:1100px;margin:auto}
  .cards{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px}
  .card{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px 16px;min-width:150px}
  .card b{font-size:22px;display:block;color:#fbbf24}
  table{border-collapse:collapse;width:100%;background:#1e293b;border-radius:10px;overflow:hidden}
  th,td{border-bottom:1px solid #334155;padding:8px 10px;text-align:left;font-size:14px}
  th{background:#0f172a;color:#94a3b8;font-weight:600}
  .lock{color:#f87171;font-weight:700}
  .ok{color:#4ade80}.bad{color:#f87171}
  button{background:#2563eb;color:#fff;border:0;border-radius:8px;padding:8px 14px;margin:4px 8px 4px 0;cursor:pointer}
  button.sec{background:#475569}
  pre{background:#020617;padding:12px;border-radius:8px;overflow:auto;max-height:360px;font-size:12px}
</style></head>
<body>
<header><h1>辩论赛导播 · 短队名表与候问服务</h1>
<div><a href="/docs">📘 Swagger /docs</a><a href="/redoc">📕 ReDoc</a><a href="/api/state">/api/state</a><a href="/api/events">/api/events</a><a href="/api/questions/board">/api/questions/board</a></div></header>
<main>
  <div class="cards">
    <div class="card">队伍数<b id="n-teams">-</b></div>
    <div class="card">场次<b id="n-matches">-</b></div>
    <div class="card">已上屏<b id="n-reg">-</b></div>
    <div class="card">锁定简称<b id="n-locked">-</b></div>
  </div>
  <p>
    <button onclick="act('/api/demo/seed','POST')">① 载入演示赛程</button>
    <button onclick="act('/api/demo/cross-swap','POST')">② 跨场换队改名</button>
    <button class="sec" onclick="load()">刷新</button>
  </p>
  <h3>现用对阵与画面简称</h3>
  <table><thead><tr><th>场次</th><th>主队</th><th>画面简称</th><th></th><th>画面简称</th><th>客队</th><th>上屏</th></tr></thead>
  <tbody id="rows"></tbody></table>
  <h3>队伍名表</h3>
  <table><thead><tr><th>队伍</th><th>全称</th><th>报名简称</th><th>现用</th><th>锁定</th></tr></thead>
  <tbody id="teams"></tbody></table>
  <h3>候问榜（同题组按支持人数排序，已问组下榜）</h3>
  <p style="font-size:13px;color:#94a3b8">提交/支持/同题/取题请在 <a href="/docs">/docs</a> 的「候问」分组操作；本面板只读刷新。</p>
  <table><thead><tr><th>组</th><th>支持人数</th><th>原题（编号/场次/提问观众）</th><th>状态</th></tr></thead>
  <tbody id="qgroups"></tbody></table>
  <h3>同题关系（含已撤销外的现行边）与全部原题</h3>
  <pre id="qall">loading…</pre>
  <h3>最近入账事件</h3><pre id="events">loading…</pre>
</main>
<script>
async function load(){
  const s = await (await fetch('/api/state')).json();
  document.getElementById('n-teams').textContent = s.teams.length;
  document.getElementById('n-matches').textContent = s.matches.length;
  document.getElementById('n-reg').textContent = s.matches.filter(m=>m.registered).length;
  document.getElementById('n-locked').textContent = s.locked_teams.length;
  document.getElementById('rows').innerHTML = s.matches.map(m=>`<tr>
    <td>${m.match_id}</td><td>${m.home_team_id}</td>
    <td>${m.home_short??'—'}</td><td>vs</td><td>${m.away_short??'—'}</td><td>${m.away_team_id}</td>
    <td class="${m.registered?'lock':'ok'}">${m.registered?'已上屏':'未上屏'}</td></tr>`).join('');
  document.getElementById('teams').innerHTML = s.teams.map(t=>`<tr>
    <td>${t.team_id}${t.alternate?' <span class="bad">候补</span>':''}</td><td>${t.team_name}</td>
    <td>${t.aliases.join(' / ')}</td><td><b>${t.short??'—'}</b></td>
    <td class="${t.locked?'lock':''}">${t.locked?'🔒 '+ (t.locked_at??''):''}</td></tr>`).join('');
  document.getElementById('events').textContent = JSON.stringify(s.events.slice(0,12), null, 2);
  loadQuestions();
}
async function loadQuestions(){
  const [b, all] = await Promise.all([
    (await fetch('/api/questions/board')).json(),
    (await fetch('/api/questions')).json()
  ]);
  document.getElementById('qgroups').innerHTML = (b.groups||[]).map(g=>`<tr>
    <td>#${g.group_root}</td><td><b>${g.support_count}</b></td>
    <td>${g.questions.map(q=>`#${q.question_id} [${q.match_id}] ${q.audience_id}：${q.text}（支持${q.supporter_count}）`).join('<br>')}</td>
    <td class="ok">在榜</td></tr>`).join('') ||
    '<tr><td colspan="4" style="color:#94a3b8">暂无可上榜同题组（无候问或均已问）</td></tr>';
  document.getElementById('qall').textContent = JSON.stringify(
    {links: all.links, hidden_group_count: b.hidden_group_count, questions: all.questions},
    null, 2);
}
async function act(url, method){
  const r = await fetch(url,{method});
  const j = await r.json().catch(()=>null);
  alert(r.ok ? ('操作成功：'+url) : ('被退回/冲突：'+JSON.stringify(j?.error??j)));
  await load();
}
load();
</script>
</body></html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index():
    return HTMLResponse(_INDEX_HTML)


# 便于 ``python -m app.main`` 直接启动
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
