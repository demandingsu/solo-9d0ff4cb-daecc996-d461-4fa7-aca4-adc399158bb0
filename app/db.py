"""SQLite 持久化层。

每个业务请求开一个短连接；写事务统一以 ``BEGIN IMMEDIATE`` 开始，
让 SQLite 的写锁把“登记 / 换队”的并发提交线性化——
后入账的事务一定能看到先入账事务提交后的状态，即“按各自入账时的状态判断”。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    aliases     TEXT NOT NULL,          -- JSON 数组，1..3 个简称，按报名顺序
    alternate   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS matches (
    id               TEXT PRIMARY KEY,
    home_team_id     TEXT NOT NULL REFERENCES teams(id),
    away_team_id     TEXT NOT NULL REFERENCES teams(id),
    registered_at    TEXT,              -- 上屏登记时间（NULL = 未上屏）
    reg_home_short   TEXT,              -- 导播提交并核验通过的画面简称
    reg_away_short   TEXT,
    reg_payload      TEXT               -- 登记时完整提交 JSON（审计）
);

CREATE TABLE IF NOT EXISTS team_names (
    team_id     TEXT PRIMARY KEY REFERENCES teams(id),
    short       TEXT NOT NULL,          -- 现用队名表中该队的唯一简称
    locked      INTEGER NOT NULL DEFAULT 0,  -- 上屏登记后锁定为 1
    locked_at   TEXT
);

CREATE TABLE IF NOT EXISTS events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,  -- 入账序号，单调递增
    type        TEXT NOT NULL,          -- setup / register / swap / swap_rejected / seed / reset
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    payload     TEXT NOT NULL,          -- 提交内容 JSON
    result      TEXT                    -- 入账结果 JSON
);

CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);

-- 候问（观众向已上屏场次提交的问题）。id 由 SQLite AUTOINCREMENT 单调分配，
-- 赛程重置 / 重新受理时整表清空（不重置 sqlite_sequence），旧编号此后查无此题。
CREATE TABLE IF NOT EXISTS questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id    TEXT NOT NULL,
    audience_id TEXT NOT NULL,
    text        TEXT NOT NULL,
    asked_at    TEXT,                       -- 主持人取题成功时间（NULL = 未问）
    asked_seq   INTEGER,                    -- 取题入账事件 seq（审计）
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 支持记录：同一观众对同一原题至多一条（同题组内去重在应用层按连通分量判断）
CREATE TABLE IF NOT EXISTS question_supports (
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    audience_id TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (question_id, audience_id)
);

-- 同题关系（无向边，规范化为 low_id < high_id，去重）
CREATE TABLE IF NOT EXISTS question_links (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    low_id      INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    high_id     INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (low_id, high_id)
);

CREATE INDEX IF NOT EXISTS idx_questions_match ON questions(match_id);
CREATE INDEX IF NOT EXISTS idx_supports_audience ON question_supports(audience_id);
CREATE INDEX IF NOT EXISTS idx_links_low ON question_links(low_id);
CREATE INDEX IF NOT EXISTS idx_links_high ON question_links(high_id);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        path,
        timeout=30.0,
        isolation_level=None,  # 自动提交；事务由我们显式 BEGIN IMMEDIATE / COMMIT
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection | None = None, db_path: str | None = None) -> None:
    own = conn is None
    conn = conn or connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        if own:
            conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """立即获取写锁的事务上下文；异常回滚，正常提交（入账）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


@contextmanager
def read_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """只读快照事务：榜单等多表读取取自同一份已入账状态，读期间不被写者撕裂。"""
    conn.execute("BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
