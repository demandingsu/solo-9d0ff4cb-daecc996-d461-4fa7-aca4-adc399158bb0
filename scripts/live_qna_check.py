#!/usr/bin/env python3
"""候问功能端到端实测：启动真实 uvicorn（与 Dockerfile 同一启动命令），走 HTTP 实测：

* 已上屏场次才可提交候问，候问编号单调；
* 观众支持、同题组内同一观众只计一次、候问榜按支持人数排序；
* 导播标同题（含传递并组）、主持人取题整组下榜、组内再取被退回；
* 实测【撤销同题关系】拆组后无已问题的组恢复上榜；
* 实测【并发取题】多线程同时取同一题，恰好一次成功；以及支持/同题/取题三写并发；
* 清空赛程后旧问题编号失效。

用法：
    python scripts/live_qna_check.py
转录写入 docs/live_qna_transcript.txt。
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
DOCS.mkdir(exist_ok=True)
TRANSCRIPT = DOCS / "live_qna_transcript.txt"

_lines: list[str] = []
_failures: list[str] = []


def log(msg: str = "") -> None:
    print(msg, flush=True)
    _lines.append(str(msg))


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    log(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(f"{name}: {detail}")


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(db_path: Path, port: int) -> subprocess.Popen:
    log_path = DOCS / "uvicorn_qna_live.log"
    # 本机无系统级依赖时，依赖装在仓库 .pylibs（Docker 内则装在 site-packages，不影响）
    extra_lib = ROOT / ".pylibs"
    pythonpath = str(ROOT) + (f":{extra_lib}" if extra_lib.exists() else "")
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "DEBATE_DB": str(db_path),
        "AUTO_SEED": "0",
        "PYTHONPATH": pythonpath,
    }
    log_f = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 45
    last_err = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn 提前退出，见 {log_path}")
        try:
            if httpx.get(base + "/healthz", timeout=2).status_code == 200:
                return proc
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(0.4)
    raise RuntimeError(f"服务未就绪: {last_err}; 日志 {log_path}")


def stop_server(proc: subprocess.Popen | None) -> None:
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def show(title: str, obj) -> None:
    log(f"--- {title} ---")
    log(json.dumps(obj, ensure_ascii=False, indent=2)[:3000])


def run() -> int:
    work = Path(tempfile.mkdtemp(prefix="debate-qna-live-"))
    db_path = work / "live.db"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log("=" * 78)
    log("辩论赛候问服务 · 端到端实测（真实 uvicorn + HTTP）")
    log(f"项目根: {ROOT}  Python: {sys.executable}\nDB: {db_path}  Base: {base}")
    log("=" * 78)

    proc = start_server(db_path, port)
    try:
        with httpx.Client(base_url=base, timeout=30) as cli:
            log("\n[0] 健康检查与交互文档")
            r = cli.get("/healthz")
            check("healthz ok", r.status_code == 200 and r.json()["status"] == "ok")
            check("/docs 可访问", cli.get("/docs").status_code == 200)

            log("\n[1] 播种并上屏 m1（候问只受理已上屏场次）")
            check("seed 200", cli.post("/api/demo/seed", json={}).status_code == 200)
            table = cli.get("/api/table").json()
            m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
            reg = {"match_id": "m1", "home_team_id": m1["home_team_id"],
                   "away_team_id": m1["away_team_id"],
                   "home_short": m1["home_short"], "away_short": m1["away_short"]}
            check("m1 上屏登记", cli.post("/api/register", json=reg).status_code == 200)

            r = cli.post("/api/questions",
                         json={"match_id": "m2", "audience_id": "a0", "text": "未上屏场的问题"})
            check("未上屏场提交被拒 409 MATCH_NOT_SCREENED",
                  r.status_code == 409 and r.json()["error"]["code"] == "MATCH_NOT_SCREENED")

            log("\n[2] 观众提交三道候问（两道同义）")
            def ask(aud: str, text: str) -> int:
                rr = cli.post("/api/questions",
                              json={"match_id": "m1", "audience_id": aud, "text": text})
                assert rr.status_code == 200, rr.text
                return rr.json()["question_id"]

            q1 = ask("a1", "自由辩论时长能否延长？")
            q2 = ask("a2", "自由辩时间可以加长吗？")
            q3 = ask("a3", "评委打分标准是什么？")
            log(f"  原题编号: q1={q1}, q2={q2}, q3={q3}")
            check("编号单调递增", q2 == q1 + 1 and q3 == q2 + 1)

            log("\n[3] 观众支持与同题组去重")
            for aud in ("v1", "v2"):
                check(f"支持 q1({aud})", cli.post(
                    f"/api/questions/{q1}/supports", json={"audience_id": aud}).status_code == 200)
            # 标同题 q1~q2
            lk = cli.post("/api/questions/links",
                          json={"question_id_a": q2, "question_id_b": q1})
            link_id = lk.json()["link_id"]
            check("标同题 q1-q2 成功", lk.status_code == 200 and lk.json()["idempotent"] is False)
            # v1 改支持 q2：同组同一观众只计一次 -> 幂等回指 q1
            r = cli.post(f"/api/questions/{q2}/supports", json={"audience_id": "v1"})
            check("同组重复支持幂等且不计数",
                  r.status_code == 200 and r.json()["idempotent"] is True
                  and r.json()["already_supported_question_id"] == q1)
            check("v3 支持 q2 入账", cli.post(
                f"/api/questions/{q2}/supports", json={"audience_id": "v3"}).status_code == 200)
            check("v4 支持 q3", cli.post(
                f"/api/questions/{q3}/supports", json={"audience_id": "v4"}).status_code == 200)

            board = cli.get("/api/questions/board").json()
            show("候问榜（应：组q1=3人在前，组q3=1人在后）",
                 [(g["group_root"], g["support_count"], g["question_count"]) for g in board["groups"]])
            check("榜单按支持人数降序",
                  [(g["group_root"], g["support_count"]) for g in board["groups"]] ==
                  [(q1, 3), (q3, 1)])
            g1 = next(g for g in board["groups"] if g["group_root"] == q1)
            check("同题组含两道原题且观众去重为 3",
                  g1["question_count"] == 2 and g1["support_count"] == 3
                  and sorted(g1["supporters"]) == ["v1", "v2", "v3"])

            log("\n[4] 主持人取题：成功即已问，整组下榜，组内再取退回")
            r = cli.post(f"/api/questions/{q1}/pick")
            check("取 q1 成功并记已问", r.status_code == 200 and bool(r.json()["asked_at"]))
            board = cli.get("/api/questions/board").json()
            check("q1 组整组下榜，仅 q3 在榜",
                  [g["group_root"] for g in board["groups"]] == [q3]
                  and board["hidden_group_count"] == 1)
            r = cli.post(f"/api/questions/{q2}/pick")
            check("直接取同组 q2 被退回 409 QUESTION_GROUP_ALREADY_ASKED",
                  r.status_code == 409
                  and r.json()["error"]["code"] == "QUESTION_GROUP_ALREADY_ASKED")
            r = cli.post(f"/api/questions/{q1}/pick")
            check("重复取 q1 被退回 409 QUESTION_ALREADY_ASKED",
                  r.status_code == 409
                  and r.json()["error"]["code"] == "QUESTION_ALREADY_ASKED")

            log("\n[5] 实测撤销同题关系：拆组后没有题问过的组恢复上榜")
            r = cli.delete(f"/api/questions/links/{link_id}")
            check(f"撤销关系 link_id={link_id}", r.status_code == 200)
            board = cli.get("/api/questions/board").json()
            roots = [g["group_root"] for g in board["groups"]]
            show("撤销后榜单", [(g["group_root"], g["support_count"],
                                 g["question_count"], g["any_asked"]) for g in board["groups"]])
            check("q2 拆出后恢复上榜（q1 仍隐藏，q3 在榜）", roots == [q2, q3], str(roots))
            check("隐藏组只剩 q1 一个", board["hidden_group_count"] == 1)
            r = cli.post(f"/api/questions/{q2}/pick")
            check("拆组后 q2 可以正常取题", r.status_code == 200)
            r = cli.delete(f"/api/questions/links/{link_id}")
            check("重复撤销返回 404 LINK_NOT_FOUND",
                  r.status_code == 404 and r.json()["error"]["code"] == "LINK_NOT_FOUND")

            log("\n[6] 实测并发取题：6 线程屏障同时取同一道新题，恰好一次成功")
            q4 = ask("a4", "结辩可以看稿吗？")
            barrier = threading.Barrier(6)
            box: dict[str, list] = {"ok": [], "err": []}
            lock = threading.Lock()

            def concurrent_pick(idx: int) -> None:
                barrier.wait(timeout=15)
                with httpx.Client(base_url=base, timeout=30) as c:
                    rr = c.post(f"/api/questions/{q4}/pick")
                with lock:
                    if rr.status_code == 200:
                        box["ok"].append(idx)
                    else:
                        box["err"].append((idx, rr.json()["error"]["code"]))

            with ThreadPoolExecutor(max_workers=6) as pool:
                fs = [pool.submit(concurrent_pick, i) for i in range(6)]
                for f in fs:
                    f.result(timeout=60)
            log(f"  成功={box['ok']} 被拒={box['err']}")
            check("并发取题恰好 1 次成功", len(box["ok"]) == 1, json.dumps(box, ensure_ascii=False))
            check("其余 5 次均为 QUESTION_ALREADY_ASKED",
                  len(box["err"]) == 5 and all(code == "QUESTION_ALREADY_ASKED"
                                               for _, code in box["err"]))
            allq = cli.get("/api/questions").json()["questions"]
            asked_rows = [q for q in allq if q["asked"]]
            check("库内已问记录恰好 3 条（q1/q2/q4）",
                  sorted(q["question_id"] for q in asked_rows) == sorted([q1, q2, q4]))

            log("\n[7] 支持/同题/取题三写并发：两种入账顺序终态都自洽（3 轮）")
            for rnd in range(3):
                qa = ask("a5", f"轮{rnd}问题A")
                qb = ask("a6", f"轮{rnd}问题B")
                qc = ask("a7", f"轮{rnd}问题C")
                b3 = threading.Barrier(3)
                res3: dict[str, dict] = {}

                def p_support():
                    b3.wait(timeout=15)
                    with httpx.Client(base_url=base, timeout=30) as c:
                        rr = c.post(f"/api/questions/{qa}/supports", json={"audience_id": "vx"})
                    res3["support"] = {"status": rr.status_code}

                def p_link():
                    b3.wait(timeout=15)
                    with httpx.Client(base_url=base, timeout=30) as c:
                        rr = c.post("/api/questions/links",
                                    json={"question_id_a": qa, "question_id_b": qb})
                    res3["link"] = {"status": rr.status_code}

                def p_pick():
                    b3.wait(timeout=15)
                    with httpx.Client(base_url=base, timeout=30) as c:
                        rr = c.post(f"/api/questions/{qa}/pick")
                    res3["pick"] = {"status": rr.status_code,
                                    "code": rr.json().get("error", {}).get("code")}

                with ThreadPoolExecutor(max_workers=3) as pool:
                    ff = [pool.submit(p_support), pool.submit(p_link), pool.submit(p_pick)]
                    for f in ff:
                        f.result(timeout=60)
                log(f"  轮{rnd}: {res3}")
                check(f"轮{rnd} 三笔写全部成功入账",
                      all(v["status"] == 200 for v in res3.values()), json.dumps(res3))
                # qa/qb 同组且 qa 已问 -> qb 取题必被整组退回；qc 独立在榜
                rr = cli.post(f"/api/questions/{qb}/pick")
                check(f"轮{rnd} 同组 qb 再取被整组退回",
                      rr.status_code == 409
                      and rr.json()["error"]["code"] == "QUESTION_GROUP_ALREADY_ASKED")
                roots_now = [g["group_root"] for g in cli.get("/api/questions/board").json()["groups"]]
                check(f"轮{rnd} qa/qb 下榜且独立题 qc 在榜",
                      qa not in roots_now and qb not in roots_now and qc in roots_now,
                      str(roots_now))

            log("\n[8] 审计事件流（候问相关；须在清空之前检查）")
            ev = cli.get("/api/events", params={"limit": 500}).json()["events"]
            qna_types = {e["type"] for e in ev if e["type"].startswith("question")}
            log("  出现的事件类型: " + ", ".join(sorted(qna_types)))
            check("候问各写操作均有审计留痕",
                  {"question_submitted", "question_supported", "question_linked",
                   "question_link_undone", "question_picked",
                   "question_pick_rejected"}.issubset(qna_types))

            log("\n[9] 清空赛程后旧问题编号失效")
            check("reset 200", cli.post("/api/demo/reset").status_code == 200)
            r = cli.post(f"/api/questions/{q1}/supports", json={"audience_id": "v9"})
            check("旧编号支持被拒 404 QUESTION_NOT_FOUND",
                  r.status_code == 404 and r.json()["error"]["code"] == "QUESTION_NOT_FOUND")
            check("榜单已空", cli.get("/api/questions/board").json()["total_question_count"] == 0)

        log("\n" + "=" * 78)
        if _failures:
            log(f"实测完成：{len(_failures)} 项失败")
            for f in _failures:
                log("  FAIL " + f)
            rc = 1
        else:
            log("实测完成：全部断言通过")
            rc = 0
        log("=" * 78)
        TRANSCRIPT.write_text("\n".join(_lines) + "\n", encoding="utf-8")
        print(f"\n转录已写入 {TRANSCRIPT}", flush=True)
        return rc
    finally:
        stop_server(proc)


if __name__ == "__main__":
    raise SystemExit(run())
