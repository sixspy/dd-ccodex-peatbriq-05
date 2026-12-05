"""peatbriq-05 · 甲：皮带秤空读时，正式吨只能走单一写路径。

夹具「空读却用估算顶正式」——
甲测：空读仍增正式吨（禁止；正式吨表不得增行）。
"""
from __future__ import annotations

import pytest

SCALE_TONS = "/api/scale-tons"


def _formal_rows(client, auth, shift_id: int) -> list[dict]:
    rows = client.get(SCALE_TONS, headers=auth, params={"shift_id": shift_id}).json()
    return [r for r in rows if not r["is_shadow"] and r["status"] == "正式"]


def _shadow_rows(client, auth, shift_id: int) -> list[dict]:
    rows = client.get(SCALE_TONS, headers=auth, params={"shift_id": shift_id}).json()
    return [r for r in rows if r["is_shadow"] and r["status"] == "影子"]


@pytest.fixture()
def shift_id(client, auth) -> int:
    """结批一个机次，作为班末过磅主体。"""
    client.patch(
        "/api/stubs/moisture",
        headers=auth,
        json={"linked": True, "last_pct": 24.5},
    )
    reg = client.post(
        "/api/ledgers",
        headers=auth,
        json={"ledger_code": "CL-F05A", "pit_id": 2, "wet_tons": 12.0, "fibre_grade": "藓丘"},
    )
    assert reg.status_code == 200, reg.text
    ledger_id = reg.json()["id"]
    rack = client.post(
        "/api/racks",
        headers=auth,
        json={"rack_code": "DR-F05A", "drying_mode": "棚内翻晒", "ledger_ids": [ledger_id], "note": ""},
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
            "shift_code": "SH-F05A",
            "machine_id": 1,
            "rack_ids": [rack_id],
            "brick_plan": 300,
            "note": "",
        },
    )
    assert shift.status_code == 200, shift.text
    sid = shift.json()["id"]
    assert client.patch(
        f"/api/shifts/{sid}/bricks", headers=auth, json={"brick_count": 320}
    ).status_code == 200
    assert client.post(f"/api/shifts/{sid}/batch", headers=auth).status_code == 200
    return sid


def test_scale_defaults_to_empty_read(client, auth):
    """皮带秤默认空桩空读，状态须显式暴露。"""
    state = client.get("/api/stubs/scale", headers=auth)
    assert state.status_code == 200, state.text
    assert state.json()["linked"] == 0
    assert state.json()["last_tons"] is None


def test_empty_read_blocks_formal_weigh(client, auth, shift_id):
    """空读时正式过磅被拒：秤接通核验与正式吨写入同事务。"""
    r = client.post(
        SCALE_TONS,
        headers=auth,
        json={
            "record_code": "WT-EMPTY-FORMAL",
            "shift_id": shift_id,
            "tons": 18.5,
            "source": "formal",
        },
    )
    assert r.status_code == 400
    assert "空读" in r.json()["detail"] or "空桩" in r.json()["detail"]


def test_empty_read_does_not_add_formal_row(client, auth, shift_id):
    """甲测核心：空读仍增正式吨——正式吨表不增行，连影子行也不得冒充正式。"""
    before = len(_formal_rows(client, auth, shift_id))
    blocked = client.post(
        SCALE_TONS,
        headers=auth,
        json={
            "record_code": "WT-EMPTY-FORMAL-2",
            "shift_id": shift_id,
            "tons": 9.9,
            "source": "formal",
        },
    )
    assert blocked.status_code == 400
    after = _formal_rows(client, auth, shift_id)
    assert len(after) == before
    assert all(row["tons"] != 9.9 for row in after)


def test_estimate_cannot_be_written_as_formal(client, auth, shift_id):
    """估算吨即使打 formal 标记，空读下也不得抬正式栏。"""
    r = client.post(
        SCALE_TONS,
        headers=auth,
        json={
            "record_code": "WT-EST-FORGE",
            "shift_id": shift_id,
            "tons": 7.7,
            "source": "estimate",
            "as_formal": True,
        },
    )
    assert r.status_code in (400, 403)
    assert _formal_rows(client, auth, shift_id) == []


def test_paper_or_verbal_tons_rejected_from_formal_column(client, auth, shift_id):
    """纸卡或口头吨不得直接抬正式栏：非仪器来源一律拒入正式写路径。"""
    for bogus in ("paper", "verbal"):
        r = client.post(
            SCALE_TONS,
            headers=auth,
            json={
                "record_code": f"WT-{bogus.upper()}",
                "shift_id": shift_id,
                "tons": 3.3,
                "source": bogus,
            },
        )
        assert r.status_code in (400, 403)
    assert _formal_rows(client, auth, shift_id) == []


def test_connected_scale_writes_single_formal_row(client, auth, shift_id):
    """接通并落读数后，正式过磅走唯一写路径，正式吨表恰好增一行。"""
    link = client.patch(
        "/api/stubs/scale",
        headers=auth,
        json={"linked": True, "last_tons": 21.4},
    )
    assert link.status_code == 200, link.text
    before = len(_formal_rows(client, auth, shift_id))
    r = client.post(
        SCALE_TONS,
        headers=auth,
        json={
            "record_code": "WT-LINKED-OK",
            "shift_id": shift_id,
            "tons": 21.4,
            "source": "formal",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_shadow"] == 0
    assert body["status"] == "正式"
    assert abs(float(body["tons"]) - 21.4) < 1e-9
    formal = _formal_rows(client, auth, shift_id)
    assert len(formal) == before + 1


def test_disconnect_again_recloses_formal_path(client, auth, shift_id):
    """断讯后正式写路径重新封闭，不能拿接通期缓存吨顶新一班的正式过磅。"""
    client.patch("/api/stubs/scale", headers=auth, json={"linked": True, "last_tons": 21.4})
    client.patch("/api/stubs/scale", headers=auth, json={"linked": False, "last_tons": None})
    r = client.post(
        SCALE_TONS,
        headers=auth,
        json={
            "record_code": "WT-AFTER-DISCONNECT",
            "shift_id": shift_id,
            "tons": 21.4,
            "source": "formal",
        },
    )
    assert r.status_code == 400
    assert _formal_rows(client, auth, shift_id) == []


def test_viewer_cannot_write_scale_or_ton(client):
    """只读巡察在秤联检与吨账写口一律 401。"""
    r = client.post("/api/login", json={"login_name": "viewer", "password": "peat-demo"})
    h = {"Authorization": "Bearer " + r.json()["token"]}
    link = client.patch("/api/stubs/scale", headers=h, json={"linked": True, "last_tons": 5.0})
    assert link.status_code == 401
    ton = client.post(
        SCALE_TONS,
        headers=h,
        json={"record_code": "WT-VIEWER", "shift_id": 1, "tons": 1.0, "source": "estimate"},
    )
    assert ton.status_code == 401
