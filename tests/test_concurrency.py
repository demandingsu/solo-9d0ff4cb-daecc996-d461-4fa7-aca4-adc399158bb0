"""登记与换队并发提交：真线程 + 同一 SQLite 文件，验证按入账状态线性化。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import qna, seed, service
from app.models import QuestionIn, QuestionLinkIn, RegisterIn, SupportIn


def _m1_register_payload() -> RegisterIn:
    # 规范赛程中 m1 的初始画面（与 seed.CANONICAL_SETUP 一致）
    return RegisterIn(
        match_id="m1",
        home_team_id="t_qf",
        away_team_id="t_my",
        home_short="清风",
        away_short="明月",
    )


def _race_once(db_path: str, round_no: int) -> dict:
    service.setup_competition(seed.canonical_setup(), db_path=db_path)
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def do_register():
        barrier.wait(timeout=10)
        try:
            res = service.register_match(_m1_register_payload(), db_path=db_path)
            outcomes["register"] = {"ok": True, "idempotent": res.get("idempotent", False),
                                    "seq": res.get("event_seq")}
        except service.ApiError as e:
            outcomes["register"] = {"ok": False, "code": e.code, "status": e.status_code}

    def do_swap():
        barrier.wait(timeout=10)
        try:
            res = service.apply_swap(seed.race_swap(), db_path=db_path)
            outcomes["swap"] = {"ok": True, "renamed": res["renamed_count"],
                                "seq": res.get("event_seq")}
        except service.ApiError as e:
            outcomes["swap"] = {"ok": False, "code": e.code, "status": e.status_code}

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_r = pool.submit(do_register)
        fut_s = pool.submit(do_swap)
        fut_r.result(timeout=60)
        fut_s.result(timeout=60)

    state = service.get_state(db_path=db_path)
    m1 = next(m for m in state["matches"] if m["match_id"] == "m1")
    events = service.list_events(limit=50, db_path=db_path)
    return {"round": round_no, "outcomes": outcomes, "m1": m1,
            "locked": sorted(t["team_id"] for t in state["teams"] if t["locked"]),
            "events": events}


def test_register_and_swap_race_is_linearizable(db_path):
    results = [_race_once(db_path, i) for i in range(10)]

    register_wins = swap_wins = 0
    for r in results:
        reg = r["outcomes"]["register"]
        swp = r["outcomes"]["swap"]
        # 每次赛跑必须恰好一个写操作成功、另一个被明确拒绝
        assert reg["ok"] != swp["ok"], f"round {r['round']}: {r['outcomes']}"

        if reg["ok"]:
            register_wins += 1
            # 登记先入账：m1 保持原对阵且已上屏，qf/my 被锁；换队因目标已上屏被退回
            assert r["m1"]["registered"] is True
            assert (r["m1"]["home_team_id"], r["m1"]["away_team_id"]) == ("t_qf", "t_my")
            assert set(r["locked"]) == {"t_qf", "t_my"}
            assert swp["ok"] is False and swp["code"] == "SWAP_TARGET_SCREENED"
            # 入账留痕：register 成功事件 + swap_rejected(SCREENED)
            assert any(e["type"] == "register" for e in r["events"])
            assert any(e["type"] == "swap_rejected" and
                       e["result"]["code"] == "SWAP_TARGET_SCREENED" for e in r["events"])
        else:
            swap_wins += 1
            # 换队先入账：m1 已换成 qf/bh 且未上屏；旧画面登记按新状态核验被拒
            assert r["m1"]["registered"] is False
            assert (r["m1"]["home_team_id"], r["m1"]["away_team_id"]) == ("t_qf", "t_bh")
            assert r["locked"] == []
            assert reg["ok"] is False and reg["code"] == "REGISTRATION_MISMATCH"
            # 入账留痕：swap 成功事件（登记核验失败不落事件、状态不变）
            assert any(e["type"] == "swap" for e in r["events"])

    # 10 轮并发下两种入账顺序都应出现（调度 + 写锁等待）；
    # 即使极端调度只出现单一顺序，上面的逐轮线性化不变量仍然成立。
    assert register_wins + swap_wins == 10
    print(f"\n[race] register-first={register_wins}, swap-first={swap_wins}")
    # 强校验：本轮调度环境下两种顺序至少各出现一次（若环境极端偏斜可放宽）
    assert register_wins >= 1 and swap_wins >= 1, "并发赛跑未覆盖两种入账顺序"


def test_concurrent_registrations_same_match_are_idempotent_or_conflict(db_path):
    service.setup_competition(seed.canonical_setup(), db_path=db_path)
    payload = _m1_register_payload()
    barrier = threading.Barrier(4)
    results = []
    lock = threading.Lock()

    def one():
        barrier.wait(timeout=10)
        try:
            res = service.register_match(payload, db_path=db_path)
            with lock:
                results.append(("ok", res.get("idempotent", False)))
        except service.ApiError as e:
            with lock:
                results.append(("err", e.code))

    threads = [threading.Thread(target=one) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    oks = [r for r in results if r[0] == "ok"]
    assert len(oks) == 4  # 首个登记 + 其余幂等
    state = service.get_state(db_path=db_path)
    m1 = next(m for m in state["matches"] if m["match_id"] == "m1")
    assert m1["registered"] is True
    assert sorted(t["team_id"] for t in state["teams"] if t["locked"]) == ["t_my", "t_qf"]


# --------------------------------------------------------------------------- #
# 候问：支持 / 同题关系 / 取题并发，按入账时的分组与已问记录线性化
# --------------------------------------------------------------------------- #

def _screened_with_questions(db_path: str, n: int = 3) -> list[int]:
    service.setup_competition(seed.canonical_setup(), db_path=db_path)
    table = service.get_state(db_path=db_path)
    m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
    service.register_match(
        {"match_id": "m1", "home_team_id": m1["home_team_id"], "away_team_id": m1["away_team_id"],
         "home_short": m1["home_short"], "away_short": m1["away_short"]}, db_path=db_path)
    ids = []
    for i in range(n):
        res = qna.submit_question(
            QuestionIn(match_id="m1", audience_id=f"asker{i}", text=f"问题{i}"),
            db_path=db_path)
        ids.append(res["question_id"])
    return ids


def test_concurrent_picks_same_question_only_one_succeeds(db_path):
    q1, _, _ = _screened_with_questions(db_path)
    barrier = threading.Barrier(6)
    results: list[tuple[str, object]] = []
    lock = threading.Lock()

    def one(idx: int):
        barrier.wait(timeout=15)
        try:
            res = qna.pick_question(q1, db_path=db_path)
            with lock:
                results.append(("ok", res.get("event_seq")))
        except qna.ApiError as e:
            with lock:
                results.append(("err", e.code))

    threads = [threading.Thread(target=one, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    oks = [r for r in results if r[0] == "ok"]
    errs = [r for r in results if r[0] == "err"]
    assert len(oks) == 1                       # 恰好一次取题入账
    assert len(errs) == 5
    assert {code for _, code in errs} == {"QUESTION_ALREADY_ASKED"}
    allq = qna.list_questions(db_path=db_path)["questions"]
    asked = [q for q in allq if q["asked"]]
    assert len(asked) == 1 and asked[0]["question_id"] == q1


def test_concurrent_support_link_and_pick_linearize_on_committed_group(db_path):
    # 8 轮：屏障并发三笔写——支持 q1 / 把 q1-q2 标同题 / 取题 q1。
    # 每笔都在 BEGIN IMMEDIATE 入账时按当时的分组、支持、已问记录判断，
    # 终态必须自洽，且两种关键入账顺序（取题先/关系先）都应被调度覆盖。
    tally = {"pick_before_link": 0, "link_before_pick": 0}
    for round_no in range(8):
        q1, q2, q3 = _screened_with_questions(db_path)
        barrier = threading.Barrier(3)
        box: dict[str, dict] = {}

        def do_pick():
            barrier.wait(timeout=15)
            try:
                qna.pick_question(q1, db_path=db_path)
                box["pick"] = {"ok": True}
            except qna.ApiError as e:
                box["pick"] = {"ok": False, "code": e.code}

        def do_support():
            barrier.wait(timeout=15)
            try:
                res = qna.support_question(q1, SupportIn(audience_id="voter1"),
                                           db_path=db_path)
                box["support"] = {"ok": True, "idempotent": res["idempotent"]}
            except qna.ApiError as e:
                box["support"] = {"ok": False, "code": e.code}

        def do_link():
            barrier.wait(timeout=15)
            try:
                res = qna.create_link(QuestionLinkIn(question_id_a=q1, question_id_b=q2),
                                      db_path=db_path)
                box["link"] = {"ok": True, "idempotent": res["idempotent"]}
            except qna.ApiError as e:
                box["link"] = {"ok": False, "code": e.code}

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(do_pick), pool.submit(do_support), pool.submit(do_link)]
            for f in futures:
                f.result(timeout=60)

        # 三笔写都应成功入账（取题永不因支持/关系而失败，关系也不禁止已问组）
        assert box["pick"]["ok"], box
        assert box["link"]["ok"], box
        assert box["support"]["ok"] and box["support"]["idempotent"] is False, box

        allq = {q["question_id"]: q for q in qna.list_questions(db_path=db_path)["questions"]}
        assert allq[q1]["asked"] is True
        assert allq[q1]["supporters"] == ["voter1"]  # 同观众组内只计一次
        # q1/q2 同组且组内有已问题 -> q2 再取必被整组退回；q3 独立在榜
        with pytest.raises(qna.ApiError) as ei:
            qna.pick_question(q2, db_path=db_path)
        assert ei.value.code == "QUESTION_GROUP_ALREADY_ASKED"
        board = qna.get_board(db_path=db_path)
        assert {g["group_root"] for g in board["groups"]} == {q3}

        # 用事件入账顺序判断本轮是“取题先于关系”还是反之
        events = service.list_events(limit=50, db_path=db_path)
        seq_pick = next(e["seq"] for e in events if e["type"] == "question_picked")
        seq_link = next(e["seq"] for e in events if e["type"] == "question_linked")
        if seq_pick < seq_link:
            tally["pick_before_link"] += 1
        else:
            tally["link_before_pick"] += 1

    print(f"\n[qna race] {tally}")
    assert sum(tally.values()) == 8
    # 强校验：8 轮屏障并发下两种入账顺序都出现（极端偏斜环境可放宽，仍有逐轮不变量兜底）
    assert tally["pick_before_link"] >= 1 and tally["link_before_pick"] >= 1, tally


def test_concurrent_link_and_pick_group_hides_or_blocks_consistently(db_path):
    # 并发：把 q1-q2 标同题 与 取题 q2。两种入账顺序下结局都须自洽。
    q1, q2, q3 = _screened_with_questions(db_path)
    barrier = threading.Barrier(2)
    box: dict[str, dict] = {}

    def do_link():
        barrier.wait(timeout=15)
        try:
            res = qna.create_link(QuestionLinkIn(question_id_a=q1, question_id_b=q2),
                                  db_path=db_path)
            box["link"] = {"ok": True, "idempotent": res["idempotent"]}
        except qna.ApiError as e:
            box["link"] = {"ok": False, "code": e.code}

    def do_pick():
        barrier.wait(timeout=15)
        try:
            qna.pick_question(q2, db_path=db_path)
            box["pick"] = {"ok": True}
        except qna.ApiError as e:
            box["pick"] = {"ok": False, "code": e.code}

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_link)
        f2 = pool.submit(do_pick)
        f1.result(timeout=60)
        f2.result(timeout=60)

    assert box["link"]["ok"] and box["pick"]["ok"], box
    allq = {q["question_id"]: q for q in qna.list_questions(db_path=db_path)["questions"]}
    assert allq[q2]["asked"] is True and allq[q1]["asked"] is False
    # 无论入账顺序：q1/q2 此刻同组且组内有已问题 -> q1 取题必被整组退回
    with pytest.raises(qna.ApiError) as ei:
        qna.pick_question(q1, db_path=db_path)
    assert ei.value.code == "QUESTION_GROUP_ALREADY_ASKED"
    board = qna.get_board(db_path=db_path)
    visible_roots = {g["group_root"] for g in board["groups"]}
    assert q1 not in visible_roots and q2 not in visible_roots
    assert q3 in visible_roots  # 未连通的 q3 不受影响


def test_concurrent_duplicate_supports_dedup_to_one(db_path):
    q1, _, _ = _screened_with_questions(db_path)
    barrier = threading.Barrier(8)
    errors: list[str] = []

    def one():
        barrier.wait(timeout=15)
        try:
            qna.support_question(q1, SupportIn(audience_id="same-voter"), db_path=db_path)
        except qna.ApiError as e:  # 唯一可能的意外是约束错误，不应发生
            errors.append(e.code)

    threads = [threading.Thread(target=one) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert errors == []
    q = next(q for q in qna.list_questions(db_path=db_path)["questions"]
             if q["question_id"] == q1)
    assert q["supporter_count"] == 1 and q["supporters"] == ["same-voter"]
