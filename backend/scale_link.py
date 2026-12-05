"""皮带秤联检空桩：未联机（空读）不得引用秤读吨，更不得顶替正式过磅。

与氧弹热量计 / 含水快测仪同构：
- 默认空桩，linked=0、last_tons=NULL；
- 联机并落有效读数后才发接通回执；
- 断讯即刻收回回执，缓存吨不得用于新一班正式写入；
- 每次切换留痕 event_journal。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import store
from backend.policy import PolicyError


def ensure(conn) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO stub_belt_scale(id, linked, last_tons, updated_at) "
        "VALUES (1,0,NULL,NULL)"
    )
    conn.commit()


def get_state(conn) -> dict:
    ensure(conn)
    row = store.fetchone(conn, "SELECT * FROM stub_belt_scale WHERE id=1")
    return dict(row) if row else {"linked": 0, "last_tons": None, "updated_at": None}


def set_state(conn, *, linked: bool, last_tons: float | None, actor: str) -> dict:
    ensure(conn)
    if linked and (last_tons is None or float(last_tons) <= 0):
        raise PolicyError("皮带秤联机须伴随有效读吨（正数）")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE stub_belt_scale SET linked=?, last_tons=?, updated_at=? WHERE id=1",
        (1 if linked else 0, last_tons, now),
    )
    store.write_journal(
        conn,
        actor,
        "stub.belt_scale",
        "belt_scale:1",
        {"linked": linked, "last_tons": last_tons},
    )
    conn.commit()
    return get_state(conn)


def is_linked(conn) -> bool:
    return bool(get_state(conn).get("linked"))


def require_reading(conn) -> float:
    """正式写路径的同事务闸门：空读即拒，杜绝估算/缓存吨顶正式过磅。"""
    st = get_state(conn)
    if not st.get("linked"):
        raise PolicyError("皮带秤空读（空桩未联机），禁止正式过磅写吨")
    if st.get("last_tons") is None or float(st["last_tons"]) <= 0:
        raise PolicyError("皮带秤尚无有效读吨，禁止正式过磅写吨")
    return float(st["last_tons"])
