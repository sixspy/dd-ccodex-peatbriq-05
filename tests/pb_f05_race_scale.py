"""peatbriq-05 · 争用「秤读吨位锁」另起。

夹具「空读却用估算顶正式」——
争用测：双估双成（禁止；同机次并发估算写入，只许一成一败，不得双成）。
"""
from __future__ import annotations

import threading

import pytest
from fastapi import HTTPException

from backend import scale_lock, scale_ton_flow, store

SCALE_TONS = "/api/scale-tons"
SCALE_LOCK = "/api/scale-locks/shift"


@pytest.fixture()
def shift_id(client, auth) -> int:
    client.patch(
        "/api/stubs/moisture",
        headers=auth,
        json={"linked": True, "last_pct": 24.5},
    )
    reg = client.post(
        "/api/ledgers",
        headers=auth,
        json={"ledger_code": "CL-F05R", "pit_id": 2, "wet_tons": 9.0, "fibre_grade": "藓丘"},
    )
    assert reg.status_code == 200, reg.text
    rack = client.post(
        "/api/racks",
        headers=auth,
        json={"rack_code": "DR-F05R", "drying_mode": "棚内翻晒", "ledger_ids": [reg.json()["id"]], "note": ""},
    )
    assert rack.status_code == 200, rack.text
    rack_id = rack.json()["id"]
    assert client.post(
        "/api/dry-readings", headers=auth, json={"rack_id": rack_id, "use_stub": True}
    ).status_code == 200
    assert client.post(f"/api/racks/{rack_id}/close", headers=auth).status_code == 200
    shift = client.post(
        "/api/shifts",
        headers=auth,
        json={
            "shift_code": "SH-F05R",
            "machine_id": 1,
            "rack_ids": [rack_id],
            "brick_plan": 220,
            "note": "",
        },
    )
    assert shift.status_code == 200, shift.text
    sid = shift.json()["id"]
    assert client.patch(
        f"/api/shifts/{sid}/bricks", headers=auth, json={"brick_count": 230}
    ).status_code == 200
    assert client.post(f"/api/shifts/{sid}/batch", headers=auth).status_code == 200
    return sid


def test_second_writer_loses_while_lock_held(client, auth, foreman_headers, shift_id):
    """秤读吨位锁被持有时，第二个工班的估算写入落败（409），不得双成。"""
    hold = client.post(
        SCALE_LOCK, headers=auth, json={"shift_id": shift_id, "holder": "briquer"}
    )
    assert hold.status_code == 200, hold.text

    clash = client.post(
        SCALE_TONS,
        headers=foreman_headers,
        json={
            "record_code": "WT-RACE-LOST",
            "shift_id": shift_id,
            "tons": 2.5,
            "source": "estimate",
            "holder": "foreman",
        },
    )
    assert clash.status_code == 409
    rows = client.get(SCALE_TONS, headers=auth, params={"shift_id": shift_id}).json()
    assert all(r["record_code"] != "WT-RACE-LOST" for r in rows)

    client.request(
        "DELETE",
        SCALE_LOCK,
        headers=auth,
        json={"shift_id": shift_id, "holder": "briquer"},
    )


def test_writer_succeeds_after_lock_released(client, auth, foreman_headers, shift_id):
    """锁释放后，落败工班可重新持锁写入，争用只留痕不堵班。"""
    hold = client.post(
        SCALE_LOCK, headers=auth, json={"shift_id": shift_id, "holder": "briquer"}
    )
    assert hold.status_code == 200
    client.request(
        "DELETE",
        SCALE_LOCK,
        headers=auth,
        json={"shift_id": shift_id, "holder": "briquer"},
    )

    ok = client.post(
        SCALE_TONS,
        headers=foreman_headers,
        json={
            "record_code": "WT-RACE-WON",
            "shift_id": shift_id,
            "tons": 2.5,
            "source": "estimate",
            "holder": "foreman",
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["is_shadow"] == 1


@pytest.fixture()
def db_path(client):
    return store.resolve_db()


def test_concurrent_double_estimate_only_one_commits(client, auth, shift_id, db_path):
    """争用测「双估双成」：持锁区间内两线程同机次并发估算，双双落败、匣内零行。

    主连接先持秤读吨位锁并保持不释放；两个工班线程用独立连接指向同一库，
    屏障后同时抢锁——均应 409 且吨表不增行。锁释放后同一工班可补写成功。
    """
    holder_conn = store.open_db(db_path)
    scale_lock.acquire(holder_conn, shift_id, "briquer")

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    result_lock = threading.Lock()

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
            outcomes.append("200")
        except HTTPException as e:
            with result_lock:
                outcomes.append(str(e.status_code))
        finally:
            conn.close()

    t1 = threading.Thread(target=writer, args=("foreman", "WT-CONC-A"))
    t2 = threading.Thread(target=writer, args=("foreman2", "WT-CONC-B"))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(outcomes) == ["409", "409"]
    rows = client.get(SCALE_TONS, headers=auth, params={"shift_id": shift_id}).json()
    assert rows == []

    # 持锁工班释放后，落败工班可重新抢锁补写，恰好一行
    scale_lock.release(holder_conn, shift_id, "briquer")
    holder_conn.close()
    follow = client.post(
        SCALE_TONS,
        headers=auth,
        json={
            "record_code": "WT-CONC-AFTER",
            "shift_id": shift_id,
            "tons": 3.0,
            "source": "estimate",
            "holder": "foreman",
        },
    )
    assert follow.status_code == 200, follow.text
    rows = client.get(SCALE_TONS, headers=auth, params={"shift_id": shift_id}).json()
    assert len(rows) == 1
    assert rows[0]["record_code"] == "WT-CONC-AFTER"


def test_lock_traces_record_win_and_loss(client, auth, foreman_headers, shift_id):
    """争用留痕：互斥痕迹里同机次锁有成有败。"""
    client.post(SCALE_LOCK, headers=auth, json={"shift_id": shift_id, "holder": "briquer"})
    client.post(
        SCALE_TONS,
        headers=foreman_headers,
        json={
            "record_code": "WT-TRACE-LOST",
            "shift_id": shift_id,
            "tons": 1.0,
            "source": "estimate",
            "holder": "foreman",
        },
    )
    state = client.get("/api/mutex", headers=auth).json()
    lock_name = f"scale_ton:{shift_id}"
    related = [t for t in state["traces"] if t["lock_name"] == lock_name]
    assert any(t["outcome"] == "won" for t in related)
    assert any(t["outcome"] == "lost" for t in related)
