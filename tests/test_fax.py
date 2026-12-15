"""FAX受注（AI-OCR）の検証：複数明細・得意先略称・尾とkgの混在・判読できない数量・訂正FAX・同じFAXの再取込。"""
import io
import json
import re
import urllib.error

import pytest

from conftest import ROOT, USER
from kamewa import fax as F
from kamewa import services as S
from kamewa.ocr import ClaudeOcrAdapter, DemoOcrAdapter, OcrError, get_adapter

FAX_DIR = ROOT / "sample_data" / "fax"
CHECKER = "受注担当 山田"


@pytest.fixture
def demo():
    return DemoOcrAdapter(FAX_DIR / "demo_manifest.json")


@pytest.fixture
def updir(tmp_path):
    return tmp_path / "fax_uploads"


def upload(conn, updir, adapter, name, force=False, user=USER):
    return F.upload_fax(conn, user, updir, name, (FAX_DIR / name).read_bytes(), adapter, force=force)


def product_id(conn, code):
    return conn.execute("SELECT id FROM products WHERE code=?", (code,)).fetchone()[0]


def approve_fax_a(conn, updir, demo):
    kind, fid = upload(conn, updir, demo, "fax_A_order.pdf")
    assert kind == "created"
    return fid, F.approve(conn, CHECKER, fid, original_checked=True)


# ---- 複数明細・得意先独自の略称・尾とkgの混在 → 承認した注文が再入力なしで買付・分荷へ

def test_multi_line_alias_and_mixed_units_flow_to_allocation(conn, updir, demo):
    kind, fid = upload(conn, updir, demo, "fax_A_order.pdf")
    doc = F.get_fax(conn, fid)
    assert doc["ocr_mode"] == "demo" and doc["ocr_status"] == "done" and len(doc["lines"]) == 4
    assert doc["customer_name"] == "飲食店B（架空）" and doc["destination_name"] == "飲食店B"
    assert doc["delivery_date"] == "2026-12-15"
    assert any("年の記載がない" in i["text"] for i in doc["header_issues"])
    # 原本との照合チェックがなければ承認できない
    with pytest.raises(S.BusinessError, match="原本と明細を照合"):
        F.approve(conn, CHECKER, fid, original_checked=False)
    assert F.review_problems(conn, fid, True) == []
    order_id = F.approve(conn, CHECKER, fid, original_checked=True)

    order = S.get_order(conn, order_id)
    assert order["channel"] == "FAX" and order["source_ref"] == doc["fax_no"]
    got = [(l["product_code"], l["order_qty"], l["order_unit"], l["billing_unit"], l["unit_price"], l["route"],
            l["process_instruction"]) for l in order["lines"]]
    assert got == [
        ("BURI-F", "2", "kg", "kg", 3600, "process", "半身・皮付き"),   # 得意先略称「B半」
        ("TAI-W", "3", "尾", "尾", 1800, "whole", "丸のまま"),          # 「鯛」→マダイ
        ("BURI-W", "2", "尾", "kg", 2400, "whole", "丸・kgで請求"),     # 2尾で受注・kg請求
        ("TAI-F", "1.5", "kg", "kg", 3800, "process", ""),              # 「真鯛フィレ 1.5キロ」
    ]
    assert F.get_fax(conn, fid)["approved_by"] == CHECKER

    # 再入力なしで分荷へ：受注明細がそのまま分荷待ちに載り、入荷ロットを割り当てられる
    waiting = {l["id"] for l in S.open_lines(conn)}
    assert {l["id"] for l in order["lines"]} <= waiting
    buri_line = order["lines"][2]
    _, lot = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=product_id(conn, "BURI-W"),
                                           arrival_date="2026-12-15", pieces=4, weight_g=6000, unit_price=1500)
    S.allocate(conn, USER, buri_line["id"], lot, 3000, 2)
    assert S.lot_balance(conn, lot)["allocated_g"] == 3000


# ---- 「ブリ 半身」の候補提示、単位「本」は推測しない、判読できない数量

def test_hanmi_candidates_unknown_unit_and_illegible_quantity(conn, updir, demo):
    _, fid = upload(conn, updir, demo, "fax_B_order.png")
    doc = F.get_fax(conn, fid)
    l1, l2, l3 = doc["lines"]
    # ブリ 半身：魚種と加工指定の候補を出し、自動では決めない
    assert l1["product_id"] is None
    cand = [(c["product_id"], c["route"], c["instruction"]) for c in l1["candidates"]]
    assert (product_id(conn, "BURI-F"), "process", "半身") in cand
    assert (product_id(conn, "BURI-W"), "process", "半身に加工") in cand
    # 単位「本」は登録単位に対応づけない（数量1は読めている）
    assert l1["order_qty"] == "1" and l1["order_unit"] is None
    assert any("単位「本」" in i["text"] for i in l1["issues"])
    # 判読できない数量は空欄のまま、原因を表示
    assert l2["order_qty"] is None and l2["order_unit"] == "尾"
    assert any("にじんで判読できない" in i["text"] for i in l2["issues"])
    # 割烹D独自の略称「D切」
    assert l3["product_id"] == product_id(conn, "BURI-F") and l3["process_instruction"] == "切身用ロイン"

    problems = F.review_problems(conn, fid, True)
    assert any("1行目" in p and "商品が未確定" in p for p in problems)
    assert any("1行目" in p and "単位が未確定" in p for p in problems)
    assert any("2行目" in p and "数量が未確定" in p for p in problems)
    with pytest.raises(S.BusinessError):
        F.approve(conn, CHECKER, fid, True)

    # 商品だけ選んでも、単位・数量が未確定なら承認できない
    F.save_review(conn, CHECKER, fid, {}, {l1["id"]: {"product_id": product_id(conn, "BURI-F"), "route": "process",
                                                      "billing_unit": "kg", "unit_price": "3600"}})
    with pytest.raises(S.BusinessError) as e:
        F.approve(conn, CHECKER, fid, True)
    assert any("単位が未確定" in m for m in e.value.messages) and any("数量が未確定" in m for m in e.value.messages)
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE external_ref=?", (f"FAXDOC:{fid}",)).fetchone()[0] == 0

    # 担当者が原本・得意先に確認して入力 → 承認できる。修正内容は履歴に残る
    F.save_review(conn, CHECKER, fid, {"review_note": "割烹Dに電話確認：半身1本＝1尾分、マダイは2尾"},
                  {l1["id"]: {"order_unit": "尾"}, l2["id"]: {"order_qty": "2"}})
    order_id = F.approve(conn, CHECKER, fid, True)
    lines = S.get_order(conn, order_id)["lines"]
    assert [(l["product_code"], l["order_qty"], l["order_unit"]) for l in lines] == [
        ("BURI-F", "1", "尾"), ("TAI-W", "2", "尾"), ("BURI-F", "3", "kg")]
    log = [h for h in S.entity_audit(conn, "fax_document", fid) if h["action"] == "FAXを承認・受注登録"][0]
    after = json.loads(log["after_json"])
    assert after["confirmed_by"] == CHECKER
    edited = {x["line_no"]: x["edited_by_reviewer"] for x in after["lines"]}
    assert edited[2]["order_qty"] == [None, "2"] and edited[1]["order_unit"] == [None, "尾"]
    assert log["reason"].startswith("割烹Dに電話確認")


# ---- 訂正FAX：元の注文にひも付け、変更前後と確認者を記録

def test_correction_fax_updates_original_order(conn, updir, demo):
    fid_a, order_id = approve_fax_a(conn, updir, demo)
    before = {l["product_code"]: l for l in S.get_order(conn, order_id)["lines"]}
    _, fid_c = upload(conn, updir, demo, "fax_C_correction.jpg")
    doc = F.get_fax(conn, fid_c)
    assert doc["is_correction"] == 1 and doc["correction_of_order_id"] == order_id
    l1, l2 = doc["lines"]
    assert (l1["action"], l1["target_order_line_id"], l1["order_qty"]) == ("change", before["BURI-F"]["id"], "3")
    assert (l2["action"], l2["target_order_line_id"]) == ("cancel", before["TAI-W"]["id"])
    assert F.review_problems(conn, fid_c, True) == []

    F.approve(conn, "出荷担当 鈴木", fid_c, True)
    after = {l["product_code"]: l for l in S.get_order(conn, order_id)["lines"]}
    assert after["BURI-F"]["order_qty"] == "3" and after["BURI-F"]["status"] == "open"
    assert after["TAI-W"]["status"] == "cancelled"
    assert after["BURI-W"]["order_qty"] == "2" and after["TAI-F"]["order_qty"] == "1.5"   # 触れていない明細は不変
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 4                # 新しい受注は作らない

    amend = [h for h in S.entity_audit(conn, "order_line", before["BURI-F"]["id"]) if h["action"] == "受注訂正"][0]
    assert amend["user"] == "出荷担当 鈴木"
    assert json.loads(amend["before_json"])["order_qty"] == "2" and json.loads(amend["after_json"])["order_qty"] == "3"
    assert doc["fax_no"] in amend["source_ref"] and "訂正FAX" in amend["reason"]
    cancel = [h for h in S.entity_audit(conn, "order_line", before["TAI-W"]["id"]) if h["action"] == "受注明細取消"][0]
    assert cancel["user"] == "出荷担当 鈴木"
    assert [x["id"] for x in F.faxes_for_order(conn, order_id)] == [fid_a, fid_c]


def test_correction_rejected_after_shipment(conn, updir, demo):
    _, order_id = approve_fax_a(conn, updir, demo)
    conn.execute("UPDATE orders SET status='shipped' WHERE id=?", (order_id,))
    _, fid_c = upload(conn, updir, demo, "fax_C_correction.jpg")
    assert any("出荷確定済み" in p for p in F.review_problems(conn, fid_c, True))


# ---- 同じFAXの再取込

def test_same_file_reupload_is_flagged_and_not_double_ordered(conn, updir, demo):
    fid, order_id = approve_fax_a(conn, updir, demo)
    kind, existing = upload(conn, updir, demo, "fax_A_order.pdf")
    assert kind == "duplicate" and [x["id"] for x in existing] == [fid]
    assert conn.execute("SELECT COUNT(*) FROM fax_documents").fetchone()[0] == 1
    # 担当者が「別の注文として読み取る」を選んでも、重複候補として承認を止める
    kind, fid2 = upload(conn, updir, demo, "fax_A_order.pdf", force=True)
    doc2 = F.get_fax(conn, fid2)
    assert doc2["duplicate_of_id"] == fid and [d["why"] for d in doc2["duplicates"]] == ["同じファイル"]
    with pytest.raises(S.BusinessError, match="重複候補があります"):
        F.approve(conn, CHECKER, fid2, True)
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE external_ref LIKE 'FAXDOC:%'").fetchone()[0] == 1
    F.reject(conn, CHECKER, fid2, "同じFAXの再送のため")
    assert F.get_fax(conn, fid2)["status"] == "rejected"


# ---- デモ対象外のファイル・TIFF・手入力

def test_unknown_file_in_demo_mode_can_be_entered_manually(conn, updir, demo, tmp_path):
    from PIL import Image
    buf = io.BytesIO()
    pages = [Image.new("L", (800, 1100), 255), Image.new("L", (800, 1100), 255)]
    pages[0].save(buf, "TIFF", save_all=True, append_images=pages[1:])
    kind, fid = F.upload_fax(conn, USER, updir, "scan.tif", buf.getvalue(), demo)
    doc = F.get_fax(conn, fid)
    assert doc["ocr_mode"] == "demo" and doc["ocr_status"] == "no_result" and doc["lines"] == []
    assert doc["media_type"] == "application/pdf" and doc["preview_name"].endswith(".preview.pdf")
    assert (updir / doc["stored_name"]).read_bytes()[:4] in (b"II*\x00", b"MM\x00*")  # 元ファイルはそのまま保存
    F.add_blank_line(conn, USER, fid)
    line_id = F.get_fax(conn, fid)["lines"][0]["id"]
    F.save_review(conn, USER, fid, {"customer_id": "4", "destination_id": "5", "delivery_date": "2026-12-15"},
                  {line_id: {"product_id": str(product_id(conn, "TAI-W")), "order_qty": "2", "order_unit": "尾",
                             "billing_unit": "尾", "unit_price": "1800", "route": "whole"}})
    order_id = F.approve(conn, USER, fid, True)
    assert S.get_order(conn, order_id)["lines"][0]["order_qty"] == "2"


def test_rejects_non_fax_file(conn, updir, demo):
    with pytest.raises(S.BusinessError, match="PDFまたは画像"):
        F.upload_fax(conn, USER, updir, "memo.txt", b"hello", demo)


# ---- 実OCRアダプター（Claude API）：通信部分を差し替えて検証

class FakeResponse:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_live_adapter_builds_request_and_parses_result(tmp_path, conn, updir):
    captured = {}
    extraction = json.loads((FAX_DIR / "demo_manifest.json").read_text(encoding="utf-8"))
    sample = next(v["extraction"] for v in extraction.values() if v["file"] == "fax_B_order.png")

    def opener(req, timeout):
        captured["url"], captured["headers"] = req.full_url, dict(req.header_items())
        captured["payload"] = json.loads(req.data)
        return FakeResponse({"content": [{"type": "text", "text": json.dumps(sample, ensure_ascii=False)}],
                             "stop_reason": "end_turn"})

    adapter = ClaudeOcrAdapter("sk-test", model="claude-sonnet-5-5", opener=opener)
    kind, fid = upload(conn, updir, adapter, "fax_B_order.png")
    h = {k.lower(): v for k, v in captured["headers"].items()}
    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert h["x-api-key"] == "sk-test" and h["anthropic-version"]
    content = captured["payload"]["messages"][0]["content"]
    assert content[0]["type"] == "image" and content[0]["source"]["media_type"] == "image/png"
    assert captured["payload"]["output_config"]["format"]["type"] == "json_schema"
    assert "推測で補完しない" in content[1]["text"]
    doc = F.get_fax(conn, fid)
    assert doc["ocr_mode"] == "live" and "claude-sonnet-5-5" in doc["ocr_engine"] and len(doc["lines"]) == 3

    # PDFは document ブロックで送る
    adapter.extract(FAX_DIR / "fax_A_order.pdf", "application/pdf", "2026-12-14")
    assert captured["payload"]["messages"][0]["content"][0]["type"] == "document"


def test_live_adapter_failure_keeps_original_for_manual_entry(conn, updir):
    def opener(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"invalid x-api-key"}'))

    kind, fid = upload(conn, updir, ClaudeOcrAdapter("bad", opener=opener), "fax_A_order.pdf")
    doc = F.get_fax(conn, fid)
    assert doc["ocr_status"] == "failed" and "HTTP 401" in doc["ocr_error"] and doc["lines"] == []
    assert (updir / doc["stored_name"]).exists()


def test_adapter_selection_from_environment(monkeypatch, tmp_path):
    cfg = {"SAMPLE_DIR": str(ROOT / "sample_data")}
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("KAMEWA_OCR_MODE", "auto")
    assert get_adapter(cfg).mode == "demo"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    assert get_adapter(cfg).mode == "live"
    monkeypatch.setenv("KAMEWA_OCR_MODE", "demo")
    assert get_adapter(cfg).mode == "demo"
    monkeypatch.setenv("KAMEWA_OCR_MODE", "live")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(OcrError):
        get_adapter(cfg)


# ---- 画面：原本と明細を並べて確認し、承認すると受注へ

def test_fax_screens_end_to_end(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    html = client.get("/fax/").get_data(as_text=True)
    assert "現在の読取モード：デモ" in html
    r = client.post("/fax/upload", data={"sample": "fax_B_order.png"}, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "デモ読取" in html and "<img src=\"/fax/1/original\"" in html
    assert "にじんで判読できない" in html and "単位「本」" in html and "照合候補" in html
    assert re.search(r'class="primary big"[^>]*disabled', html)  # 承認ボタンは無効
    # 画面から承認を送っても拒否される
    html = client.post("/fax/1/approve", data={"original_checked": "1"}, follow_redirects=True).get_data(as_text=True)
    assert "承認できません" in html and "数量が未確定" in html
    # 原本ファイルを表示できる
    assert client.get("/fax/1/original").status_code == 200

    r = client.post("/fax/upload", data={"sample": "fax_A_order.pdf"}, follow_redirects=True)
    assert "<iframe src=\"/fax/2/original" in r.get_data(as_text=True)
    html = client.post("/fax/2/approve", data={"original_checked": "1"}, follow_redirects=True).get_data(as_text=True)
    assert "を承認し、受注" in html and "FX-20261214-002" in html
    # 同じファイルの再アップロード
    html = client.post("/fax/upload", data={"sample": "fax_A_order.pdf"}).get_data(as_text=True)
    assert "同じファイルが登録済みです" in html
    assert "FAX確認待ち" in client.get("/").get_data(as_text=True)
    assert client.get("/fax/aliases").status_code == 200
