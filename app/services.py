"""业务服务层。

关键不变量
==========
1. 票号永不逐张展开：号段只存首尾；重叠判定走带索引的区间 SQL（按批索引定位，
   不把该批历史退单读进内存逐条遍历）；号段金额走 ``allocation`` 的 O(1) 公式。
2. 号段状态与账目明细在同一 ``BEGIN IMMEDIATE`` 事务内提交，任何一步失败整体
   回滚，原账保留。
3. 重送幂等：同批号 + 同退单号 + 同号段直接回放原单，不产生新账目行。
4. 撤销按建单时固化的原金额冲回，释放原号段（status -> revoked）。

重送的只读快路径
================
幂等回放、已撤销单号复用冲突、同号改号段冲突这三类结果只取决于**已提交**的
数据，因此先在普通只读连接上判定，不申请写锁：WAL 下读不阻塞于另一连接持有的
``BEGIN IMMEDIATE``，写锁被别的入账占用时重送仍能立即拿到原接口的幂等结果。
读路径上的号段查找走 ``idx_seg_order``，只取该单自己的号段，工作量不随同批
其他退单的号段数线性增长。

只读连接只能看到已提交事务：首单尚未提交时它对快路径不可见，请求自然落入
写事务等待并接受权威判定——首单提交后按生效状态判重，首单回滚后后到的合法
请求仍可入账。写事务内的校验保持不变，作为最终权威，杜绝检查时序窗口。
"""

from __future__ import annotations

import json
import sqlite3

from fastapi import HTTPException, status

from . import allocation
from .database import get_conn, write_tx
from .schemas import (
    BatchCreate,
    BatchLedgerOut,
    BatchOut,
    BatchRefundsOut,
    LedgerEntryOut,
    RefundCreate,
    RefundOut,
    ReversalCreate,
    ReversalOut,
    SegmentOut,
)


# ---------------------------------------------------------------- 批登记

def register_batch(payload: BatchCreate) -> BatchOut:
    if payload.first_ticket > payload.last_ticket:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "first_ticket 不能大于 last_ticket",
        )
    count = allocation.ticket_count(payload.first_ticket, payload.last_ticket)
    base, extra = allocation.split_amount(payload.amount_received, count)

    with get_conn() as conn:
        try:
            with write_tx(conn):
                conn.execute(
                    """INSERT INTO batches
                       (batch_no, first_ticket, last_ticket, ticket_count,
                        amount_received, base_share, extra_shares)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        payload.batch_no,
                        payload.first_ticket,
                        payload.last_ticket,
                        count,
                        payload.amount_received,
                        base,
                        extra,
                    ),
                )
                _append_ledger(
                    conn,
                    batch_no=payload.batch_no,
                    entry_type="batch_posting",
                    ref_no=payload.batch_no,
                    signed_amount=payload.amount_received,
                    detail={
                        "first_ticket": payload.first_ticket,
                        "last_ticket": payload.last_ticket,
                        "ticket_count": count,
                        "base_share": base,
                        "extra_shares": extra,
                    },
                )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"批号已存在: {payload.batch_no}"
            ) from exc
        row = conn.execute(
            "SELECT * FROM batches WHERE batch_no = ?", (payload.batch_no,)
        ).fetchone()
    return _batch_out(row)


# ---------------------------------------------------------------- 退票

def create_refund(payload: RefundCreate) -> RefundOut:
    raw = [(s.first_ticket, s.last_ticket) for s in payload.segments]
    normalized = sorted(raw)

    # 纯输入校验（不触库）：首尾顺序、单内号段重叠
    prev_last: int | None = None
    for first_no, last_no in normalized:
        if first_no > last_no:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"号段首号大于尾号: [{first_no}, {last_no}]，整单退回",
            )
        if prev_last is not None and first_no <= prev_last:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"号段在单内重叠: [{first_no}, {last_no}]，整单退回",
            )
        prev_last = last_no

    with get_conn() as conn:
        # 只读快路径：仅依据已提交数据回放/拒绝，不申请写锁。WAL 下读不
        # 等待他人持有的 BEGIN IMMEDIATE，写锁被另一笔入账占用时，有效单的
        # 原样重送、已撤销单号的复用冲突仍能立即返回原接口结果。
        replay = _committed_refund_fast_path(conn, payload, normalized)
        if replay is not None:
            return replay

        # 查批次、幂等判定、重叠校验、号段写入、记账全部在同一立即型
        # 写事务内完成：并发写者在 BEGIN IMMEDIATE 处串行，杜绝
        # “先查后写”的检查时序窗口（TOCTOU）。
        with write_tx(conn):
            batch = _get_batch(conn, payload.batch_no)

            # 1) 批内越界校验
            for first_no, last_no in normalized:
                if (
                    first_no < batch["first_ticket"]
                    or last_no > batch["last_ticket"]
                ):
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        f"号段 [{first_no}, {last_no}] 越出批范围 "
                        f"[{batch['first_ticket']}, {batch['last_ticket']}]，整单退回",
                    )

            # 2) 幂等 / 退单号冲突
            existing = conn.execute(
                "SELECT * FROM refund_orders WHERE batch_no = ? AND refund_no = ?",
                (payload.batch_no, payload.refund_no),
            ).fetchone()
            if existing is not None:
                existing_segs = _order_segments(conn, existing["id"])
                if existing["status"] == "revoked":
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        f"退单号 {payload.refund_no} 已用于已撤销退单，请更换退单号",
                    )
                if [
                    (s["first_ticket"], s["last_ticket"]) for s in existing_segs
                ] != normalized:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        f"退单号 {payload.refund_no} 已存在且号段不同",
                    )
                # 完全重送：回放原单，不重复记账
                return _refund_out(conn, existing, idempotent=True)

            # 3) 与未撤销退单的重叠：索引区间查询，不遍历历史退单
            for first_no, last_no in normalized:
                overlap = _find_active_overlap(
                    conn, payload.batch_no, first_no, last_no
                )
                if overlap is not None:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        f"号段 [{first_no}, {last_no}] 与未撤销退单 "
                        f"{overlap['refund_no']} 的号段 "
                        f"[{overlap['first_ticket']}, {overlap['last_ticket']}] 重叠，整单退回",
                    )

            # 4) 金额按固定分摊规则逐号段闭式计算（与拆单/顺序无关）
            segment_amounts = [
                allocation.segment_sum(
                    first_no,
                    last_no,
                    batch["first_ticket"],
                    batch["base_share"],
                    batch["extra_shares"],
                )
                for first_no, last_no in normalized
            ]
            total_amount = sum(segment_amounts)

            # 5) 号段状态与账目明细同事务原子生效
            cur = conn.execute(
                """INSERT INTO refund_orders (batch_no, refund_no, status, amount)
                   VALUES (?, ?, 'active', ?)""",
                (payload.batch_no, payload.refund_no, total_amount),
            )
            order_id = cur.lastrowid
            conn.executemany(
                """INSERT INTO refund_segments
                   (batch_no, order_id, first_ticket, last_ticket)
                   VALUES (?, ?, ?, ?)""",
                [
                    (payload.batch_no, order_id, first_no, last_no)
                    for first_no, last_no in normalized
                ],
            )
            _append_ledger(
                conn,
                batch_no=payload.batch_no,
                entry_type="refund",
                ref_no=payload.refund_no,
                signed_amount=-total_amount,
                detail={
                    "segments": [list(pair) for pair in normalized],
                    "segment_amounts": segment_amounts,
                    "amount": total_amount,
                },
            )
            order = conn.execute(
                "SELECT * FROM refund_orders WHERE id = ?", (order_id,)
            ).fetchone()
        return _refund_out(conn, order, idempotent=False)


# ---------------------------------------------------------------- 撤销

def reverse_refund(payload: ReversalCreate) -> ReversalOut:
    with get_conn() as conn:
        # 只读快路径：已撤销单的再次撤销只回放原撤销结果（不写账），
        # 无需写锁，写锁被占用时也能立即返回幂等结果。
        replay = _committed_reversal_fast_path(conn, payload)
        if replay is not None:
            return replay

        # 状态判定与状态翻转、冲回记账在同一写事务内，并发撤销在
        # BEGIN IMMEDIATE 处串行，第二个撤销只能看到 revoked 并走幂等回放。
        with write_tx(conn):
            order = conn.execute(
                "SELECT * FROM refund_orders WHERE batch_no = ? AND refund_no = ?",
                (payload.batch_no, payload.refund_no),
            ).fetchone()
            if order is None:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    f"退单不存在: {payload.batch_no}/{payload.refund_no}",
                )

            if order["status"] == "revoked":
                # 撤销重送：回放结果，不再写账
                return ReversalOut(
                    batch_no=payload.batch_no,
                    refund_no=payload.refund_no,
                    status="revoked",
                    released_amount=order["amount"],
                    idempotent=True,
                    revoked_at=order["revoked_at"],
                )

            segs = _order_segments(conn, order["id"])
            conn.execute(
                """UPDATE refund_orders
                   SET status = 'revoked',
                       revoked_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                   WHERE id = ?""",
                (order["id"],),
            )
            # 按原金额冲回；原号段随状态释放（重叠查询只认 active）
            _append_ledger(
                conn,
                batch_no=payload.batch_no,
                entry_type="reversal",
                ref_no=payload.refund_no,
                signed_amount=order["amount"],
                detail={
                    "released_amount": order["amount"],
                    "segments": [
                        [s["first_ticket"], s["last_ticket"]] for s in segs
                    ],
                },
            )
            refreshed = conn.execute(
                "SELECT * FROM refund_orders WHERE id = ?", (order["id"],)
            ).fetchone()
        return ReversalOut(
            batch_no=payload.batch_no,
            refund_no=payload.refund_no,
            status="revoked",
            released_amount=refreshed["amount"],
            idempotent=False,
            revoked_at=refreshed["revoked_at"],
        )


# ---------------------------------------------------------------- 查询

def get_batch(batch_no: str) -> BatchOut:
    with get_conn() as conn:
        return _batch_out(_get_batch(conn, batch_no))


def list_batches() -> list[BatchOut]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM batches ORDER BY rowid"
        ).fetchall()
    return [_batch_out(r) for r in rows]


def list_refunds(batch_no: str) -> BatchRefundsOut:
    with get_conn() as conn:
        _get_batch(conn, batch_no)
        orders = conn.execute(
            "SELECT * FROM refund_orders WHERE batch_no = ? ORDER BY id",
            (batch_no,),
        ).fetchall()
        refunds = [_refund_out(conn, o, idempotent=False) for o in orders]
    return BatchRefundsOut(batch_no=batch_no, refunds=refunds)


def batch_ledger(batch_no: str) -> BatchLedgerOut:
    with get_conn() as conn:
        batch = _get_batch(conn, batch_no)
        rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE batch_no = ? ORDER BY id",
            (batch_no,),
        ).fetchall()
        entries = [
            LedgerEntryOut(
                id=r["id"],
                entry_type=r["entry_type"],
                ref_no=r["ref_no"],
                signed_amount=r["signed_amount"],
                balance_after=r["balance_after"],
                detail=json.loads(r["detail_json"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]
    total_refund = -sum(
        e.signed_amount for e in entries if e.entry_type == "refund"
    )
    total_reversal = sum(
        e.signed_amount for e in entries if e.entry_type == "reversal"
    )
    return BatchLedgerOut(
        batch_no=batch_no,
        posted_amount=batch["amount_received"],
        total_refund=total_refund,
        total_reversal=total_reversal,
        balance=batch["amount_received"] - total_refund + total_reversal,
        entries=entries,
    )


# ---------------------------------------------------------------- 内部工具

def _committed_refund_fast_path(
    conn: sqlite3.Connection,
    payload: RefundCreate,
    normalized: list[tuple[int, int]],
) -> RefundOut | None:
    """基于已提交数据的只读重送判定（不申请写锁）。

    命中已提交退单时按原规则返回：

    * 已撤销单的退单号复用（无论号段）→ 409；
    * active 单但号段与重送不同（同号更改号段）→ 409；
    * active 单且号段完全一致 → 回放原单（``idempotent=true``）。

    批次/退单不存在、或首单尚在另一连接的未提交写事务中时返回 ``None``，
    交由写事务做权威判定与入账。
    """
    batch = conn.execute(
        "SELECT * FROM batches WHERE batch_no = ?", (payload.batch_no,)
    ).fetchone()
    if batch is None:
        # 与写路径一致：批号不存在由写事务返回 404（写锁释放后仍会判定）。
        return None
    existing = conn.execute(
        "SELECT * FROM refund_orders WHERE batch_no = ? AND refund_no = ?",
        (payload.batch_no, payload.refund_no),
    ).fetchone()
    if existing is None:
        # 首单可能尚未提交：未提交行对本只读连接不可见，绝不视为重送，
        # 留给写事务按最终生效状态权威处理。
        return None
    if existing["status"] == "revoked":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"退单号 {payload.refund_no} 已用于已撤销退单，请更换退单号",
        )
    # 走 idx_seg_order 索引，只取该单自己的号段行；
    # 不扫描同批其他退单的号段。
    existing_segs = _order_segments(conn, existing["id"])
    if [
        (s["first_ticket"], s["last_ticket"]) for s in existing_segs
    ] != normalized:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"退单号 {payload.refund_no} 已存在且号段不同",
        )
    return _refund_out(conn, existing, idempotent=True)


def _committed_reversal_fast_path(
    conn: sqlite3.Connection, payload: ReversalCreate
) -> ReversalOut | None:
    """已撤销单的再次撤销：只读回放原撤销结果（不申请写锁、不写账）。

    退单不存在（含首单尚未提交的情形）或仍为 active 时返回 ``None``，
    由写事务权威处理：撤销必须串行翻转状态并记账。
    """
    order = conn.execute(
        "SELECT * FROM refund_orders WHERE batch_no = ? AND refund_no = ?",
        (payload.batch_no, payload.refund_no),
    ).fetchone()
    if order is None or order["status"] != "revoked":
        return None
    return ReversalOut(
        batch_no=payload.batch_no,
        refund_no=payload.refund_no,
        status="revoked",
        released_amount=order["amount"],
        idempotent=True,
        revoked_at=order["revoked_at"],
    )


def _get_batch(conn: sqlite3.Connection, batch_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM batches WHERE batch_no = ?", (batch_no,)
    ).fetchone()
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"批号不存在: {batch_no}"
        )
    return row


def _order_segments(conn: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT first_ticket, last_ticket FROM refund_segments "
        "WHERE order_id = ? ORDER BY first_ticket",
        (order_id,),
    ).fetchall()


def _find_active_overlap(
    conn: sqlite3.Connection, batch_no: str, first_no: int, last_no: int
) -> sqlite3.Row | None:
    """区间重叠的索引查询。

    两闭区间 [a,b] 与 [c,d] 重叠当且仅当 ``a <= d AND c <= b``。
    走 (batch_no, first_ticket, last_ticket) 复合索引按批定位候选，
    不读取/遍历该批全部历史退单。JOIN 仅保留未撤销（active）退单的号段。
    """
    return conn.execute(
        """
        SELECT ro.refund_no, rs.first_ticket, rs.last_ticket
        FROM refund_segments AS rs
        JOIN refund_orders AS ro ON ro.id = rs.order_id
        WHERE rs.batch_no = ?
          AND ro.status = 'active'
          AND rs.first_ticket <= ?
          AND rs.last_ticket  >= ?
        LIMIT 1
        """,
        (batch_no, last_no, first_no),
    ).fetchone()


def _append_ledger(
    conn: sqlite3.Connection,
    *,
    batch_no: str,
    entry_type: str,
    ref_no: str,
    signed_amount: int,
    detail: dict,
) -> None:
    row = conn.execute(
        "SELECT balance_after FROM ledger_entries WHERE batch_no = ? "
        "ORDER BY id DESC LIMIT 1",
        (batch_no,),
    ).fetchone()
    prev_balance = row["balance_after"] if row is not None else 0
    conn.execute(
        """INSERT INTO ledger_entries
           (batch_no, entry_type, ref_no, signed_amount, balance_after, detail_json)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            batch_no,
            entry_type,
            ref_no,
            signed_amount,
            prev_balance + signed_amount,
            json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
        ),
    )


def _batch_out(row: sqlite3.Row) -> BatchOut:
    return BatchOut(
        batch_no=row["batch_no"],
        first_ticket=row["first_ticket"],
        last_ticket=row["last_ticket"],
        ticket_count=row["ticket_count"],
        amount_received=row["amount_received"],
        base_share=row["base_share"],
        extra_shares=row["extra_shares"],
        created_at=row["created_at"],
    )


def _refund_out(
    conn: sqlite3.Connection, order: sqlite3.Row, *, idempotent: bool
) -> RefundOut:
    batch = _get_batch(conn, order["batch_no"])
    seg_rows = _order_segments(conn, order["id"])
    segments = [
        SegmentOut(
            first_ticket=r["first_ticket"],
            last_ticket=r["last_ticket"],
            amount=allocation.segment_sum(
                r["first_ticket"],
                r["last_ticket"],
                batch["first_ticket"],
                batch["base_share"],
                batch["extra_shares"],
            ),
        )
        for r in seg_rows
    ]
    return RefundOut(
        batch_no=order["batch_no"],
        refund_no=order["refund_no"],
        status=order["status"],
        amount=order["amount"],
        segments=segments,
        idempotent=idempotent,
        created_at=order["created_at"],
        revoked_at=order["revoked_at"],
    )
