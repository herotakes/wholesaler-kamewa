"""業務拡張の検証：買付計画、原価・粗利と値決め、CoC証書、欠品・代替、風袋、配送・返品、保管、数量収支、指標。"""
import pytest

from conftest import ROOT, USER, order_line_by_dest, run_representative_deal, sales_total
from kamewa import fax as F
from kamewa import ops as O
from kamewa import services as S
from kamewa.ocr import DemoOcrAdapter

DAY = "2026-12-14"


def pid(conn, code):
    return conn.execute("SELECT id FROM products WHERE code=?", (code,)).fetchone()[0]


def sid(conn, code):
    return conn.execute("SELECT id FROM suppliers WHERE code=?", (code,)).fetchone()[0]


# ---- 買付計画：前夜受注 → 必要原料と買付量

def test_buying_plan_from_overnight_orders(conn):
    plan = O.buying_plan(conn, DAY)
    buri = next(g for g in plan if g["raw"] and g["raw"]["code"] == "BURI-W")
    needs = sorted(i["need_g"] for i in buri["items"])
    # 小売C 2尾×1.5kg、ホテルA 2.5kg÷64%、飲食店B 2.0kg÷64%
    assert needs == [3000, 3125, 3907]
    assert buri["need_g"] == 10032 and buri["buy_g"] == 10032 and buri["buy_pieces"] == 7
    # 10kgを仮入荷すると、買付必要量は残り0.032kgに減る
    S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=pid(conn, "BURI-W"), arrival_date=DAY,
                                  pieces=6, weight_g=10000, unit_price=1500)
    buri = next(g for g in O.buying_plan(conn, DAY) if g["raw"] and g["raw"]["code"] == "BURI-W")
    assert buri["stock_g"] == 10000 and buri["buy_g"] == 32
    assert "買付必要量kg" in O.buying_csv(conn, DAY)


# ---- 原価・粗利：仕入確定で原価だけ更新され、売上は変わらない

def test_cost_and_margin_follow_purchase_confirmation(conn):
    r = run_representative_deal(conn)
    m = O.margin_report(conn, DAY, DAY)
    assert m["total"]["sales"] == 23400
    assert m["total"]["cost"] == 15000          # 原料10kg×1,500円。副産物は0円評価で全量を製品へ配分
    assert m["total"]["margin"] == 8400
    assert all(g["provisional"] for g in m["by_customer"])
    fillet = O.lot_unit_cost(conn, r["fillet_lot"])
    assert round(fillet["per_kg"]) == 2333 and fillet["provisional"]

    S.import_purchase_csv(conn, USER, (ROOT / "sample_data" / "purchase_confirmed_sample.csv").read_text(encoding="utf-8"))
    m2 = O.margin_report(conn, DAY, DAY)
    assert m2["total"]["sales"] == 23400 == sales_total(conn)   # 確定売上は不変
    assert m2["total"]["cost"] == 15500                          # 確定単価1,550円で原価だけ更新
    assert not any(g["provisional"] for g in m2["by_customer"])


def test_labor_minutes_are_added_to_product_cost(conn):
    _, raw = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=pid(conn, "BURI-W"), arrival_date=DAY,
                                           weight_g=7000, unit_price=1500)
    run = S.create_processing_draft(conn, USER, inputs=[{"lot_id": raw, "weight_g": 7000}],
                                    outputs=[{"kind": "product", "product_id": pid(conn, "BURI-F"), "weight_g": 4500}],
                                    waste_g=2500, labor_minutes=30, operator="加工担当 佐藤")
    S.confirm_processing(conn, USER, run)
    lot = conn.execute("SELECT lot_id FROM processing_outputs WHERE run_id=?", (run,)).fetchone()[0]
    c = O.lot_unit_cost(conn, lot)
    assert c["labor_yen"] == 1500 and round(c["per_kg"]) == round((10500 + 1500) / 4.5)


def test_reprice_before_shipment_requires_reason(conn):
    line = order_line_by_dest(conn, "ホテルA 本館厨房")
    with pytest.raises(S.BusinessError, match="理由"):
        O.reprice(conn, USER, line["id"], 3800, "")
    O.reprice(conn, USER, line["id"], 3800, "当日相場")
    h = S.entity_audit(conn, "order_line", line["id"])[-1]
    assert h["reason"] == "値決め：当日相場" and '"unit_price": 3600' in h["before_json"] and '"unit_price": 3800' in h["after_json"]


# ---- CoC：証書の有効期限・対象品目・自社作業範囲

def test_cert_requires_valid_supplier_certificate(conn):
    # 期限切れ証書の仕入先（S002）からは「区分確認済み」で登録できない
    with pytest.raises(S.BusinessError, match="有効な証書"):
        S.create_provisional_purchase(conn, USER, supplier_id=sid(conn, "S002"), product_id=pid(conn, "BURI-W"),
                                      arrival_date=DAY, weight_g=5000, unit_price=1500, cert_status="confirmed",
                                      cert_evidence_ref="伝票表示")
    _, lot2 = S.create_provisional_purchase(conn, USER, supplier_id=sid(conn, "S002"), product_id=pid(conn, "BURI-W"),
                                            arrival_date=DAY, weight_g=5000, unit_price=1500)
    with pytest.raises(S.BusinessError, match="有効かつ対象品目を含む証書がない"):
        S.set_lot_cert(conn, USER, lot2, "confirmed", "口頭で確認", "電話で確認")
    # 証憑参照なしでは確認済みにできない
    _, lot1 = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=pid(conn, "BURI-W"), arrival_date=DAY,
                                            weight_g=10000, unit_price=1500)
    with pytest.raises(S.BusinessError, match="証憑参照"):
        S.set_lot_cert(conn, USER, lot1, "confirmed", "", "確認")
    S.set_lot_cert(conn, USER, lot1, "confirmed", "仕入伝票 MEL表示", "伝票で確認")
    assert S.get_lot(conn, lot1)["cert_id"] is not None


def test_processed_lot_inherits_cert_only_within_own_coc_scope(conn):
    _, raw = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=pid(conn, "BURI-W"), arrival_date=DAY,
                                           weight_g=10000, unit_price=1500, cert_status="confirmed",
                                           cert_evidence_ref="仕入伝票 MEL表示")
    ok = S.create_processing_draft(conn, USER, inputs=[{"lot_id": raw, "weight_g": 5000}],
                                   outputs=[{"kind": "product", "product_id": pid(conn, "BURI-F"), "weight_g": 3200}],
                                   waste_g=1800, operation="フィレ")
    S.confirm_processing(conn, USER, ok)
    out = S.get_lot(conn, conn.execute("SELECT lot_id FROM processing_outputs WHERE run_id=?", (ok,)).fetchone()[0])
    assert out["cert_status"] == "confirmed" and out["cert_id"]
    ng = S.create_processing_draft(conn, USER, inputs=[{"lot_id": raw, "weight_g": 5000}],
                                   outputs=[{"kind": "product", "product_id": pid(conn, "BURI-F"), "weight_g": 3200}],
                                   waste_g=1800, operation="その他")
    S.confirm_processing(conn, USER, ng)
    out2 = S.get_lot(conn, conn.execute("SELECT lot_id FROM processing_outputs WHERE run_id=?", (ng,)).fetchone()[0])
    assert out2["cert_status"] == "pending" and "対象作業" in out2["cert_evidence_ref"]


def test_cert_required_shipment_checks_certificate_on_delivery_date(conn):
    _, raw = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=pid(conn, "BURI-W"), arrival_date=DAY,
                                           weight_g=10000, unit_price=1500, cert_status="confirmed",
                                           cert_evidence_ref="仕入伝票 MEL表示")
    retail = order_line_by_dest(conn, "小売C 鮮魚売場")
    S.amend_order_line(conn, USER, retail["id"], {"cert_required": "1"}, "認証指定")
    a = S.allocate(conn, USER, retail["id"], raw, 3000, 2)
    S.simulate_weighing(conn, USER, a)
    cert = conn.execute("SELECT id FROM certificates WHERE cert_no='DEMO-MEL-S001'").fetchone()[0]
    O.set_certificate_suspended(conn, USER, cert, True, "認証機関から一時停止の通知（検証）")
    with pytest.raises(S.BusinessError, match="一時停止"):
        S.confirm_shipment(conn, USER, retail["order_id"])
    O.set_certificate_suspended(conn, USER, cert, False, "停止解除")
    sid_ = S.confirm_shipment(conn, USER, retail["order_id"])
    assert "認証区分確認済み（MEL・検証用表示）" in S.get_shipment(conn, sid_)["lines"][0]["product_name"]


# ---- 欠品・代替・風袋

def test_shortage_substitution_and_tare(conn):
    oid = S.create_order(conn, USER, customer_id=4, destination_id=5, delivery_date=DAY, channel="TEL", lines=[
        {"product_id": pid(conn, "TAI-F"), "order_qty": "1", "order_unit": "kg", "billing_unit": "kg", "unit_price": 3800,
         "route": "process"},
        {"product_id": pid(conn, "TAI-W"), "order_qty": "2", "order_unit": "尾", "billing_unit": "尾", "unit_price": 1800,
         "route": "whole"}])
    fillet_line, whole_line = [l["id"] for l in S.get_order(conn, oid)["lines"]]
    _, tai = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=pid(conn, "TAI-W"), arrival_date=DAY,
                                           pieces=4, weight_g=4000, unit_price=1200)
    # フィレの在庫がない → 丸のマダイで代替（理由がなければ拒否）
    with pytest.raises(S.BusinessError, match="代替理由"):
        S.allocate(conn, USER, fillet_line, tai, 1000, 1)
    line = S.get_order_line(conn, fillet_line)
    assert tai in [c["id"] for c in O.substitute_candidates(conn, line)]
    a1 = S.allocate(conn, USER, fillet_line, tai, 1000, 1, substitute_reason="フィレ欠品。丸で納品、得意先了承")
    a2 = S.allocate(conn, USER, whole_line, tai, 2000, 2)
    S.record_weighing(conn, USER, a1, count=1, gross_g=1180, tare_g=150)        # 総重量−風袋
    assert S.current_weighing(conn, a1)["net_weight_g"] == 1030
    with pytest.raises(S.BusinessError, match="風袋以下"):
        S.record_weighing(conn, USER, a2, count=2, gross_g=100, tare_g=150)
    S.record_weighing(conn, USER, a2, count=2, gross_g=2150, tare_g=150)
    slip = S.get_shipment(conn, S.confirm_shipment(conn, USER, oid))
    assert "代替品：マダイ" in slip["lines"][0]["product_name"] and slip["lines"][0]["weight_g"] == 1030
    # 欠品の記録
    S.cancel_order_line(conn, USER, order_line_by_dest(conn, "飲食店B")["id"], "入荷なし", kind="欠品")
    k = O.kpis(conn, DAY, DAY)
    assert k["shortage"]["count"] == 1 and k["substitution"]["count"] == 1


# ---- 配送・受領・返品

def test_delivery_and_returns_keep_original_slip(conn):
    r = run_representative_deal(conn)
    hotel_ship = r["ships"]["hotel"]
    d = O.delivery_for(conn, hotel_ship)
    assert d["route_code"] == "R1" and d["status"] == "loaded"
    O.mark_delivered(conn, USER, hotel_ship, "08:15", "ホテルA 検収担当")
    assert O.delivery_for(conn, hotel_ship)["late"] is True
    with pytest.raises(S.BusinessError, match="納品済み"):
        O.assign_route(conn, USER, hotel_ship, 2)

    slip = S.get_shipment(conn, hotel_ship)
    line = slip["lines"][0]
    lot = line["lots"][0]["lot_id"]
    with pytest.raises(S.BusinessError, match="残り"):
        O.create_return(conn, USER, line["id"], lot, 3000, 0, "dispose", "多すぎ")
    O.create_return(conn, USER, line["id"], lot, 500, 0, "dispose", "身割れ")
    assert S.get_shipment(conn, hotel_ship)["total_amount"] == 9000            # 元の納品書は不変
    m = O.margin_report(conn, DAY, DAY)
    assert m["total"]["sales"] == 23400 - 1800 and m["total"]["returns"] == 1800
    assert "-1800" in S.sales_csv(conn)

    # 丸魚の返品を在庫に戻すと、元ロットの在庫が増える
    retail = S.get_shipment(conn, r["ships"]["retail"])["lines"][0]
    before = S.lot_balance(conn, r["raw_lot"])["on_hand_g"]
    O.create_return(conn, USER, retail["id"], r["raw_lot"], 1500, 1, "restock", "1尾キャンセル（未開封）")
    assert S.lot_balance(conn, r["raw_lot"])["on_hand_g"] == before + 1500
    fwd = S.trace_lot_forward(conn, r["raw_lot"])
    assert any(x["lot"]["id"] == r["raw_lot"] for x in fwd["remaining"])
    k = O.kpis(conn, DAY, DAY)
    assert k["returns"]["count"] == 2 and k["late"]["count"] == 1


# ---- 保管・数量収支

def test_storage_operations_and_mass_balance(conn):
    r = run_representative_deal(conn)
    O.move_lot(conn, USER, r["byproduct_lot"], "冷凍庫B-2", "アラは冷凍保管")
    assert S.get_lot(conn, r["byproduct_lot"])["location"] == "冷凍庫B-2"
    with pytest.raises(S.BusinessError, match="割当可能量"):
        O.dispose(conn, USER, r["byproduct_lot"], 1200, "多すぎ")
    O.dispose(conn, USER, r["byproduct_lot"], 200, "見切り")
    delta, warning = O.stocktake(conn, USER, r["byproduct_lot"], 750, "棚卸で実測")
    assert delta == -50 and warning is None
    b = O.mass_balance(conn, DAY, DAY)
    assert all(row["check"] for row in b["rows"])
    assert b["processing_waste_g"] == 1500
    rows = {row["product"]: row for row in b["rows"]}
    assert rows["ブリ"]["receive"] == 10000 and rows["ブリ"]["process_in"] == -7000 and rows["ブリ"]["ship"] == -3000
    assert rows["ブリ フィレ"]["process_out"] == 4500 and rows["ブリ フィレ"]["closing"] == 0
    assert rows["ブリ アラ"]["dispose"] == -200 and rows["ブリ アラ"]["stocktake"] == -50 and rows["ブリ アラ"]["closing"] == 750


def test_fifo_order_and_leftovers(conn):
    _, old = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=pid(conn, "BURI-W"), arrival_date="2026-12-12",
                                           weight_g=3000, unit_price=1400)
    _, new = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=pid(conn, "BURI-W"), arrival_date=DAY,
                                           weight_g=3000, unit_price=1500)
    lots = O.fifo_lots(conn, pid(conn, "BURI-W"))
    assert [l["id"] for l in lots][:2] == [old, new] and lots[0]["age_days"] == 2
    assert [l["id"] for l in O.leftover_lots(conn)] == [old]


# ---- OCR精度・指標の画面

def test_ocr_metrics_and_screens(conn, client, tmp_path):
    demo = DemoOcrAdapter(ROOT / "sample_data" / "fax" / "demo_manifest.json")
    _, fid = F.upload_fax(conn, USER, tmp_path, "fax_B_order.png",
                          (ROOT / "sample_data" / "fax" / "fax_B_order.png").read_bytes(), demo)
    l1, l2, _ = F.get_fax(conn, fid)["lines"]
    F.save_review(conn, USER, fid, {}, {l1["id"]: {"product_id": pid(conn, "BURI-F"), "route": "process", "order_unit": "尾",
                                                   "billing_unit": "kg", "unit_price": "3600"},
                                       l2["id"]: {"order_qty": "2"}})
    F.approve(conn, USER, fid, True)
    m = O.ocr_metrics(conn)["demo"]
    assert m["lines"] == 3 and m["edited_lines"] == 2
    assert {f["label"]: round(f["rate"]) for f in m["fields"]}["数量"] == 67

    for url in ["/", "/buying", "/buying.csv", "/tags", "/deliveries", "/reports", "/balance", "/certs",
                "/order-lines/1/allocate", "/purchases/new", "/processing/new", "/shipping/1", "/lots"]:
        assert client.get(url).status_code == 200, url
    html = client.get("/").get_data(as_text=True)
    assert "買付 <b>03:30</b>" in html and "分荷・加工 <b>05:00</b>" in html
    assert "荷札" in client.get("/tags").get_data(as_text=True)


def test_new_forms_through_screens(client):
    """新しい画面のフォームを実際に送信して通す（名前の不一致などを検出）。"""
    from kamewa.db import connect
    conn = connect(client.application.config["DATABASE"])
    post = lambda url, data: client.post(url, data=data, follow_redirects=True).get_data(as_text=True)
    html = post("/purchases/new", {"supplier_id": "1", "product_id": "1", "arrival_date": DAY, "pieces": "6",
                                   "weight_kg": "10.000", "unit_price": "1500", "cert_status": "confirmed",
                                   "cert_evidence_ref": "仕入伝票 MEL表示", "origin_area": "架空県沖", "production": "養殖",
                                   "arrival_temp_c": "2.5", "location": "冷蔵庫A-1"})
    assert "R-20261214-001" in html and "架空県沖" in html and "冷蔵庫A-1" in html and "DEMO-MEL-S001" in html
    raw = conn.execute("SELECT id FROM lots WHERE lot_no='R-20261214-001'").fetchone()[0]
    retail = order_line_by_dest(conn, "小売C 鮮魚売場")
    assert "ロットを割り当てました" in post(f"/order-lines/{retail['id']}/allocate", {"lot_id": raw, "weight_kg": "3.000", "count": "2"})
    alloc = conn.execute("SELECT id FROM allocations WHERE order_line_id=?", (retail["id"],)).fetchone()[0]
    html = post(f"/allocations/{alloc}/weigh", {"gross_kg": "3.250", "tare_kg": "0.250", "count": "2"})
    assert "総重量 3.250 − 風袋 0.250" in html
    html = post(f"/order-lines/{retail['id']}/reprice", {"unit_price": "2500", "reason": "当日相場"})
    assert "単価を変更しました" in html
    assert "2,500円/kg" in client.get(f"/shipping/{retail['order_id']}").get_data(as_text=True)
    html = post(f"/shipping/{retail['order_id']}/confirm", {})
    slip_no = conn.execute("SELECT slip_no FROM shipments").fetchone()[0]
    assert "7,500円" in html                                     # 3.000kg × 2,500円
    post(f"/slips/{slip_no}/deliver", {"received_time": "06:50", "received_by": "売場担当"})
    assert "納品済 06:50" in client.get(f"/slips/{slip_no}").get_data(as_text=True)
    line_id = conn.execute("SELECT id FROM shipment_lines").fetchone()[0]
    html = post(f"/slips/{slip_no}/return", {"shipment_line_id": line_id, "lot_id": raw, "weight_kg": "1.500", "count": "1",
                                             "disposition": "restock", "reason": "1尾返品"})
    assert "返品伝票を作成しました" in html and "−3,750円" in html
    assert "冷凍庫" in post(f"/lots/{raw}/move", {"location": "冷凍庫B-1"})
    assert "棚卸を記録しました" in post(f"/lots/{raw}/stocktake", {"counted_kg": "8.400", "reason": "実測"})
    assert "見切り・廃棄を記録しました" in post(f"/lots/{raw}/dispose", {"weight_kg": "0.400", "reason": "鮮度落ち"})
    assert "証書を登録しました" in post("/certs", {"holder": "supplier", "supplier_id": "2", "scheme": "ASC",
                                              "cert_no": "DEMO-ASC-0009", "valid_from": "2026-01-01",
                                              "valid_to": "2027-01-01", "scope_products": "*"})
    html = client.get("/balance").get_data(as_text=True)
    assert "不一致" not in html and "一致" in html
    html = client.get("/reports").get_data(as_text=True)
    assert "顧客別" in html and "納品遅延率" in html
    conn.close()
