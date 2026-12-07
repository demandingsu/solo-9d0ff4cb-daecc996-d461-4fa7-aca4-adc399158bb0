"""候问业务事务层：提交候问、观众支持、导播同题关系（含撤销）、候问榜、主持人取题。

并发模型与队名表一致：每个写请求一个 SQLite 连接，事务以 ``BEGIN IMMEDIATE``
开始，立即取写锁把“支持 / 改同题关系 / 取题”等并发提交线性化；每个事务在
入账时读到的都是此前已提交的分组、支持与已问记录，并以此为准做判断。
榜单在单个只读快照事务内读取同一份已入账状态。

同题关系是无向边（``question_links`` 存规范化 low/high），能沿边连起来的
原题构成一个同题组（并查集 / 连通分量）；同一观众在一个组内只计一次支持。
组内任一题被主持人取走（已问），整组从榜单隐藏；撤销关系拆组后，
不含任何已问题的组重新上榜。
"""
from __future__ import annotations

from typing import Any

from . import db
from .models import QuestionIn, QuestionLinkIn, SupportIn
from .service import ApiError, _json_dumps, _now


# --------------------------------------------------------------------------- #
# 只读装配：题目、支持、同题边、并查集分组
# --------------------------------------------------------------------------- #

def _load_questions(conn) -> dict[int, Any]:
    return {r["id"]: r for r in conn.execute("SELECT * FROM questions ORDER BY id")}


def _load_supports(conn) -> dict[int, set[str]]:
    supports: dict[int, set[str]] = {}
    for r in conn.execute("SELECT question_id, audience_id FROM question_supports"):
        supports.setdefault(r["question_id"], set()).add(r["audience_id"])
    return supports


def _load_links(conn) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT id, low_id, high_id, created_at FROM question_links ORDER BY id")]


def _components(question_ids: list[int], links: list[dict[str, Any]]) -> dict[int, int]:
    """并查集：返回 question_id -> 组根（组内最小题目编号）。"""
    parent = {qid: qid for qid in question_ids}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            # 以小编号为根，保证组标识稳定可读
            if ra > rb:
                ra, rb = rb, ra
            parent[rb] = ra

    for e in links:
        if e["low_id"] in parent and e["high_id"] in parent:
            union(e["low_id"], e["high_id"])
    return {qid: find(qid) for qid in question_ids}


def _group_members(comp: dict[int, int]) -> dict[int, list[int]]:
    groups: dict[int, list[int]] = {}
    for qid, root in comp.items():
        groups.setdefault(root, []).append(qid)
    for root in groups:
        groups[root].sort()
    return groups


def _board_view(conn) -> dict[str, Any]:
    """在调用者给定的事务内装配候问榜视图（同一份已入账状态）。"""
    questions = _load_questions(conn)
    supports = _load_supports(conn)
    links = _load_links(conn)
    comp = _components(list(questions), links)
    members_by_root = _group_members(comp)

    groups_out: list[dict[str, Any]] = []
    hidden_count = 0
    for root, members in members_by_root.items():
        asked = [qid for qid in members if questions[qid]["asked_at"] is not None]
        # 同一观众在组内只计一次：合并组内各题的支持观众集合
        audience_set: set[str] = set()
        per_question = []
        for qid in members:
            q_supporters = sorted(supports.get(qid, set()))
            audience_set.update(q_supporters)
            row = questions[qid]
            per_question.append({
                "question_id": qid,
                "match_id": row["match_id"],
                "audience_id": row["audience_id"],
                "text": row["text"],
                "supporter_count": len(q_supporters),
                "supporters": q_supporters,
                "asked": row["asked_at"] is not None,
                "asked_at": row["asked_at"],
                "created_at": row["created_at"],
            })
        group = {
            "group_root": root,
            "support_count": len(audience_set),
            "supporters": sorted(audience_set),
            "question_count": len(members),
            "any_asked": bool(asked),
            "asked_question_ids": sorted(asked),
            "questions": per_question,
        }
        if asked:
            hidden_count += 1
        else:
            groups_out.append(group)

    # 支持人数从高到低；并列取组内最小原题编号（即组根）升序，保证榜单确定
    groups_out.sort(key=lambda g: (-g["support_count"], g["group_root"]))
    return {
        "groups": groups_out,
        "hidden_group_count": hidden_count,
        "total_question_count": len(questions),
        "visible_group_count": len(groups_out),
    }


def get_board(db_path: str | None = None) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.read_tx(conn) as c:
            view = _board_view(c)
            view["links"] = _load_links(c)
            return view
    finally:
        conn.close()


def list_questions(db_path: str | None = None) -> dict[str, Any]:
    """导播视角：全部原题（含已问/已隐藏组）与同题边，便于核对撤销。"""
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.read_tx(conn) as c:
            questions = _load_questions(c)
            supports = _load_supports(c)
            links = _load_links(c)
            comp = _components(list(questions), links)
            items = []
            for qid, row in questions.items():
                q_supporters = sorted(supports.get(qid, set()))
                items.append({
                    "question_id": qid,
                    "group_root": comp[qid],
                    "match_id": row["match_id"],
                    "audience_id": row["audience_id"],
                    "text": row["text"],
                    "supporter_count": len(q_supporters),
                    "supporters": q_supporters,
                    "asked": row["asked_at"] is not None,
                    "asked_at": row["asked_at"],
                    "created_at": row["created_at"],
                })
            return {"questions": items, "links": links}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 写操作
# --------------------------------------------------------------------------- #

def submit_question(payload: QuestionIn | dict, db_path: str | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = QuestionIn.model_validate(payload)

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            mrow = c.execute(
                "SELECT id, registered_at FROM matches WHERE id=?", (payload.match_id,),
            ).fetchone()
            if mrow is None:
                raise ApiError(404, "MATCH_NOT_FOUND",
                               f"场次 {payload.match_id} 不存在，无法提交候问")
            if mrow["registered_at"] is None:
                raise ApiError(
                    409, "MATCH_NOT_SCREENED",
                    f"场次 {payload.match_id} 尚未上屏，候问只受理已上屏场次",
                    {"match_id": payload.match_id},
                )

            cur = c.execute(
                "INSERT INTO questions(match_id, audience_id, text) VALUES(?,?,?)",
                (payload.match_id, payload.audience_id, payload.text),
            )
            qid = int(cur.lastrowid)
            body = {"question_id": qid, "match_id": payload.match_id,
                    "audience_id": payload.audience_id, "text": payload.text}
            c.execute(
                "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                ("question_submitted", _json_dumps(payload.model_dump()),
                 _json_dumps({"question_id": qid})),
            )
            return {"ok": True, **body, "board": _board_view(c)}
    finally:
        conn.close()


def support_question(question_id: int, payload: SupportIn | dict,
                     db_path: str | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = SupportIn.model_validate(payload)

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            qrow = c.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
            if qrow is None:
                raise ApiError(404, "QUESTION_NOT_FOUND",
                               f"候问 {question_id} 不存在（重开/清空赛程后旧编号已失效）",
                               {"question_id": question_id})

            links = _load_links(c)
            comp = _components([r["id"] for r in c.execute("SELECT id FROM questions")], links)
            root = comp[question_id]
            group_members = [q for q, r in comp.items() if r == root]

            # 同一观众在同题组内只计一次：查组内任意题是否已被该观众支持
            placeholders = ",".join("?" for _ in group_members)
            already = c.execute(
                f"SELECT question_id FROM question_supports "
                f"WHERE audience_id=? AND question_id IN ({placeholders})",
                (payload.audience_id, *group_members),
            ).fetchone()
            if already is not None:
                # 幂等：已支持过本组，不重复计数，状态不变
                return {
                    "ok": True, "idempotent": True,
                    "question_id": question_id, "group_root": root,
                    "audience_id": payload.audience_id,
                    "already_supported_question_id": already["question_id"],
                    "board": _board_view(c),
                }

            c.execute(
                "INSERT INTO question_supports(question_id, audience_id) VALUES(?,?)",
                (question_id, payload.audience_id),
            )
            c.execute(
                "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                ("question_supported",
                 _json_dumps({"question_id": question_id, "audience_id": payload.audience_id}),
                 _json_dumps({"group_root": root})),
            )
            board = _board_view(c)
            # 榜单不含已下榜组：组内有题已问时取到 None
            group_view = next((g for g in board["groups"] if g["group_root"] == root), None)
            return {
                "ok": True, "idempotent": False,
                "question_id": question_id, "group_root": root,
                "audience_id": payload.audience_id,
                "group_support_count": (group_view or {}).get("support_count"),
                "board": board,
            }
    finally:
        conn.close()


def create_link(payload: QuestionLinkIn | dict, db_path: str | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        payload = QuestionLinkIn.model_validate(payload)
    a, b = payload.question_id_a, payload.question_id_b
    if a == b:
        raise ApiError(400, "SELF_LINK", "不能把一道题与自身标为同题",
                       {"question_id": a})
    low, high = sorted((a, b))

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            ids = {r["id"] for r in c.execute("SELECT id FROM questions")}
            missing = [q for q in (a, b) if q not in ids]
            if missing:
                raise ApiError(404, "QUESTION_NOT_FOUND",
                               "同题关系中的候问不存在（重开/清空赛程后旧编号已失效）",
                               {"missing_question_ids": missing})

            existing = c.execute(
                "SELECT id FROM question_links WHERE low_id=? AND high_id=?", (low, high),
            ).fetchone()
            if existing is not None:
                # 幂等：关系已存在，直接回当前榜单，不重复建边
                return {"ok": True, "idempotent": True, "link_id": existing["id"],
                        "low_id": low, "high_id": high, "board": _board_view(c)}

            cur = c.execute(
                "INSERT INTO question_links(low_id, high_id) VALUES(?,?)", (low, high),
            )
            link_id = int(cur.lastrowid)
            c.execute(
                "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                ("question_linked",
                 _json_dumps({"question_id_a": a, "question_id_b": b}),
                 _json_dumps({"link_id": link_id, "low_id": low, "high_id": high})),
            )
            return {"ok": True, "idempotent": False, "link_id": link_id,
                    "low_id": low, "high_id": high, "board": _board_view(c)}
    finally:
        conn.close()


def undo_link(link_id: int, db_path: str | None = None) -> dict[str, Any]:
    """撤销一条同题关系（标错时回退）；拆组后无已问题的组恢复上榜。"""
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            row = c.execute(
                "SELECT * FROM question_links WHERE id=?", (link_id,),
            ).fetchone()
            if row is None:
                raise ApiError(404, "LINK_NOT_FOUND",
                               f"同题关系 {link_id} 不存在或已撤销",
                               {"link_id": link_id})
            c.execute("DELETE FROM question_links WHERE id=?", (link_id,))
            c.execute(
                "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                ("question_link_undone",
                 _json_dumps({"link_id": link_id}),
                 _json_dumps({"low_id": row["low_id"], "high_id": row["high_id"]})),
            )
            return {"ok": True, "link_id": link_id,
                    "low_id": row["low_id"], "high_id": row["high_id"],
                    "board": _board_view(c)}
    finally:
        conn.close()


def pick_question(question_id: int, db_path: str | None = None) -> dict[str, Any]:
    """主持人按原题编号取题：以入账时的分组与已问记录为准，成功即记为已问。"""
    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        with db.write_tx(conn) as c:
            qrow = c.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
            if qrow is None:
                raise ApiError(404, "QUESTION_NOT_FOUND",
                               f"候问 {question_id} 不存在（重开/清空赛程后旧编号已失效）",
                               {"question_id": question_id})

            if qrow["asked_at"] is not None:
                # 同事务留痕后提交（与 swap_rejected 同一手法）
                c.execute(
                    "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                    ("question_pick_rejected",
                     _json_dumps({"question_id": question_id}),
                     _json_dumps({"code": "QUESTION_ALREADY_ASKED",
                                  "asked_at": qrow["asked_at"]})),
                )
                c.execute("COMMIT")
                raise ApiError(409, "QUESTION_ALREADY_ASKED",
                               f"候问 {question_id} 已问过，不能重复取题",
                               {"question_id": question_id, "asked_at": qrow["asked_at"]})

            links = _load_links(c)
            comp = _components([r["id"] for r in c.execute("SELECT id FROM questions")], links)
            root = comp[question_id]
            group_members = [q for q, r in comp.items() if r == root]
            placeholders = ",".join("?" for _ in group_members)
            asked_in_group = c.execute(
                f"SELECT id, asked_at FROM questions "
                f"WHERE asked_at IS NOT NULL AND id IN ({placeholders})",
                (*group_members,),
            ).fetchall()
            if asked_in_group:
                asked_ids = [r["id"] for r in asked_in_group]
                c.execute(
                    "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                    ("question_pick_rejected",
                     _json_dumps({"question_id": question_id}),
                     _json_dumps({"code": "QUESTION_GROUP_ALREADY_ASKED",
                                  "group_root": root, "asked_question_ids": asked_ids})),
                )
                c.execute("COMMIT")
                raise ApiError(
                    409, "QUESTION_GROUP_ALREADY_ASKED",
                    f"候问 {question_id} 所在同题组已有题被取走（{asked_ids}），整组已下榜，取题退回",
                    {"question_id": question_id, "group_root": root,
                     "asked_question_ids": asked_ids},
                )

            ts = _now()
            ev_cur = c.execute(
                "INSERT INTO events(type, payload, result) VALUES(?,?,?)",
                ("question_picked", _json_dumps({"question_id": question_id}),
                 _json_dumps({"group_root": root, "asked_at": ts})),
            )
            seq = int(ev_cur.lastrowid)
            c.execute(
                "UPDATE questions SET asked_at=?, asked_seq=? WHERE id=?",
                (ts, seq, question_id),
            )
            return {"ok": True, "question_id": question_id, "group_root": root,
                    "asked_at": ts, "event_seq": seq, "board": _board_view(c)}
    finally:
        conn.close()
