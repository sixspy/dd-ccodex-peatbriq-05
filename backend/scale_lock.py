"""秤读吨位锁：皮带秤过磅写口争用，与结批/出证互斥锁分表另起。

锁名 ``scale_ton:{shift_id}``，按机次串行化过磅写口：
- 同机次任一拍内只许一个工班持锁；
- 落败方只写 mutex_traces 痕迹并抛 409，不得落吨行；
- 持锁人显式释放后下一个工班方可进入。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from backend import store

LOCK_PREFIX = "scale_ton"
DEFAULT_TTL_SECONDS = 120


def lock_name(shift_id: int) -> str:
    return f"{LOCK_PREFIX}:{shift_id}"


def acquire(
    conn,
    shift_id: int,
    holder: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    *,
    conn_factory=None,
) -> dict:
    """抢占秤读吨位锁。

    「读持有者 → 占锁」放进同一条 BEGIN IMMEDIATE 事务：
    写锁在事务起点即获得，并发抢锁者要么在 IMMEDIATE 处阻塞/失败，
    要么在同一写事务内读到已提交的持有者，保证检查与占锁原子。
    """
    name = lock_name(shift_id)
    now = datetime.now(timezone.utc)
    own = conn_factory() if conn_factory else None
    dbc = own or conn
    dbc.execute("BEGIN IMMEDIATE")
    held = store.fetchone(dbc, "SELECT * FROM scale_lock_holders WHERE lock_name=?", (name,))
    if held and held["holder"] != holder:
        exp = held.get("expires_at")
        if exp and datetime.fromisoformat(exp) > now:
            dbc.execute(
                "INSERT INTO scale_lock_traces(lock_name, actor, outcome, created_at) "
                "VALUES (?,?,?,?)",
                (name, holder, "lost", now.isoformat()),
            )
            dbc.commit()
            if own is not None:
                own.close()
            raise HTTPException(status_code=409, detail="秤读吨位锁被占用，本次写吨落败")
    gen = (int(held["generation"]) + 1) if held else 1
    expires = (now + timedelta(seconds=ttl_seconds)).isoformat()
    dbc.execute(
        """
        INSERT INTO scale_lock_holders(lock_name, holder, generation, expires_at)
        VALUES (?,?,?,?)
        ON CONFLICT(lock_name) DO UPDATE SET
          holder=excluded.holder,
          generation=excluded.generation,
          expires_at=excluded.expires_at
        """,
        (name, holder, gen, expires),
    )
    dbc.execute(
        "INSERT INTO scale_lock_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
        (name, holder, "won", now.isoformat()),
    )
    dbc.commit()
    if own is not None:
        own.close()
    return {"lock_name": name, "holder": holder, "generation": gen, "expires_at": expires}


def release(conn, shift_id: int, holder: str) -> dict:
    name = lock_name(shift_id)
    held = store.fetchone(conn, "SELECT * FROM scale_lock_holders WHERE lock_name=?", (name,))
    if not held:
        return {"ok": True}
    if held["holder"] != holder:
        raise HTTPException(status_code=403, detail="非持锁工班不得释放秤读吨位锁")
    conn.execute("DELETE FROM scale_lock_holders WHERE lock_name=?", (name,))
    conn.commit()
    return {"ok": True}


def require_holder(conn, shift_id: int, holder: str) -> dict:
    name = lock_name(shift_id)
    held = store.fetchone(conn, "SELECT * FROM scale_lock_holders WHERE lock_name=?", (name,))
    if not held or held["holder"] != holder:
        raise HTTPException(status_code=409, detail="未持秤读吨位锁不得写吨")
    return held


def list_state(conn) -> dict:
    return {
        "holders": store.fetchall(conn, "SELECT * FROM scale_lock_holders ORDER BY lock_name"),
        "traces": store.fetchall(
            conn, "SELECT * FROM scale_lock_traces ORDER BY id DESC LIMIT 80"
        ),
    }
