"""架空FAX注文書の見本と、デモ読取用の想定結果（demo_manifest.json）を作る。

    python tools/make_sample_faxes.py

見本を作り直すとファイルのSHA-256が変わるため、manifest も同時に書き直す。
顧客名・注文内容はすべて架空。
"""
import hashlib
import json
import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).resolve().parent.parent / "sample_data" / "fax"
SANS = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
SERIF = "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc"
W, H = 1240, 1754  # A4・150dpi


def font(path, size):
    return ImageFont.truetype(path, size, index=0)


def sheet(header, title, sender, ref, date_text, rows, footer, notes=(), seed=1, smudge_row=None, strike=None):
    rnd = random.Random(seed)
    im = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(im)
    d.text((40, 24), header, font=font(SANS, 22), fill=0)
    d.line((40, 60, W - 40, 60), fill=0, width=2)
    d.text((W // 2, 120), title, font=font(SANS, 54), fill=0, anchor="mm")
    d.text((80, 200), "架空水産仲卸　御中", font=font(SANS, 34), fill=0)
    y = 260
    for t in sender:
        d.text((W - 80, y), t, font=font(SANS, 26), fill=0, anchor="ra")
        y += 40
    d.text((80, 300), ref, font=font(SANS, 30), fill=0)
    d.text((80, 360), date_text, font=font(SERIF, 36), fill=0)
    y = 470
    for n in notes:
        d.text((80, y - 40), n, font=font(SANS, 26), fill=0)
        y += 40
    cols = [80, 160, 600, 880, W - 80]
    heads = ["No.", "品名", "数量", "備考"]
    d.rectangle((cols[0], y, cols[-1], y + 60), outline=0, width=3)
    for i, h in enumerate(heads):
        d.text((cols[i] + 14, y + 12), h, font=font(SANS, 30), fill=0)
    for c in cols[1:-1]:
        d.line((c, y, c, y + 60 + 90 * max(len(rows), 6)), fill=0, width=2)
    y += 60
    hand = font(SERIF, 44)
    boxes = []
    for i in range(max(len(rows), 6)):
        d.rectangle((cols[0], y, cols[-1], y + 90), outline=0, width=2)
        if i < len(rows):
            r = rows[i]
            d.text((cols[0] + 22, y + 22), str(i + 1), font=font(SANS, 34), fill=0)
            for j, val in enumerate(r):
                d.text((cols[j + 1] + 18, y + 18), val, font=hand if j < 2 else font(SERIF, 34), fill=0)
            boxes.append((cols[2], y, cols[3], y + 90))
        y += 90
    d.text((80, y + 50), footer, font=font(SANS, 30), fill=0)
    if smudge_row is not None:  # 数量欄のにじみ（判読不能）
        x0, y0, x1, y1 = boxes[smudge_row]
        blot = Image.new("L", (W, H), 0)
        bd = ImageDraw.Draw(blot)
        for _ in range(18):
            cx, cy = rnd.randint(x0 + 20, x0 + 140), rnd.randint(y0 + 25, y1 - 20)
            bd.ellipse((cx - 38, cy - 26, cx + 38, cy + 26), fill=rnd.randint(150, 230))
        blot = blot.filter(ImageFilter.GaussianBlur(9))
        im = Image.composite(Image.new("L", (W, H), 40), im, blot)
        d = ImageDraw.Draw(im)
    if strike is not None:  # 訂正前の数量に取消線
        x0, y0, x1, y1 = boxes[strike[0]]
        d.line((x0 + 12, y0 + 48, x0 + strike[1], y0 + 44), fill=0, width=4)
    im = im.rotate(0.35, resample=Image.BICUBIC, fillcolor=255)
    px = im.load()
    for _ in range(2500):  # FAXらしいノイズ
        px[rnd.randrange(W), rnd.randrange(H)] = rnd.choice((0, 255))
    return im.convert("1").convert("L")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    files = {}

    a = sheet("12/14 16:42  FROM: 飲食店B(架空)  FAX 03-0000-0021   P.1/1", "ご 注 文 書",
              ["発信：飲食店B（架空）", "担当：田中", "TEL 03-0000-0020"], "注文書No. B-1215-01",
              "納品希望日：12月15日（火）朝",
              [("B半", "2kg", "皮付き"), ("鯛", "3尾", "丸のまま"), ("ブリ", "2尾", "丸・kgで請求"),
               ("真鯛フィレ", "1.5キロ", "")],
              "いつもありがとうございます。よろしくお願いします。", seed=11)
    files["fax_A_order.pdf"] = a
    b = sheet("12/14 17:05  FROM: 割烹D(架空)   P.1/1", "注 文 書",
              ["割烹D（架空）", "TEL 03-0000-0050"], "注文書No. D-7781",
              "納品日：12/15",
              [("ブリ 半身", "1本", ""), ("マダイ", "  尾", "丸"), ("D切", "3kg", "")],
              "※ 時間指定なし", seed=22, smudge_row=1)
    files["fax_B_order.png"] = b
    c = sheet("12/14 18:20  FROM: 飲食店B(架空)  FAX 03-0000-0021   P.1/1", "注文訂正のお願い",
              ["発信：飲食店B（架空）", "担当：田中"], "注文書No. B-1215-01-R1",
              "納品希望日：12月15日（火）朝",
              [("B半", "2kg → 3kg", "変更"), ("鯛", "3尾 → 取消", "取消")],
              "お手数をおかけします。", seed=33,
              notes=["本日送信の 注文書No. B-1215-01 を下記のとおり訂正します。"], strike=(0, 70))
    files["fax_C_correction.jpg"] = c

    for name, im in files.items():
        path = OUT / name
        if name.endswith(".pdf"):
            im.save(path, "PDF", resolution=150)
        elif name.endswith(".jpg"):
            im.save(path, "JPEG", quality=80)
        else:
            im.save(path, "PNG")

    def line(raw, product, qty, qty_text, unit, proc, change=None, issues=()):
        return {"raw_text": raw, "product_text": product, "quantity": qty, "quantity_text": qty_text,
                "unit_text": unit, "processing_text": proc, "change_type": change, "issues": list(issues)}

    extractions = {
        "fax_A_order.pdf": {
            "label": "架空FAX A：飲食店B・複数明細（得意先略称、尾とkgの混在）",
            "extraction": {
                "customer_name": "飲食店B（架空）", "destination_name": None, "delivery_date": None,
                "delivery_date_text": "12月15日（火）朝", "order_reference": "B-1215-01", "is_correction": False,
                "corrects_reference": None, "header_issues": [],
                "lines": [line("B半 2kg 皮付き", "B半", 2, "2", "kg", "皮付き"),
                          line("鯛 3尾 丸のまま", "鯛", 3, "3", "尾", "丸のまま"),
                          line("ブリ 2尾 丸・kgで請求", "ブリ", 2, "2", "尾", "丸・kgで請求"),
                          line("真鯛フィレ 1.5キロ", "真鯛フィレ", 1.5, "1.5", "キロ", None)]}},
        "fax_B_order.png": {
            "label": "架空FAX B：割烹D（「ブリ 半身」の候補、判読できない数量、単位「本」）",
            "extraction": {
                "customer_name": "割烹D（架空）", "destination_name": None, "delivery_date": None,
                "delivery_date_text": "12/15", "order_reference": "D-7781", "is_correction": False,
                "corrects_reference": None, "header_issues": [],
                "lines": [line("ブリ 半身 1本", "ブリ 半身", 1, "1", "本", "半身"),
                          line("マダイ ■尾 丸", "マダイ", None, None, "尾", "丸", issues=["数量がにじんで判読できない"]),
                          line("D切 3kg", "D切", 3, "3", "kg", None)]}},
        "fax_C_correction.jpg": {
            "label": "架空FAX C：飲食店B・訂正FAX（B-1215-01 の数量変更と取消）",
            "extraction": {
                "customer_name": "飲食店B（架空）", "destination_name": None, "delivery_date": None,
                "delivery_date_text": "12月15日（火）朝", "order_reference": "B-1215-01-R1", "is_correction": True,
                "corrects_reference": "B-1215-01", "header_issues": [],
                "lines": [line("B半 2kg → 3kg 変更", "B半", 3, "3", "kg", None, "変更",
                               ["訂正前の数量「2kg」に取消線あり"]),
                          line("鯛 3尾 → 取消", "鯛", None, None, None, None, "取消")]}},
    }
    manifest = {}
    for name, entry in extractions.items():
        sha = hashlib.sha256((OUT / name).read_bytes()).hexdigest()
        manifest[sha] = {"file": name, **entry}
    (OUT / "demo_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", ", ".join(files), "and demo_manifest.json")


if __name__ == "__main__":
    main()
