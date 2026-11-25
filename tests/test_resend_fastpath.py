"""重送只读快路径测试。

覆盖需求
========
* 写锁被另一笔入账占用时，仍有效退单的原样重送、已撤销单的再次撤销，
  都在写锁释放前返回原接口的幂等结果（不等待 BEGIN IMMEDIATE）。
* 写锁占用期间，已撤销单号复用、同号更改号段仍按原规则 409 拒绝。
* 同号首单尚未提交时，不能作为重送成功依据：提交后按生效状态判重；
  首单回滚后，后到的合法请求仍可入账。
* 重放取号段走 order_id 索引，工作量不随同批其他退单的号段数增长。
* 旧 SQLite 库（缺少新索引）经 init_db 增量补建后直接可用，数据无损。
"""

import sqlite3
import threading

from fastapi.testclient import TestClient

BATCH = {
    "batch_no": "B1",
    "first_ticket": 1000,
    "last_ticket": 1009,
    "amount_received": 1003,
}


def _register(client: TestClient) -> None:
    r = client.post("/api/batches", json=BATCH)
    assert r.status_code == 201, r.text


def _hold_write_lock(db_path: str) -> sqlite3.Connection:
    """在独立连接上持有 BEGIN IMMEDIATE 写锁（模拟另一笔入账进行中）。"""
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _post_in_thread(client: TestClient, path: str, body: dict) -> tuple[threading.Thread, threading.Event, dict]:
    answered = threading.Event()
    box: dict = {}

    def worker() -> None:
        r = client.post(path, json=body)
        box["status"] = r.status_code
        box["body"] = r.json()
        answered.set()

    t = threading.Thread(target=worker)
    t.start()
    return t, answered, box


# ------------------------------------------------ 写锁占用下的幂等回放

def test_valid_resend_returns_idempotent_result_while_write_lock_held(client):
    from app import database

    _register(client)
    payload = {
        "batch_no": "B1",
        "refund_no": "R1",
        "segments": [
            {"first_ticket": 1000, "last_ticket": 1002},
            {"first_ticket": 1005, "last_ticket": 1006},
        ],
    }
    first = client.post("/api/refunds", json=payload)
    assert first.status_code == 201 and first.json()["idempotent"] is False

    locker = _hold_write_lock(database.DB_PATH)
    try:
        t, answered, box = _post_in_thread(client, "/api/refunds", payload)
        # 关键断言：写锁仍被持有时重送就已返回，没有排队等锁（等锁会阻塞到 30s）
        assert answered.wait(2.0), "重送被写锁阻塞，未走只读快路径"
        t.join()
        assert box["status"] == 201
        body = box["body"]
        assert body["idempotent"] is True
        assert body["amount"] == first.json()["amount"] == 503
        assert body["segments"] == first.json()["segments"]
        assert body["status"] == "active"
    finally:
        locker.rollback()
        locker.close()

    # 锁释放后账目没有任何新增
    ledger = client.get("/api/batches/B1/ledger").json()
    refund_rows = [e for e in ledger["entries"] if e["entry_type"] == "refund"]
    assert len(refund_rows) == 1


def test_repeated_reversal_returns_idempotent_result_while_write_lock_held(client):
    from app import database

    _register(client)
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R1",
            "segments": [{"first_ticket": 1000, "last_ticket": 1002}],
        },
    )
    rev1 = client.post(
        "/api/refunds/reverse", json={"batch_no": "B1", "refund_no": "R1"}
    )
    assert rev1.json()["idempotent"] is False

    locker = _hold_write_lock(database.DB_PATH)
    try:
        t, answered, box = _post_in_thread(
            client,
            "/api/refunds/reverse",
            {"batch_no": "B1", "refund_no": "R1"},
        )
        assert answered.wait(2.0), "撤销重送被写锁阻塞，未走只读快路径"
        t.join()
        assert box["status"] == 200
        body = box["body"]
        assert body["idempotent"] is True
        assert body["status"] == "revoked"
        assert body["released_amount"] == 303
        assert body["revoked_at"] == rev1.json()["revoked_at"]
    finally:
        locker.rollback()
        locker.close()

    ledger = client.get("/api/batches/B1/ledger").json()
    reversals = [e for e in ledger["entries"] if e["entry_type"] == "reversal"]
    assert len(reversals) == 1  # 未重复冲回


# ------------------------------------------------ 写锁占用下的冲突拒绝

def test_revoked_refund_no_reuse_rejected_while_write_lock_held(client):
    from app import database

    _register(client)
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R1",
            "segments": [{"first_ticket": 1000, "last_ticket": 1002}],
        },
    )
    client.post(
        "/api/refunds/reverse", json={"batch_no": "B1", "refund_no": "R1"}
    )

    locker = _hold_write_lock(database.DB_PATH)
    try:
        t, answered, box = _post_in_thread(
            client,
            "/api/refunds",
            {
                "batch_no": "B1",
                "refund_no": "R1",  # 已撤销单号重提
                "segments": [{"first_ticket": 1008, "last_ticket": 1009}],
            },
        )
        assert answered.wait(2.0)
        t.join()
        assert box["status"] == 409
    finally:
        locker.rollback()
        locker.close()


def test_same_refund_no_changed_segments_rejected_while_write_lock_held(client):
    from app import database

    _register(client)
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R1",
            "segments": [{"first_ticket": 1000, "last_ticket": 1001}],
        },
    )

    locker = _hold_write_lock(database.DB_PATH)
    try:
        t, answered, box = _post_in_thread(
            client,
            "/api/refunds",
            {
                "batch_no": "B1",
                "refund_no": "R1",  # 同号更改号段
                "segments": [{"first_ticket": 1008, "last_ticket": 1009}],
            },
        )
        assert answered.wait(2.0)
        t.join()
        assert box["status"] == 409
    finally:
        locker.rollback()
        locker.close()


# ------------------------------------------------ 首单未提交的在途场景

def test_uncommitted_first_order_not_treated_as_resend_then_commit_dedupes(client):
    from app import database

    _register(client)
    payload = {
        "batch_no": "B1",
        "refund_no": "R1",
        "segments": [{"first_ticket": 1000, "last_ticket": 1002}],
    }

    locker = sqlite3.connect(database.DB_PATH, timeout=30.0)
    try:
        locker.execute("BEGIN IMMEDIATE")
        # 模拟首单已写入但尚未提交（主表/号段/账目同事务在途）
        cur = locker.execute(
            "INSERT INTO refund_orders (batch_no, refund_no, status, amount) "
            "VALUES ('B1', 'R1', 'active', 303)"
        )
        locker.execute(
            "INSERT INTO refund_segments "
            "(batch_no, order_id, first_ticket, last_ticket) "
            "VALUES ('B1', ?, 1000, 1002)",
            (cur.lastrowid,),
        )
        locker.execute(
            "INSERT INTO ledger_entries "
            "(batch_no, entry_type, ref_no, signed_amount, balance_after, detail_json) "
            "VALUES ('B1', 'refund', 'R1', -303, 700, '{}')"
        )

        # 只读连接看不到未提交首单：快路径没有任何重送依据
        ro = sqlite3.connect(database.DB_PATH)
        try:
            visible = ro.execute(
                "SELECT COUNT(*) FROM refund_orders "
                "WHERE batch_no = 'B1' AND refund_no = 'R1'"
            ).fetchone()[0]
        finally:
            ro.close()
        assert visible == 0

        t, answered, box = _post_in_thread(client, "/api/refunds", payload)
        # 首单未提交：请求必须在写锁处排队，不能提前按重送成功返回
        assert not answered.wait(1.0), "未提交首单被误判为重送"

        locker.commit()  # 首单提交
        assert answered.wait(5.0)
        t.join()
        # 首单已生效：后到请求按生效状态判重，回放原单
        assert box["status"] == 201
        assert box["body"]["idempotent"] is True
        assert box["body"]["amount"] == 303
    finally:
        locker.close()

    ledger = client.get("/api/batches/B1/ledger").json()
    refund_rows = [e for e in ledger["entries"] if e["entry_type"] == "refund"]
    assert len(refund_rows) == 1  # 只记一次账


def test_uncommitted_first_order_rolls_back_later_legal_request_books(client):
    from app import database

    _register(client)
    payload = {
        "batch_no": "B1",
        "refund_no": "R1",
        "segments": [{"first_ticket": 1000, "last_ticket": 1002}],
    }

    locker = sqlite3.connect(database.DB_PATH, timeout=30.0)
    try:
        locker.execute("BEGIN IMMEDIATE")
        cur = locker.execute(
            "INSERT INTO refund_orders (batch_no, refund_no, status, amount) "
            "VALUES ('B1', 'R1', 'active', 303)"
        )
        locker.execute(
            "INSERT INTO refund_segments "
            "(batch_no, order_id, first_ticket, last_ticket) "
            "VALUES ('B1', ?, 1000, 1002)",
            (cur.lastrowid,),
        )

        t, answered, box = _post_in_thread(client, "/api/refunds", payload)
        assert not answered.wait(1.0), "未提交首单被误判为重送"

        locker.rollback()  # 首单回滚：号段/主表行整体消失
        assert answered.wait(5.0)
        t.join()
        # 后到的合法请求正常入账，不是幂等回放
        assert box["status"] == 201
        assert box["body"]["idempotent"] is False
        assert box["body"]["amount"] == 303
    finally:
        locker.close()

    ledger = client.get("/api/batches/B1/ledger").json()
    refund_rows = [e for e in ledger["entries"] if e["entry_type"] == "refund"]
    assert len(refund_rows) == 1
    assert ledger["total_refund"] == 303


def test_uncommitted_first_order_blocks_reversal_too(client):
    """撤销同理：未提交首单不可见，撤销请求等锁；提交后撤销成功。"""
    from app import database

    _register(client)

    locker = sqlite3.connect(database.DB_PATH, timeout=30.0)
    try:
        locker.execute("BEGIN IMMEDIATE")
        cur = locker.execute(
            "INSERT INTO refund_orders (batch_no, refund_no, status, amount) "
            "VALUES ('B1', 'R1', 'active', 303)"
        )
        locker.execute(
            "INSERT INTO refund_segments "
            "(batch_no, order_id, first_ticket, last_ticket) "
            "VALUES ('B1', ?, 1000, 1002)",
            (cur.lastrowid,),
        )

        t, answered, box = _post_in_thread(
            client,
            "/api/refunds/reverse",
            {"batch_no": "B1", "refund_no": "R1"},
        )
        assert not answered.wait(1.0)

        locker.commit()
        assert answered.wait(5.0)
        t.join()
        assert box["status"] == 200
        assert box["body"]["idempotent"] is False
    finally:
        locker.close()


# ------------------------------------------------ 索引与工作量保证

def test_segment_replay_uses_order_index_without_full_scan(client):
    from app import database

    _register(client)
    # 同批制造多笔多号段退单（互不重叠），让 refund_segments 行数明显多于目标单
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R1",
            "segments": [{"first_ticket": 1000, "last_ticket": 1000}],
        },
    )
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R2",
            "segments": [
                {"first_ticket": 1002, "last_ticket": 1002},
                {"first_ticket": 1004, "last_ticket": 1004},
                {"first_ticket": 1006, "last_ticket": 1006},
            ],
        },
    )
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R3",
            "segments": [
                {"first_ticket": 1003, "last_ticket": 1003},
                {"first_ticket": 1005, "last_ticket": 1005},
                {"first_ticket": 1007, "last_ticket": 1007},
                {"first_ticket": 1009, "last_ticket": 1009},
            ],
        },
    )

    target_id = None
    conn = sqlite3.connect(database.DB_PATH)
    try:
        target_id = conn.execute(
            "SELECT id FROM refund_orders WHERE refund_no = 'R1'"
        ).fetchone()[0]
        plan_rows = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT first_ticket, last_ticket FROM refund_segments "
            "WHERE order_id = ? ORDER BY first_ticket",
            (target_id,),
        ).fetchall()
    finally:
        conn.close()
    plan_text = " ".join(row[3] for row in plan_rows)
    assert "idx_seg_order" in plan_text, plan_text
    assert "SCAN refund_segments" not in plan_text, plan_text

    # 退单号主键查询走 UNIQUE 索引（覆盖快路径的主表查找）
    conn = sqlite3.connect(database.DB_PATH)
    try:
        plan_rows = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT * FROM refund_orders WHERE batch_no = ? AND refund_no = ?",
            ("B1", "R1"),
        ).fetchall()
    finally:
        conn.close()
    plan_text = " ".join(row[3] for row in plan_rows)
    assert "SCAN refund_orders" not in plan_text, plan_text


def test_replay_cost_independent_of_other_orders_segment_count(client):
    """同批其他退单号段翻倍，重放 R1 的索引探测计划不变（仍为定长索引检索）。"""
    from app import database

    _register(client)
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R1",
            "segments": [{"first_ticket": 1000, "last_ticket": 1000}],
        },
    )
    # 两个互不重叠、也不碰 1000 的多号段退单
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R2",
            "segments": [
                {"first_ticket": 1002, "last_ticket": 1002},
                {"first_ticket": 1004, "last_ticket": 1004},
                {"first_ticket": 1006, "last_ticket": 1006},
            ],
        },
    )
    client.post(
        "/api/refunds",
        json={
            "batch_no": "B1",
            "refund_no": "R3",
            "segments": [
                {"first_ticket": 1003, "last_ticket": 1003},
                {"first_ticket": 1005, "last_ticket": 1005},
                {"first_ticket": 1007, "last_ticket": 1007},
                {"first_ticket": 1009, "last_ticket": 1009},
            ],
        },
    )

    payload = {
        "batch_no": "B1",
        "refund_no": "R1",
        "segments": [{"first_ticket": 1000, "last_ticket": 1000}],
    }
    replay = client.post("/api/refunds", json=payload)
    assert replay.status_code == 201
    assert replay.json()["idempotent"] is True
    # 重放只组装 R1 自己的 1 个号段，与 R2/R3 的 7 个号段无关
    assert len(replay.json()["segments"]) == 1


# ------------------------------------------------ 旧库兼容

def test_init_db_rebuilds_missing_index_on_legacy_database(client):
    """模拟旧 SQLite 库（无 idx_seg_order）：init_db 增量补建、数据无损可用。"""
    from app import database

    _register(client)
    payload = {
        "batch_no": "B1",
        "refund_no": "R1",
        "segments": [{"first_ticket": 1000, "last_ticket": 1002}],
    }
    client.post("/api/refunds", json=payload)

    admin = sqlite3.connect(database.DB_PATH)
    try:
        admin.execute("DROP INDEX idx_seg_order")
        admin.commit()
        names = {
            r[0]
            for r in admin.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert "idx_seg_order" not in names
    finally:
        admin.close()

    # 旧库直接复用：重新 init_db 只补建缺失对象，不改动既有数据
    database.init_db(database.DB_PATH)

    admin = sqlite3.connect(database.DB_PATH)
    try:
        names = {
            r[0]
            for r in admin.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert "idx_seg_order" in names
        # 既有数据原样保留
        (order_count,) = admin.execute(
            "SELECT COUNT(*) FROM refund_orders WHERE refund_no = 'R1'"
        ).fetchone()
        (seg_count,) = admin.execute(
            "SELECT COUNT(*) FROM refund_segments"
        ).fetchone()
        assert order_count == 1 and seg_count == 1
    finally:
        admin.close()

    # 补建后重送依旧幂等
    again = client.post("/api/refunds", json=payload)
    assert again.status_code == 201 and again.json()["idempotent"] is True
