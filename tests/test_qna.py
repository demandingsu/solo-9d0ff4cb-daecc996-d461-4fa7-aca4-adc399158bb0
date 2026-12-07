"""候问 API 端到端测试（TestClient + 每用例独立 SQLite）。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import qna, seed, service  # noqa: E402
from app.models import QuestionIn, QuestionLinkIn, SupportIn  # noqa: E402


def _screen_m1(client) -> dict:
    client.post("/api/demo/seed")
    table = client.get("/api/table").json()
    m = next(m for m in table["matches"] if m["match_id"] == "m1")
    payload = {"match_id": "m1", "home_team_id": m["home_team_id"],
               "away_team_id": m["away_team_id"],
               "home_short": m["home_short"], "away_short": m["away_short"]}
    assert client.post("/api/register", json=payload).status_code == 200
    return payload


def _ask(client, match_id: str, audience_id: str, text: str) -> int:
    r = client.post("/api/questions",
                    json={"match_id": match_id, "audience_id": audience_id, "text": text})
    assert r.status_code == 200, r.text
    return r.json()["question_id"]


def _board(client) -> dict:
    return client.get("/api/questions/board").json()


def _roots(board: dict) -> list[int]:
    return [g["group_root"] for g in board["groups"]]


def _group(board: dict, root: int) -> dict:
    return next(g for g in board["groups"] if g["group_root"] == root)


# --------------------------------------------------------------------------- #

def test_submit_requires_screened_match(client):
    client.post("/api/demo/seed")  # 无任何已上屏场
    r = client.post("/api/questions",
                    json={"match_id": "m1", "audience_id": "a1", "text": "为什么？"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "MATCH_NOT_SCREENED"

    r = client.post("/api/questions",
                    json={"match_id": "nope", "audience_id": "a1", "text": "为什么？"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "MATCH_NOT_FOUND"

    # 空文本 / 纯空白被 Pydantic 拒绝
    r = client.post("/api/questions",
                    json={"match_id": "m1", "audience_id": "a1", "text": "   "})
    assert r.status_code == 422
    assert _board(client)["total_question_count"] == 0


def test_submit_and_board_singleton_groups(client):
    _screen_m1(client)
    q1 = _ask(client, "m1", "a1", "问题一")
    q2 = _ask(client, "m1", "a2", "问题二")
    assert q2 == q1 + 1  # 编号单调
    board = _board(client)
    assert _roots(board) == sorted([q1, q2])
    assert board["visible_group_count"] == 2 and board["hidden_group_count"] == 0
    g = _group(board, q1)
    assert g["support_count"] == 0 and g["questions"][0]["text"] == "问题一"


def test_support_dedup_and_idempotent(client):
    _screen_m1(client)
    q1 = _ask(client, "m1", "a1", "问题一")
    q2 = _ask(client, "m1", "a2", "变体")

    for aud in ("a1", "a2"):
        r = client.post(f"/api/questions/{q1}/supports", json={"audience_id": aud})
        assert r.status_code == 200 and r.json()["idempotent"] is False
    # 同一观众对同一原题重复支持 -> 幂等，不增加计数
    r = client.post(f"/api/questions/{q1}/supports", json={"audience_id": "a1"})
    assert r.status_code == 200 and r.json()["idempotent"] is True
    board = _board(client)
    assert _group(board, q1)["support_count"] == 2

    # 标同题后，a1 再支持组内另一题 -> 组内只计一次，幂等且不新增
    lk = client.post("/api/questions/links",
                     json={"question_id_a": q1, "question_id_b": q2})
    assert lk.status_code == 200
    r = client.post(f"/api/questions/{q2}/supports", json={"audience_id": "a1"})
    assert r.status_code == 200
    body = r.json()
    assert body["idempotent"] is True and body["already_supported_question_id"] == q1
    board = _board(client)
    g = _group(board, q1)  # 组根为最小编号 q1
    assert g["question_count"] == 2 and g["support_count"] == 2
    # a3 支持 q2 -> 组支持人数升到 3
    client.post(f"/api/questions/{q2}/supports", json={"audience_id": "a3"})
    assert _group(_board(client), q1)["support_count"] == 3


def test_link_validation_and_transitive_grouping(client):
    _screen_m1(client)
    q1 = _ask(client, "m1", "a1", "一")
    q2 = _ask(client, "m1", "a2", "二")
    q3 = _ask(client, "m1", "a3", "三")

    r = client.post("/api/questions/links", json={"question_id_a": q1, "question_id_b": q1})
    assert r.status_code == 400 and r.json()["error"]["code"] == "SELF_LINK"
    r = client.post("/api/questions/links", json={"question_id_a": q1, "question_id_b": 9999})
    assert r.status_code == 404 and r.json()["error"]["code"] == "QUESTION_NOT_FOUND"

    # q1-q2 与 q2-q3 两条边：三题经同题关系连成一组（传递闭包）
    client.post("/api/questions/links", json={"question_id_a": q1, "question_id_b": q2})
    client.post("/api/questions/links", json={"question_id_a": q3, "question_id_b": q2})
    board = _board(client)
    assert _roots(board) == [q1]
    assert _group(board, q1)["question_count"] == 3

    # 重复提交同一关系（顺序相反）-> 幂等，不产生第二条边
    r = client.post("/api/questions/links", json={"question_id_a": q2, "question_id_b": q1})
    assert r.status_code == 200 and r.json()["idempotent"] is True
    assert len(client.get("/api/questions").json()["links"]) == 2


def test_board_ordering_by_support_desc_then_root_asc(client):
    _screen_m1(client)
    q1 = _ask(client, "m1", "a1", "一")
    q2 = _ask(client, "m1", "a2", "二")
    q3 = _ask(client, "m1", "a3", "三")
    q4 = _ask(client, "m1", "a4", "四")
    # q3/q4 同组，2 人支持；q1 单人支持；q2 无人支持
    client.post("/api/questions/links", json={"question_id_a": q3, "question_id_b": q4})
    client.post(f"/api/questions/{q3}/supports", json={"audience_id": "x"})
    client.post(f"/api/questions/{q4}/supports", json={"audience_id": "y"})
    client.post(f"/api/questions/{q1}/supports", json={"audience_id": "z"})
    board = _board(client)
    ordered = [(g["group_root"], g["support_count"]) for g in board["groups"]]
    assert ordered == [(q3, 2), (q1, 1), (q2, 0)]


def test_pick_marks_asked_and_hides_whole_group(client):
    _screen_m1(client)
    q1 = _ask(client, "m1", "a1", "一")
    q2 = _ask(client, "m1", "a2", "二")
    q3 = _ask(client, "m1", "a3", "三")
    client.post("/api/questions/links", json={"question_id_a": q1, "question_id_b": q2})

    r = client.post(f"/api/questions/{q1}/pick")
    assert r.status_code == 200 and r.json()["asked_at"]
    # 组（q1,q2）整体下榜，q3 仍在
    board = _board(client)
    assert _roots(board) == [q3]
    assert board["hidden_group_count"] == 1

    # 直接取同组另一题也被退回（组里已有题问过）
    r = client.post(f"/api/questions/{q2}/pick")
    assert r.status_code == 409 and r.json()["error"]["code"] == "QUESTION_GROUP_ALREADY_ASKED"
    # 原题重复取 -> 已问冲突
    r = client.post(f"/api/questions/{q1}/pick")
    assert r.status_code == 409 and r.json()["error"]["code"] == "QUESTION_ALREADY_ASKED"
    # 退回留痕
    ev = client.get("/api/events").json()["events"]
    assert any(e["type"] == "question_pick_rejected" for e in ev)
    assert any(e["type"] == "question_picked" for e in ev)

    # 全量查询仍可见已问题与组根
    allq = client.get("/api/questions").json()["questions"]
    asked = next(q for q in allq if q["question_id"] == q1)
    assert asked["asked"] is True and asked["group_root"] == q1


def test_undo_link_splits_group_and_restores_board(client):
    _screen_m1(client)
    q1 = _ask(client, "m1", "a1", "一")
    q2 = _ask(client, "m1", "a2", "二")
    q3 = _ask(client, "m1", "a3", "三")
    lk12 = client.post("/api/questions/links",
                       json={"question_id_a": q1, "question_id_b": q2}).json()["link_id"]
    client.post("/api/questions/links", json={"question_id_a": q2, "question_id_b": q3})
    # 取 q3：三题整组下榜
    assert client.post(f"/api/questions/{q3}/pick").status_code == 200
    assert _roots(_board(client)) == []

    # 撤销 q2-q3 边：{q3} 已问仍隐藏；{q1,q2} 没有题问过，恢复上榜
    edge23 = next(e for e in client.get("/api/questions").json()["links"]
                  if {e["low_id"], e["high_id"]} == {q2, q3})["id"]
    r = client.delete(f"/api/questions/links/{edge23}")
    assert r.status_code == 200
    board = _board(client)
    assert _roots(board) == [q1] and _group(board, q1)["question_count"] == 2
    assert board["hidden_group_count"] == 1

    # 再撤销 q1-q2：两个单题组均无已问，全部恢复
    client.delete(f"/api/questions/links/{lk12}")
    board = _board(client)
    assert _roots(board) == [q1, q2] and board["hidden_group_count"] == 1

    # 重复撤销 / 不存在边 -> 404
    r = client.delete(f"/api/questions/links/{lk12}")
    assert r.status_code == 404 and r.json()["error"]["code"] == "LINK_NOT_FOUND"


def test_unknown_question_and_link_404(client):
    _screen_m1(client)
    r = client.post("/api/questions/4242/supports", json={"audience_id": "a1"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "QUESTION_NOT_FOUND"
    assert client.post("/api/questions/4242/pick").status_code == 404
    assert client.delete("/api/questions/links/4242").status_code == 404


def test_reset_and_reseed_invalidate_old_question_ids(client):
    _screen_m1(client)
    q1 = _ask(client, "m1", "a1", "旧问题")
    client.post(f"/api/questions/{q1}/supports", json={"audience_id": "a2"})

    # 清空赛程：旧编号失效
    assert client.post("/api/demo/reset").status_code == 200
    r = client.post(f"/api/questions/{q1}/supports", json={"audience_id": "a9"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "QUESTION_NOT_FOUND"
    assert _board(client)["total_question_count"] == 0

    # 重新播种 + 上屏后新问题编号不复用旧号（AUTOINCREMENT 单调）
    _screen_m1(client)
    q_new = _ask(client, "m1", "a1", "新问题")
    assert q_new > q1

    # 重新受理（setup）同样清空候问，旧号失效
    client.post("/api/setup", json=seed.canonical_setup())
    assert client.post(f"/api/questions/{q_new}/pick").status_code == 404


def test_service_level_undo_and_pick_direct(db_path):
    service.setup_competition(seed.canonical_setup(), db_path=db_path)
    table = service.get_state(db_path=db_path)
    m1 = next(m for m in table["matches"] if m["match_id"] == "m1")
    service.register_match({
        "match_id": "m1", "home_team_id": m1["home_team_id"], "away_team_id": m1["away_team_id"],
        "home_short": m1["home_short"], "away_short": m1["away_short"]}, db_path=db_path)

    q1 = qna.submit_question(QuestionIn(match_id="m1", audience_id="a1", text="一"),
                             db_path=db_path)["question_id"]
    q2 = qna.submit_question(QuestionIn(match_id="m1", audience_id="a2", text="二"),
                             db_path=db_path)["question_id"]
    link_id = qna.create_link(QuestionLinkIn(question_id_a=q1, question_id_b=q2),
                              db_path=db_path)["link_id"]
    qna.support_question(q1, SupportIn(audience_id="a1"), db_path=db_path)
    qna.support_question(q2, SupportIn(audience_id="a2"), db_path=db_path)
    board = qna.get_board(db_path=db_path)
    assert board["groups"][0]["support_count"] == 2

    # 撤销后拆成两个单题组，各自计数独立
    qna.undo_link(link_id, db_path=db_path)
    board = qna.get_board(db_path=db_path)
    assert {g["group_root"] for g in board["groups"]} == {q1, q2}
    assert all(g["support_count"] == 1 for g in board["groups"])
