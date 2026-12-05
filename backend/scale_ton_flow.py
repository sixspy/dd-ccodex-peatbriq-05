"""班末过磅吨账：正式吨单一写路径，估算吨只进影子吨匣。

不变量（peatbriq-05 主链路「皮带秤空读禁用班末估算吨顶替」）：
1. 正式吨唯一写路径——皮带秤接通核验与正式吨写入同一事务，
   空读则正式吨表不增行（``scale_link.require_reading`` 闸门）。
2. 估算吨（estimate）只许落影子吨匣（is_shadow=1），正式栏在接通回执
   落地前不落笔；纸卡 / 口头来源一律拒入正式写路径。
3. 影子行齐套后经 promote 原子迁入：同一行翻正，不新增行、不重复计数。
4. 同机次写口由「秤读吨位锁」串行化，落败工班只留痕不落行。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import press_batch_flow, scale_link, scale_lock, store
from backend.policy import PolicyError

# 允许进入吨账的来源口径
FORMAL_SOURCE = "formal"      # 皮带秤正式过磅
ESTIMATE_SOURCE = "estimate"  # 班末估算，只许进影子匣
BOGUS_SOURCES = frozenset({"paper", "verbal"})  # 纸卡 / 口头，禁止直抬正式栏


def list_ton_records(conn, shift_id: int | None = None) -> list[dict]:
    if shift_id is None:
        return store.fetchall(
            conn,
            """
            SELECT t.*, s.shift_code
            FROM scale_ton_records t
            JOIN press_shifts s ON s.id=t.shift_id
            ORDER BY t.id DESC
            """,
        )
    return store.fetchall(
        conn,
        """
        SELECT t.*, s.shift_code
        FROM scale_ton_records t
        JOIN press_shifts s ON s.id=t.shift_id
        WHERE t.shift_id=?
        ORDER BY t.id
        """,
        (shift_id,),
    )


def get_ton_record(conn, record_id: int) -> dict | None:
    return store.fetchone(
        conn,
        """
        SELECT t.*, s.shift_code
        FROM scale_ton_records t
        JOIN press_shifts s ON s.id=t.shift_id
        WHERE t.id=?
        """,
        (record_id,),
    )


def _assert_shift(conn, shift_id: int) -> dict:
    shift = press_batch_flow.get_shift(conn, shift_id)
    if not shift:
        raise LookupError("机次不存在")
    return shift


def _assert_positive(tons: float) -> None:
    try:
        value = float(tons)
    except (TypeError, ValueError) as e:
        raise PolicyError("过磅吨须为数字") from e
    if value <= 0:
        raise PolicyError("过磅吨须为正数")


def _validate_ton_input(shift_id: int, tons: float, source: str, as_formal: bool) -> None:
    _assert_positive(tons)
    if source not in (FORMAL_SOURCE, ESTIMATE_SOURCE) or source in BOGUS_SOURCES:
        raise PolicyError("纸卡或口头吨不得直接抬正式栏，来源口径非法")
    if as_formal and source != FORMAL_SOURCE:
        raise PolicyError("估算吨不得标记为正式过磅，只能先进影子吨匣")


def _insert_ton_locked(
    conn,
    *,
    record_code: str,
    shift_id: int,
    tons: float,
    source: str,
    actor: str,
) -> dict:
    """已持秤读吨位锁后的单笔写入，调用方负责持锁与提交边界。"""
    now = datetime.now(timezone.utc).isoformat()
    if source == FORMAL_SOURCE:
        # 甲：接通核验与正式写入同事务；空读即 PolicyError，正式吨表不增行
        scale_link.require_reading(conn)
        is_shadow = 0
        status = "正式"
        verb = "scale.formal_ton"
    else:
        # 乙：估算吨只许进影子吨匣，正式栏不落笔
        is_shadow = 1
        status = "影子"
        verb = "scale.estimate_shadow"

    cur = conn.execute(
        """
        INSERT INTO scale_ton_records(
          record_code, shift_id, tons, source, is_shadow, status,
          promoted_from, operator, created_at
        ) VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (record_code, shift_id, float(tons), source, is_shadow, status, 0, actor, now),
    )
    rid = cur.lastrowid
    store.write_journal(
        conn,
        actor,
        verb,
        f"scale_ton:{rid}",
        {"record_code": record_code, "shift_id": shift_id, "tons": float(tons)},
    )
    return rid


def record_ton(
    conn,
    *,
    record_code: str,
    shift_id: int,
    tons: float,
    source: str,
    as_formal: bool = False,
    holder: str,
    actor: str,
    conn_factory=None,
) -> dict:
    """登记一笔班末吨。formal 走秤闸门，estimate 只进影子匣。

    秤读吨位锁覆盖「核验 + 插入 + 提交」整个写事务：获胜工班持锁至
    提交后才释放，同机次并发写口在持锁区间内一律 409，杜绝双估双成。
    """
    _assert_shift(conn, shift_id)
    _validate_ton_input(shift_id, tons, source, as_formal)

    scale_lock.acquire(conn, shift_id, holder, conn_factory=conn_factory)
    try:
        rid = _insert_ton_locked(
            conn,
            record_code=record_code,
            shift_id=shift_id,
            tons=tons,
            source=source,
            actor=actor,
        )
        conn.commit()
        return get_ton_record(conn, rid)
    finally:
        # 落败方在 acquire 即抛 409、不会进到这；获胜方写毕提交后才放行下一工班
        scale_lock.release(conn, shift_id, holder)


def promote_shadow(conn, *, record_id: int, holder: str, actor: str, conn_factory=None) -> dict:
    """影子吨齐套后原子迁入正式栏：同行翻正，禁止重复迁入。"""
    record = get_ton_record(conn, record_id)
    if not record:
        raise LookupError("影子吨记录不存在")
    if not record["is_shadow"] or record["status"] != "影子":
        raise PolicyError("该笔已在正式栏，禁止重复迁入")

    shift_id = int(record["shift_id"])
    scale_lock.acquire(conn, shift_id, holder, conn_factory=conn_factory)
    try:
        # 接通回执落地前不得落笔正式栏
        scale_link.require_reading(conn)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "UPDATE scale_ton_records SET is_shadow=0, status='正式', "
            "promoted_from=1, operator=? WHERE id=? AND is_shadow=1",
            (actor, record_id),
        )
        store.write_journal(
            conn,
            actor,
            "scale.promote",
            f"scale_ton:{record_id}",
            {"shift_id": shift_id, "tons": float(record["tons"])},
        )
        conn.commit()
        return get_ton_record(conn, record_id)
    finally:
        scale_lock.release(conn, shift_id, holder)


def _aggregate(conn) -> dict:
    rows = store.fetchall(conn, "SELECT is_shadow, tons FROM scale_ton_records")
    formal = sum(float(r["tons"]) for r in rows if not r["is_shadow"])
    shadow = sum(float(r["tons"]) for r in rows if r["is_shadow"])
    return {
        "record_count": len(rows),
        "formal_tons_total": round(formal, 3),
        "shadow_tons_total": round(shadow, 3),
    }


def scale_board(conn) -> dict:
    """总览口径：影子吨绝不并入正式吨。"""
    agg = _aggregate(conn)
    recent = store.fetchall(
        conn,
        "SELECT * FROM scale_ton_records ORDER BY id DESC LIMIT 12",
    )
    agg["records_recent"] = recent
    agg["scale_link"] = scale_link.get_state(conn)
    return agg


def reconcile(conn) -> dict:
    """班末对账：按机次分列正式吨 / 影子吨，标出估算顶替争议。"""
    shifts = store.fetchall(
        conn,
        """
        SELECT s.id AS shift_id, s.shift_code, s.status AS shift_status,
               COALESCE(SUM(CASE WHEN t.is_shadow=0 THEN t.tons ELSE 0 END),0) AS formal_tons,
               COALESCE(SUM(CASE WHEN t.is_shadow=1 THEN t.tons ELSE 0 END),0) AS shadow_tons,
               COUNT(t.id) AS record_count
        FROM press_shifts s
        LEFT JOIN scale_ton_records t ON t.shift_id=s.id
        GROUP BY s.id
        HAVING COUNT(t.id) > 0
        ORDER BY s.id DESC
        """,
    )
    out = []
    for row in shifts:
        item = dict(row)
        item["formal_tons"] = round(float(item["formal_tons"]), 3)
        item["shadow_tons"] = round(float(item["shadow_tons"]), 3)
        # 有影子吨却没有正式吨 → 班末仍靠估算顶替，对账扯皮点
        item["estimate_reliance"] = item["formal_tons"] <= 0 and item["shadow_tons"] > 0
        out.append(item)
    return {"shifts": out, "scale_link": scale_link.get_state(conn)}
