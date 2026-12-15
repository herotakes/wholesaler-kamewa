"""完成条件1〜6の自動テスト。"""
import sqlite3

import pytest

from conftest import SAMPLE_PURCHASE, USER, order_line_by_dest, run_representative_deal, sales_total
from kamewa import services as S


# ---- 完成条件1：代表取引の納品書3件・売上23,400円・双方向追跡

def test_1_representative_deal_slips_total_and_trace(conn):
    r = run_representative_deal(conn)
    slips = S.list_shipments(conn)
    assert len(slips) == 3
    amounts = {s["destination_name"]: s["total_amount"] for s in slips}
    assert amounts == {"ホテルA 本館厨房": 9000, "飲食店B": 7200, "小売C 鮮魚売場": 7200}
    assert sum(amounts.values()) == 23400 == sales_total(conn)

    weights = {s["destination_name"]: S.get_shipment(conn, s["id"])["lines"][0]["weight_g"] for s in slips}
    assert weights == {"ホテルA 本館厨房": 2500, "飲食店B": 2000, "小売C 鮮魚売場": 3000}

    # 順方向：原料ロット → 3納品先（丸魚と加工品の両方）
    fwd = S.trace_lot_forward(conn, r["raw_lot"])
    dests = {d["destination_name"]: d["weight_g"] for d in fwd["destinations"]}
    assert dests == {"ホテルA 本館厨房": 2500, "飲食店B": 2000, "小売C 鮮魚売場": 3000}
    assert {s["route"] for s in fwd["shipments"]} == {"丸魚", "加工品"}
    assert fwd["waste_g"] == 1500
    remaining = {x["lot"]["kind"]: x["lot"]["on_hand_g"] for x in fwd["remaining"]}
    assert remaining.get("byproduct") == 1000

    # 在庫：原料0、フィレ0、副産物1.000kg、廃棄1.500kgは廃棄実績
    assert S.lot_balance(conn, r["raw_lot"])["on_hand_g"] == 0
    assert S.lot_balance(conn, r["fillet_lot"])["on_hand_g"] == 0
    assert S.lot_balance(conn, r["byproduct_lot"])["on_hand_g"] == 1000
    assert [w["waste_g"] for w in S.waste_records(conn)] == [1500]

    # 逆方向：各納品書 → 注文 → 製品ロット → 加工 → 原料ロット → 仕入
    for s in slips:
        t = S.trace_shipment(conn, s["slip_no"])
        node = t["lines"][0]["origins"][0]["origin"]
        if node["processing"]:
            assert node["lot"]["id"] == r["fillet_lot"]
            assert node["processing"]["run"]["id"] == r["run"]
            node = node["processing"]["inputs"][0]["origin"]
        assert node["lot"]["id"] == r["raw_lot"]
        assert node["purchase"]["id"] == r["purchase_id"]
        assert t["lines"][0]["order_line"]["id"] in {l["id"] for l in r["lines"].values()}


# ---- 完成条件2：「2尾で受注、3.000kgで請求」・重量を再入力しない

def test_2_order_by_pieces_bill_by_measured_kg(conn):
    r = run_representative_deal(conn)
    line = conn.execute("SELECT * FROM order_lines WHERE id=?", (r["lines"]["retail"]["id"],)).fetchone()
    assert (line["order_qty"], line["order_unit"], line["billing_unit"]) == ("2", "尾", "kg")
    slip = S.get_shipment(conn, r["ships"]["retail"])
    sl = slip["lines"][0]
    assert sl["order_qty_text"] == "2尾"
    assert sl["count"] == 2 and sl["weight_g"] == 3000 and sl["billing_unit"] == "kg"
    assert sl["amount"] == 7200
    # 納品書の重量は計量記録そのもの（出荷確定時に重量入力の引数はない）
    w = conn.execute("SELECT w.net_weight_g FROM weighings w JOIN allocations a ON a.id=w.allocation_id "
                     "WHERE a.order_line_id=? AND w.superseded=0", (line["id"],)).fetchone()
    assert w["net_weight_g"] == sl["weight_g"]


def test_2b_amount_rounding_half_up_per_line():
    assert S.calc_amount("kg", 1234, 0, 3601) == 4444    # 4443.634 → 4444
    assert S.calc_amount("kg", 1500, 0, 1001) == 1502    # 1501.5 → 1502（四捨五入）
    assert S.calc_amount("尾", 9999, 3, 1800) == 5400


# ---- 完成条件3：1注文明細に複数ロット

def test_3_one_line_multiple_lots(conn):
    _, lot1 = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                            pieces=2, weight_g=2000, unit_price=1500)
    _, lot2 = S.create_provisional_purchase(conn, USER, supplier_id=2, product_id=1, arrival_date="2026-12-14",
                                            pieces=3, weight_g=3000, unit_price=1450)
    oid = S.create_order(conn, USER, customer_id=4, destination_id=5, delivery_date="2026-12-14", channel="TEL",
                         source_ref="TEL-TEST", lines=[{"product_id": 1, "order_qty": "4", "order_unit": "kg",
                                                         "billing_unit": "kg", "unit_price": 2400, "route": "whole"}])
    line_id = conn.execute("SELECT id FROM order_lines WHERE order_id=?", (oid,)).fetchone()[0]
    a1 = S.allocate(conn, USER, line_id, lot1, 1500)
    a2 = S.allocate(conn, USER, line_id, lot2, 2500)
    assert S.lot_balance(conn, lot1) == {"on_hand_g": 2000, "allocated_g": 1500, "available_g": 500}
    S.record_weighing(conn, USER, a1, 1480)   # 実測は割当と異なってよい
    S.record_weighing(conn, USER, a2, 2530)
    sid = S.confirm_shipment(conn, USER, oid)
    slip = S.get_shipment(conn, sid)
    sl = slip["lines"][0]
    assert sl["weight_g"] == 4010
    assert sl["amount"] == S.calc_amount("kg", 4010, 0, 2400) == 9624
    assert sorted((x["lot_id"], x["weight_g"]) for x in sl["lots"]) == sorted([(lot1, 1480), (lot2, 2530)])
    # 出荷量だけ在庫が減り、割当は消費済みとなり二重に減らない
    assert S.lot_balance(conn, lot1) == {"on_hand_g": 520, "allocated_g": 0, "available_g": 520}
    assert S.lot_balance(conn, lot2) == {"on_hand_g": 470, "allocated_g": 0, "available_g": 470}
    for lot, shipped in ((lot1, 1480), (lot2, 2530)):
        fwd = S.trace_lot_forward(conn, lot)
        assert [(s["destination_name"], s["weight_g"]) for s in fwd["shipments"]] == [("割烹D", shipped)]


def test_3b_one_lot_split_to_multiple_orders(conn):
    r = run_representative_deal(conn)
    fwd = S.trace_lot_forward(conn, r["fillet_lot"])
    assert sorted(s["weight_g"] for s in fwd["shipments"]) == [2000, 2500]


# ---- 完成条件4：再取込・再操作で二重計上しない

def test_4_reimport_and_reconfirm_do_not_double_count(conn):
    r = run_representative_deal(conn)
    first = S.import_purchase_csv(conn, USER, SAMPLE_PURCHASE, "sample.csv")
    assert first["matched"] == 1 and first["skipped"] == 0
    snapshot = (conn.execute("SELECT COUNT(*) FROM supplier_invoice_lines").fetchone()[0],
                conn.execute("SELECT COUNT(*), SUM(delta_g) FROM inventory_movements").fetchone()[:],
                sales_total(conn))
    second = S.import_purchase_csv(conn, USER, SAMPLE_PURCHASE, "sample.csv")
    assert second == {**second, "matched": 0, "unmatched": 0, "hold": 0, "skipped": 1, "discrepancies": 0}
    assert (conn.execute("SELECT COUNT(*) FROM supplier_invoice_lines").fetchone()[0],
            conn.execute("SELECT COUNT(*), SUM(delta_g) FROM inventory_movements").fetchone()[:],
            sales_total(conn)) == snapshot

    movements_before = conn.execute("SELECT COUNT(*) FROM inventory_movements").fetchone()[0]
    with pytest.raises(S.BusinessError, match="既に出荷確定済み"):
        S.confirm_shipment(conn, USER, r["lines"]["hotel"]["order_id"])
    assert conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM inventory_movements").fetchone()[0] == movements_before
    assert sales_total(conn) == 23400

    # 加工確定の再操作も拒否
    with pytest.raises(S.BusinessError, match="既に確定済み"):
        S.confirm_processing(conn, USER, r["run"])


def test_4b_double_post_from_screen(client):
    # 画面からの二重送信でも1件しか確定しない
    from kamewa.db import connect
    conn = connect(client.application.config["DATABASE"])
    run_representative_deal_prepare_only(conn)
    oid = order_line_by_dest(conn, "小売C 鮮魚売場")["order_id"]
    r1 = client.post(f"/shipping/{oid}/confirm", follow_redirects=True)
    r2 = client.post(f"/shipping/{oid}/confirm", follow_redirects=True)
    assert "納品書" in r1.get_data(as_text=True)
    assert "既に出荷確定済みです" in r2.get_data(as_text=True)
    assert conn.execute("SELECT COUNT(*) FROM shipments WHERE order_id=?", (oid,)).fetchone()[0] == 1
    conn.close()


def run_representative_deal_prepare_only(conn):
    _, raw = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                           pieces=6, weight_g=10000, unit_price=1500)
    a = S.allocate(conn, USER, order_line_by_dest(conn, "小売C 鮮魚売場")["id"], raw, 3000, 2)
    S.simulate_weighing(conn, USER, a)
    return raw


# ---- 完成条件5：仕入差異が出ても確定済み売上・追跡は変わらない

def _trace_signature(conn, raw_lot):
    fwd = S.trace_lot_forward(conn, raw_lot)
    return sorted((s["slip_no"], s["destination_name"], s["weight_g"]) for s in fwd["shipments"])


def test_5_purchase_differences_do_not_change_confirmed_sales(conn):
    r = run_representative_deal(conn)
    before_sig = _trace_signature(conn, r["raw_lot"])
    before_lines = [tuple(x) for x in conn.execute("SELECT * FROM shipment_lines ORDER BY id")]
    csv_text = ("仕入先コード,伝票番号,行番号,入荷日,商品コード,尾数,重量kg,確定単価,金額\n"
                "S001,NI-X,1,2026-12-14,BURI-W,6,10.050,1620,\n")
    res = S.import_purchase_csv(conn, USER, csv_text, "diff.csv")
    assert res["matched"] == 1 and res["discrepancies"] == 2
    kinds = {d["kind"] for d in S.list_discrepancies(conn, "open")}
    assert kinds == {"weight", "price"}
    assert [tuple(x) for x in conn.execute("SELECT * FROM shipment_lines ORDER BY id")] == before_lines
    assert sales_total(conn) == 23400
    assert _trace_signature(conn, r["raw_lot"]) == before_sig
    # 確定仕入は元ロットに紐づいたまま
    origin = S.lot_origin(conn, r["raw_lot"])
    assert origin["invoice_line"]["external_key"] == "S001|NI-X|1"
    assert origin["lot"]["lot_no"] == S.get_lot(conn, r["raw_lot"])["lot_no"]


def test_5b_conflict_is_held_without_touching_sales(conn):
    r = run_representative_deal(conn)
    csv_text = ("仕入先コード,伝票番号,行番号,入荷日,商品コード,尾数,重量kg,確定単価,金額\n"
                "S001,NI-Y,1,2026-12-14,BURI-W,6,9.000,1500,\n")
    res = S.import_purchase_csv(conn, USER, csv_text, "conflict.csv")
    assert res["hold"] == 1
    assert conn.execute("SELECT status FROM purchases WHERE id=?", (r["purchase_id"],)).fetchone()[0] == "hold"
    disc = S.list_discrepancies(conn, "open")
    assert [d["kind"] for d in disc] == ["conflict"]
    assert S.get_lot(conn, r["raw_lot"])["hold"] == 1
    assert sales_total(conn) == 23400 and len(S.list_shipments(conn)) == 3


def test_5c_ambiguous_match_requires_selection(conn):
    p1, _ = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                          pieces=6, weight_g=10000, unit_price=1500)
    p2, _ = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                          pieces=6, weight_g=10000, unit_price=1500)
    rows = S.preview_purchase_csv(conn, SAMPLE_PURCHASE)
    assert rows[0]["auto_purchase_id"] is None and len(rows[0]["candidates"]) == 2
    res = S.import_purchase_csv(conn, USER, SAMPLE_PURCHASE, "s.csv", {"0": str(p2)})
    assert res["matched"] == 1
    assert conn.execute("SELECT status FROM purchases WHERE id=?", (p2,)).fetchone()[0] == "confirmed"
    assert conn.execute("SELECT status FROM purchases WHERE id=?", (p1,)).fetchone()[0] == "provisional"


# ---- 完成条件6：在庫不足・計量漏れ・認証確認待ち・保留品を拒否し理由を表示

def test_6_rejections_service_level(conn):
    _, raw = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                           pieces=6, weight_g=10000, unit_price=1500, cert_status="pending")
    retail = order_line_by_dest(conn, "小売C 鮮魚売場")
    # 在庫不足（割当）
    with pytest.raises(S.BusinessError, match="在庫不足"):
        S.allocate(conn, USER, retail["id"], raw, 10001)
    a = S.allocate(conn, USER, retail["id"], raw, 3000, 2)
    # 計量漏れ
    with pytest.raises(S.BusinessError, match="計量漏れ"):
        S.confirm_shipment(conn, USER, retail["order_id"])
    # 在庫不足（実測が在庫を超える）
    other = S.create_order(conn, USER, customer_id=4, destination_id=5, delivery_date="2026-12-14", channel="WEB",
                           lines=[{"product_id": 1, "order_qty": "7", "order_unit": "kg", "billing_unit": "kg",
                                   "unit_price": 2000, "route": "whole"}])
    other_line = conn.execute("SELECT id FROM order_lines WHERE order_id=?", (other,)).fetchone()[0]
    b = S.allocate(conn, USER, other_line, raw, 7000)
    S.record_weighing(conn, USER, b, 7400)
    with pytest.raises(S.BusinessError, match="在庫不足"):
        S.confirm_shipment(conn, USER, other)
    # 認証指定に確認待ちロット
    S.amend_order_line(conn, USER, retail["id"], {"cert_required": "1"}, "得意先から認証指定の連絡")
    S.simulate_weighing(conn, USER, a)
    with pytest.raises(S.BusinessError, match="認証指定の注文に「確認待ち」"):
        S.confirm_shipment(conn, USER, retail["order_id"])
    S.set_lot_cert(conn, USER, raw, "not_applicable", "", "テスト")
    with pytest.raises(S.BusinessError, match="「非対象」"):
        S.confirm_shipment(conn, USER, retail["order_id"])
    S.set_lot_cert(conn, USER, raw, "confirmed", "証憑-架空-001", "証憑確認")
    # 保留品
    S.set_lot_hold(conn, USER, raw, True, "品質確認中")
    with pytest.raises(S.BusinessError, match="保留品"):
        S.confirm_shipment(conn, USER, retail["order_id"])
    S.set_lot_hold(conn, USER, raw, False, "確認完了")
    assert conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 0
    S.confirm_shipment(conn, USER, retail["order_id"])
    assert conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 1


def test_6b_rejection_reasons_shown_on_screen(client):
    from kamewa.db import connect
    conn = connect(client.application.config["DATABASE"])
    _, raw = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                           pieces=6, weight_g=10000, unit_price=1500)
    retail = order_line_by_dest(conn, "小売C 鮮魚売場")
    # 在庫不足（画面から割当）
    html = client.post(f"/order-lines/{retail['id']}/allocate", data={"lot_id": raw, "weight_kg": "12.000"},
                       follow_redirects=True).get_data(as_text=True)
    assert "在庫不足" in html
    client.post(f"/order-lines/{retail['id']}/allocate", data={"lot_id": raw, "weight_kg": "3.000", "count": "2"})
    # 計量漏れ
    html = client.post(f"/shipping/{retail['order_id']}/confirm", follow_redirects=True).get_data(as_text=True)
    assert "計量漏れ" in html
    # 認証確認待ち
    S.amend_order_line(conn, USER, retail["id"], {"cert_required": "1"}, "認証指定")
    alloc = conn.execute("SELECT id FROM allocations WHERE order_line_id=?", (retail["id"],)).fetchone()[0]
    client.post(f"/allocations/{alloc}/simulate")
    html = client.post(f"/shipping/{retail['order_id']}/confirm", follow_redirects=True).get_data(as_text=True)
    assert "認証指定の注文に「確認待ち」" in html
    assert conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 0
    conn.close()


# ---- その他の業務ルール

def test_processing_unexplained_variance_blocked(conn):
    _, raw = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                           weight_g=10000, unit_price=1500)
    run = S.create_processing_draft(conn, USER, inputs=[{"lot_id": raw, "weight_g": 7000}],
                                    outputs=[{"kind": "product", "product_id": 2, "weight_g": 4500}], waste_g=1500)
    with pytest.raises(S.BusinessError, match="差の理由"):
        S.confirm_processing(conn, USER, run)
    assert S.lot_balance(conn, raw)["on_hand_g"] == 10000
    run2 = S.create_processing_draft(conn, USER, inputs=[{"lot_id": raw, "weight_g": 7000}],
                                     outputs=[{"kind": "product", "product_id": 2, "weight_g": 4500}], waste_g=1500,
                                     variance_reason="ドリップ・計量誤差")
    S.confirm_processing(conn, USER, run2)
    assert S.lot_balance(conn, raw)["on_hand_g"] == 3000


def test_processing_cannot_consume_allocated_stock(conn):
    _, raw = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                           weight_g=10000, unit_price=1500)
    S.allocate(conn, USER, order_line_by_dest(conn, "小売C 鮮魚売場")["id"], raw, 3000, 2)
    run = S.create_processing_draft(conn, USER, inputs=[{"lot_id": raw, "weight_g": 8000}],
                                    outputs=[{"kind": "product", "product_id": 2, "weight_g": 8000}])
    with pytest.raises(S.BusinessError, match="在庫不足"):
        S.confirm_processing(conn, USER, run)


def test_order_rules_and_audit(conn):
    with pytest.raises(S.BusinessError, match="FAX受注は元伝票"):
        S.create_order(conn, USER, customer_id=1, destination_id=1, delivery_date="2026-12-14", channel="FAX",
                       lines=[{"product_id": 2, "order_qty": "10", "order_unit": "kg", "billing_unit": "kg",
                               "unit_price": 3600, "route": "process"}])
    line = order_line_by_dest(conn, "飲食店B")
    with pytest.raises(S.BusinessError, match="訂正理由"):
        S.amend_order_line(conn, USER, line["id"], {"order_qty": "2.2"}, "")
    S.amend_order_line(conn, USER, line["id"], {"order_qty": "2.2"}, "先方より電話で増量")
    h = S.entity_audit(conn, "order_line", line["id"])[-1]
    assert conn.execute("SELECT order_qty FROM order_lines WHERE id=?", (line["id"],)).fetchone()[0] == "2.2"
    oid = S.create_order(conn, USER, customer_id=4, destination_id=5, delivery_date="2026-12-15", channel="TEL",
                         lines=[{"product_id": 1, "order_qty": "10", "order_unit": "尾", "billing_unit": "kg",
                                 "unit_price": 2400, "route": "whole"}])
    assert conn.execute("SELECT order_qty FROM order_lines WHERE order_id=?", (oid,)).fetchone()[0] == "10"
    assert h["reason"] == "先方より電話で増量" and '"order_qty": "2"' in h["before_json"] and '"2.2"' in h["after_json"]


def test_confirmed_slip_cannot_be_overwritten(conn):
    run_representative_deal(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE shipment_lines SET amount=0")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM shipments")
    line = order_line_by_dest(conn, "ホテルA 本館厨房")
    with pytest.raises(S.BusinessError, match="出荷確定済み"):
        S.amend_order_line(conn, USER, line["id"], {"unit_price": "1"}, "改ざん")


def test_order_csv_import_is_idempotent(conn):
    from conftest import ROOT
    text = (ROOT / "sample_data" / "orders_sample.csv").read_text(encoding="utf-8")
    r1 = S.import_orders_csv(conn, USER, text)
    assert len(r1["created"]) == 3
    fax = conn.execute("SELECT * FROM orders WHERE external_ref='CSV:FAX-20261214-0031'").fetchone()
    assert fax["channel"] == "FAX" and fax["source_ref"] == "FAX-20261214-0031"
    assert conn.execute("SELECT COUNT(*) FROM order_lines WHERE order_id=?", (fax["id"],)).fetchone()[0] == 2
    r2 = S.import_orders_csv(conn, USER, text)
    assert r2["created"] == [] and len(r2["skipped"]) == 3
