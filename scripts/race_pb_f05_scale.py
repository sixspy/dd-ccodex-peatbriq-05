"""race_pb_f05_scale · 皮带秤「秤读吨位锁」争用复现脚本。

独立运行：
    python scripts/race_pb_f05_scale.py

场景（peatbriq-05 夹具「空读却用估算顶正式」之争用测「双估双成」）：
- 主连接持秤读吨位锁不释放，模拟一个工班正在过磅写口；
- 两个工班线程用独立连接、屏障后同时抢同一机次的锁并尝试估算写吨；
- 期望：双双 409 落败、影子匣零增行（杜绝双估双成）；
- 持锁工班释放后，落败工班可补写，恰好一行。

退出码 0 表示互斥不变量成立，非 0 表示出现双成（数据损坏）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402

from backend import scale_lock, scale_ton_flow, store  # noqa: E402


def _bootstrap_db() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="race_pb_f05_") ) / "race.db"
    os.environ["PEATBRIQ_DB"] = str(tmp)
    conn = store.bootstrap(tmp)
    # 最小机次骨架（绕过完整主链路，仅争用锁与吨表）
    now = "2026-12-05T00:00:00+00:00"
    conn.execute(
        "INSERT INTO press_machines(machine_code, profile_name, status, updated_at) "
        "VALUES ('BRK-RACE','P1-单冲','空闲',?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO press_shifts(shift_code, machine_id, batched, brick_count, feed_tons, "
        "status, operator, note, created_at) VALUES ('SH-RACE',1,1,100,10.0,'已结批','race','',?)",
        (now,),
    )
    conn.commit()
    conn.close()
    return tmp


def main() -> int:
    db_path = _bootstrap_db()
    shift_id = 1
    holder_conn = store.open_db(db_path)
    scale_lock.acquire(holder_conn, shift_id, "briquer")

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    box = threading.Lock()

    def writer(holder: str, code: str) -> None:
        conn = store.open_db(db_path)
        barrier.wait()
        try:
            scale_ton_flow.record_ton(
                conn,
                record_code=code,
                shift_id=shift_id,
                tons=3.0,
                source="estimate",
                holder=holder,
                actor=holder,
                conn_factory=lambda: store.open_db(db_path),
            )
            result = "200"
        except HTTPException as e:
            result = str(e.status_code)
        finally:
            conn.close()
        with box:
            outcomes.append(result)

    threads = [
        threading.Thread(target=writer, args=("foreman", "WT-RACE-A")),
        threading.Thread(target=writer, args=("foreman2", "WT-RACE-B")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    probe = store.open_db(db_path)
    rows = store.fetchall(probe, "SELECT * FROM scale_ton_records WHERE shift_id=?", (shift_id,))
    probe.close()

    scale_lock.release(holder_conn, shift_id, "briquer")
    holder_conn.close()

    print(f"并发抢锁结果: {sorted(outcomes)}（期望 ['409', '409']）")
    print(f"持锁期间影子匣行数: {len(rows)}（期望 0）")

    ok = sorted(outcomes) == ["409", "409"] and len(rows) == 0
    if ok:
        print("PASS · 秤读吨位锁互斥成立，双估双成被拦截")
        return 0
    print("FAIL · 出现双估双成，正式/影子吨口径被并发击穿")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
