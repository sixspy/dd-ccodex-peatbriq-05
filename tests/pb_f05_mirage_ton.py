"""peatbriq-05 · 乙：估算吨只许进影子吨匣，齐套后原子迁入正式栏。

夹具「空读却用估算顶正式」——
乙测：过磅页把空读刷成可写（禁止；正式表单须按接通回执禁用）。
另含断讯假可写、估算假正式、总览假吨齐分测。
"""
from __future__ import annotations

import pytest

SCALE_TONS = "/api/scale-tons"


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
        json={"ledger_code": "CL-F05B", "pit_id": 2, "wet_tons": 10.0, "fibre_grade": "藓丘"},
    )
    assert reg.status_code == 200, reg.text
    rack = client.post(
        "/api/racks",
        headers=auth,
        json={"rack_code": "DR-F05B", "drying_mode": "棚内翻晒", "ledger_ids": [reg.json()["id"]], "note": ""},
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
            "shift_code": "SH-F05B",
            "machine_id": 1,
            "rack_ids": [rack_id],
            "brick_plan": 260,
            "note": "",
        },
    )
    assert shift.status_code == 200, shift.text
    sid = shift.json()["id"]
    assert client.patch(
        f"/api/shifts/{sid}/bricks", headers=auth, json={"brick_count": 280}
    ).status_code == 200
    assert client.post(f"/api/shifts/{sid}/batch", headers=auth).status_code == 200
    return sid


def _rows(client, auth, shift_id: int) -> list[dict]:
    return client.get(SCALE_TONS, headers=auth, params={"shift_id": shift_id}).json()


# ---------- 乙：影子吨匣 ----------

def test_estimate_lands_only_in_shadow_box(client, auth, shift_id):
    """空读下估算吨允许留存，但只能进影子吨匣，正式栏一笔不落。"""
    r = client.post(
        SCALE_TONS,
        headers=auth,
        json={
            "record_code": "WT-MIRAGE-1",
            "shift_id": shift_id,
            "tons": 6.5,
            "source": "estimate",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_shadow"] == 1
    assert body["status"] == "影子"
    formal = [x for x in _rows(client, auth, shift_id) if not x["is_shadow"]]
    assert formal == []


def test_shadow_tons_never_count_as_formal_totals(client, auth, shift_id):
    """总览假吨：影子吨不得被汇总进正式吨口径。"""
    client.post(
        SCALE_TONS,
        headers=auth,
        json={"record_code": "WT-MIRAGE-SUM", "shift_id": shift_id, "tons": 8.2, "source": "estimate"},
    )
    board = client.get("/api/scale/board", headers=auth)
    assert board.status_code == 200, board.text
    payload = board.json()
    assert abs(float(payload["formal_tons_total"])) < 1e-9
    assert abs(float(payload["shadow_tons_total"]) - 8.2) < 1e-9

    dash = client.get("/api/dashboard", headers=auth).json()
    assert abs(float(dash["scale"]["formal_tons_total"])) < 1e-9
    assert float(dash["scale"]["shadow_tons_total"]) >= 8.2 - 1e-9


def test_shadow_cannot_promote_while_scale_empty(client, auth, shift_id):
    """接通回执落地前正式栏不落笔：空读时迁移必须被拒。"""
    est = client.post(
        SCALE_TONS,
        headers=auth,
        json={"record_code": "WT-MIRAGE-2", "shift_id": shift_id, "tons": 5.0, "source": "estimate"},
    )
    assert est.status_code == 200
    rec_id = est.json()["id"]
    r = client.post(f"/api/scale-tons/{rec_id}/promote", headers=auth, json={})
    assert r.status_code == 400
    assert "空读" in r.json()["detail"] or "接通" in r.json()["detail"]
    # 迁移失败后仍是影子，正式栏为空
    rows = _rows(client, auth, shift_id)
    assert all(x["is_shadow"] == 1 for x in rows if x["id"] == rec_id)
    assert [x for x in rows if not x["is_shadow"]] == []


def test_promote_is_atomic_after_scale_connected(client, auth, shift_id):
    """齐套后原子迁入：同一行由影子转正式，不新增第二行、不丢吨。"""
    est = client.post(
        SCALE_TONS,
        headers=auth,
        json={"record_code": "WT-MIRAGE-3", "shift_id": shift_id, "tons": 7.0, "source": "estimate"},
    )
    rec_id = est.json()["id"]
    client.patch(
        "/api/stubs/scale", headers=auth, json={"linked": True, "last_tons": 7.0}
    )
    r = client.post(f"/api/scale-tons/{rec_id}/promote", headers=auth, json={})
    assert r.status_code == 200, r.text
    promoted = r.json()
    assert promoted["id"] == rec_id
    assert promoted["is_shadow"] == 0
    assert promoted["status"] == "正式"

    rows = _rows(client, auth, shift_id)
    same = [x for x in rows if x["id"] == rec_id]
    assert len(same) == 1
    assert same[0]["is_shadow"] == 0
    assert abs(float(same[0]["tons"]) - 7.0) < 1e-9
    formal = [x for x in rows if not x["is_shadow"]]
    assert len(formal) == 1


def test_double_promote_does_not_double_count(client, auth, shift_id):
    """重复迁入不得把同一笔吨数抬两次。"""
    est = client.post(
        SCALE_TONS,
        headers=auth,
        json={"record_code": "WT-MIRAGE-4", "shift_id": shift_id, "tons": 4.0, "source": "estimate"},
    )
    rec_id = est.json()["id"]
    client.patch("/api/stubs/scale", headers=auth, json={"linked": True, "last_tons": 4.0})
    first = client.post(f"/api/scale-tons/{rec_id}/promote", headers=auth, json={})
    assert first.status_code == 200
    second = client.post(f"/api/scale-tons/{rec_id}/promote", headers=auth, json={})
    assert second.status_code in (400, 409)
    rows = _rows(client, auth, shift_id)
    formal = [x for x in rows if not x["is_shadow"]]
    assert len(formal) == 1
    assert abs(sum(float(x["tons"]) for x in formal) - 4.0) < 1e-9


# ---------- 班末对账：估算顶替必须被标出 ----------

def test_reconcile_flags_shift_relying_on_estimate(client, auth, shift_id):
    """对账页：只有影子吨、没有正式吨的机次，判为估算顶替争议。"""
    client.post(
        SCALE_TONS,
        headers=auth,
        json={"record_code": "WT-RECON-1", "shift_id": shift_id, "tons": 6.0, "source": "estimate"},
    )
    r = client.get("/api/scale/reconcile", headers=auth)
    assert r.status_code == 200, r.text
    mine = next(x for x in r.json()["shifts"] if x["shift_id"] == shift_id)
    assert mine["formal_tons"] == 0
    assert abs(float(mine["shadow_tons"]) - 6.0) < 1e-9
    assert mine["estimate_reliance"] is True


def test_reconcile_clean_after_promotion(client, auth, shift_id):
    """影子吨齐套迁入后，对账争议解除。"""
    est = client.post(
        SCALE_TONS,
        headers=auth,
        json={"record_code": "WT-RECON-2", "shift_id": shift_id, "tons": 6.0, "source": "estimate"},
    )
    client.patch("/api/stubs/scale", headers=auth, json={"linked": True, "last_tons": 6.0})
    client.post(f"/api/scale-tons/{est.json()['id']}/promote", headers=auth, json={})
    r = client.get("/api/scale/reconcile", headers=auth)
    mine = next(x for x in r.json()["shifts"] if x["shift_id"] == shift_id)
    assert mine["estimate_reliance"] is False
    assert abs(float(mine["formal_tons"]) - 6.0) < 1e-9


# ---------- 乙测：过磅页不得把空读刷成可写 ----------

def test_weigh_page_marks_formal_form_disabled_when_empty(client, auth):
    """过磅页在空读状态下，正式过磅表单须带禁用标记，而非刷成可写。"""
    page = client.get("/weigh.html")
    assert page.status_code == 200
    assert "data-page=\"weigh\"" in page.text
    state = client.get("/api/stubs/scale", headers=auth).json()
    assert state["linked"] == 0
    # 页面骨架挂过磅渲染器，正式写入口由 app.js 按接通回执门控禁用
    appjs = client.get("/assets/app.js").text
    assert "renderWeigh" in appjs
    assert "data-formal-gate" in appjs
    assert "disabled" in appjs


def test_weigh_page_exposes_shadow_box_separately(client, auth):
    """过磅页上估算入口与正式栏分区：影子吨匣独立呈现。"""
    appjs = client.get("/assets/app.js").text
    assert "data-shadow-box" in appjs
    assert "data-formal-column" in appjs


def test_reconcile_page_exists_and_lists_board(client, auth):
    """对账页可访问，且挂载对账面板锚点。"""
    html = client.get("/reconcile.html").text
    assert "data-page=\"reconcile\"" in html
    appjs = client.get("/assets/app.js").text
    assert "renderReconcile" in appjs
    assert "data-reconcile-board" in appjs


def test_nav_order_puts_weigh_first(client, auth):
    """页序：过磅页、对账页、晾晒页、总览页、登录页——顶栏过磅在最前。"""
    shell = client.get("/assets/vue-shell.js").text
    weigh_pos = shell.index("'/weigh.html'")
    reconcile_pos = shell.index("'/reconcile.html'")
    dry_pos = shell.index("'/dry.html'")
    home_pos = shell.index("'/index.html'")
    assert weigh_pos < reconcile_pos < dry_pos < home_pos
