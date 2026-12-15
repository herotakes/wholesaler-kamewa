"""代表取引を画面（HTTP）操作だけで通す。READMEのデモ手順と同じ順序。"""
import html as h
import re

from kamewa.db import connect


def text(resp):
    return resp.get_data(as_text=True)


def test_representative_deal_through_screens(client):
    db = connect(client.application.config["DATABASE"])
    q = lambda sql, *a: db.execute(sql, a).fetchone()

    # 0. ホーム：今日の受注3件
    html = text(client.get("/"))
    assert all(f"O-20261214-00{i}" in html for i in (1, 2, 3))
    assert "FAX-20261213-0012" in html

    # 1. 仮仕入・入荷
    html = text(client.post("/purchases/new", data={
        "supplier_id": "1", "product_id": "1", "arrival_date": "2026-12-14", "pieces": "6", "weight_kg": "10.000",
        "unit_price": "1500", "cert_status": "pending"}, follow_redirects=True))
    assert "入荷ロット R-20261214-001 を発行しました" in html
    raw = q("SELECT id FROM lots WHERE lot_no='R-20261214-001'")[0]

    lines = {r["name"]: r for r in db.execute(
        "SELECT d.name, l.id, l.order_id FROM order_lines l JOIN orders o ON o.id=l.order_id "
        "JOIN destinations d ON d.id=o.destination_id")}
    retail, hotel, rest = lines["小売C 鮮魚売場"], lines["ホテルA 本館厨房"], lines["飲食店B"]

    # 2. 分荷：小売Cへ丸魚 3.000kg / 2尾
    html = text(client.post(f"/order-lines/{retail['id']}/allocate",
                            data={"lot_id": raw, "weight_kg": "3.000", "count": "2"}, follow_redirects=True))
    assert "ロットを割り当てました" in html

    # 3. 加工：7.000kg → フィレ4.500 / アラ1.000 / 廃棄1.500
    html = text(client.post("/processing/new", data={
        "in0_lot_id": raw, "in0_kg": "7.000",
        "out0_kind": "product", "out0_product_id": "2", "out0_kg": "4.500",
        "out1_kind": "byproduct", "out1_product_id": "3", "out1_kg": "1.000",
        "waste_kg": "1.500", "instruction": "フィレ"}, follow_redirects=True))
    assert "下書き保存" in html
    run_id = q("SELECT id FROM processing_runs")[0]
    html = text(client.post(f"/processing/{run_id}/confirm", follow_redirects=True))
    assert "P-20261214-001" in html and "B-20261214-001" in html
    fillet = q("SELECT id FROM lots WHERE lot_no='P-20261214-001'")[0]

    # 4. 分荷：ホテルA 2.500 / 飲食店B 2.000（同じ製品ロットを分ける）
    for line, kg in ((hotel, "2.500"), (rest, "2.000")):
        assert "ロットを割り当てました" in text(client.post(
            f"/order-lines/{line['id']}/allocate", data={"lot_id": fillet, "weight_kg": kg}, follow_redirects=True))

    # 5. 計量（模擬はかり）→ 出荷確定
    slips = {}
    for name, line in (("hotel", hotel), ("rest", rest), ("retail", retail)):
        alloc = q("SELECT id FROM allocations WHERE order_line_id=?", line["id"])[0]
        html = text(client.post(f"/allocations/{alloc}/simulate", follow_redirects=True))
        assert "模擬はかりの値を記録しました" in html and "出荷確定できない理由" not in html
        html = text(client.post(f"/shipping/{line['order_id']}/confirm", follow_redirects=True))
        slips[name] = re.search(r"納品書 (DN-\d{8}-\d{3}) を発行しました", html).group(1)
        assert "デモ" in html

    # 6. 納品書の期待値
    assert "9,000円" in text(client.get(f"/slips/{slips['hotel']}"))
    assert "7,200円" in text(client.get(f"/slips/{slips['rest']}"))
    retail_slip = text(client.get(f"/slips/{slips['retail']}"))
    assert "2尾" in retail_slip and "3.000" in retail_slip and "7,200円" in retail_slip
    assert 'id="sales-total">23,400円' in text(client.get("/slips"))
    csv_text = text(client.get("/sales.csv"))
    assert csv_text.count("デモ・税抜") == 3

    # 7. 追跡：原料ロット → 3納品先、副産物在庫・廃棄
    html = text(client.get(f"/lots/{raw}"))
    for dest in ("ホテルA 本館厨房", "飲食店B", "小売C 鮮魚売場"):
        assert dest in html
    assert "出荷先 3 件" in html and "B-20261214-001" in html
    assert "1.500" in text(client.get("/lots"))  # 廃棄実績
    # 納品書 → 原料ロット・仕入
    html = text(client.get(f"/trace/shipment/{slips['hotel']}"))
    assert "P-20261214-001" in html and "R-20261214-001" in html and "PP-20261214-001" in html
    assert "確定明細 未着" in html

    # 8. 確定仕入CSV（見本）を取込 → 単価差を確認一覧へ。売上は不変
    html = text(client.post("/purchases/import", data={"use_sample": "1"}))
    assert "一意に一致" in html
    csv_hidden = re.search(r'name="csv_text" value="([^"]*)"', html).group(1)
    form = {"commit": "1", "csv_text": h.unescape(csv_hidden), "filename": "purchase_confirmed_sample.csv"}
    sel = re.search(r'name="(sel_\d+)"', html).group(1)
    pid = q("SELECT id FROM purchases")[0]
    form[sel] = str(pid)
    html = text(client.post("/purchases/import", data=form, follow_redirects=True))
    assert "照合 1件" in html and "差異 1件" in html and "単価差" in html
    assert 'id="sales-total">23,400円' in text(client.get("/slips"))
    # 再取込はスキップ
    html = text(client.post("/purchases/import", data=form, follow_redirects=True))
    assert "スキップ 1件" in html
    db.close()


def test_all_pages_render_after_deal(client):
    test_representative_deal_through_screens(client)
    for url in ["/", "/orders", "/orders/1", "/purchases", "/lots", "/lots/1", "/lots/2", "/lots/3", "/allocation",
                "/processing", "/processing/1", "/shipping", "/shipping/1", "/slips", "/trace", "/audit",
                "/trace?q=R-20261214-001", "/trace?q=O-20261214-001"]:
        r = client.get(url, follow_redirects=True)
        assert r.status_code == 200, url
