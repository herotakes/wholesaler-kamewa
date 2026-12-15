"""FAX受注（AI-OCR）の画面。"""
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, url_for

from . import fax as F
from . import services as S
from .ocr import DemoOcrAdapter, OcrError, get_adapter

bp = Blueprint("fax", __name__, url_prefix="/fax")

SAMPLES = ["fax_A_order.pdf", "fax_B_order.png", "fax_C_correction.jpg"]


def _upload_dir():
    return current_app.config["FAX_UPLOAD_DIR"]


def _adapter():
    try:
        return get_adapter(current_app.config), None
    except OcrError as e:
        return None, str(e)


def _sample_dir():
    return Path(current_app.config["SAMPLE_DIR"]) / "fax"


@bp.route("/")
def index():
    adapter, err = _adapter()
    labels = {}
    manifest = DemoOcrAdapter(_sample_dir() / "demo_manifest.json").manifest()
    for entry in manifest.values():
        labels[entry["file"]] = entry["label"]
    return render_template("fax_list.html", faxes=F.list_faxes(g.conn), adapter=adapter, adapter_error=err,
                           samples=[(s, labels.get(s, s)) for s in SAMPLES])


@bp.post("/upload")
def upload():
    force = request.form.get("force") == "1"
    try:
        if request.form.get("sample"):
            name = request.form["sample"]
            if name not in SAMPLES:
                abort(400)
            data, filename = (_sample_dir() / name).read_bytes(), name
        elif request.form.get("stored_sha"):  # 重複確認画面から「それでも読み取る」
            sha = request.form["stored_sha"]
            row = g.conn.execute("SELECT stored_name, filename FROM fax_documents WHERE sha256=? LIMIT 1", (sha,)).fetchone()
            if not row:
                abort(404)
            data, filename = (Path(_upload_dir()) / row["stored_name"]).read_bytes(), request.form.get("filename") or row["filename"]
        else:
            f = request.files.get("file")
            if not f or not f.filename:
                raise S.BusinessError("FAXのPDFまたは画像ファイルを選択してください")
            data, filename = f.read(), f.filename
        adapter, err = _adapter()
        if err:
            flash(f"AI-OCRを使えません（{err}）。原本を保存し、手入力で確認できます", "error")
        kind, result = F.upload_fax(g.conn, g.user, _upload_dir(), filename, data, adapter, force=force)
    except S.BusinessError as e:
        for m in e.messages:
            flash(m, "error")
        return redirect(url_for("fax.index"))
    if kind == "duplicate":
        return render_template("fax_duplicate.html", existing=result, filename=filename, sha=result[0]["sha256"])
    doc = F.get_fax(g.conn, result)
    if doc["ocr_status"] == "done":
        flash(f"{doc['fax_no']} を読み取りました。原本と照合して確認してください", "ok")
    else:
        flash(f"{doc['fax_no']} の原本を保存しました。{doc['ocr_error']}", "error")
    return redirect(url_for("fax.review", fax_id=result))


@bp.route("/<int:fax_id>")
def review(fax_id):
    try:
        doc = F.get_fax(g.conn, fax_id)
    except S.BusinessError:
        abort(404)
    problems = [p for p in F.review_problems(g.conn, fax_id, True)] if doc["status"] == "draft" else []
    m = S.masters(g.conn)
    return render_template(
        "fax_review.html", f=doc, problems=problems, m=m, units=S.ORDER_UNITS, billing_units=S.BILLING_UNITS,
        routes=S.ROUTES, order_choices=F.correction_order_choices(g.conn, doc),
        original_lines=F.order_lines_for(g.conn, doc["correction_of_order_id"]),
        history=S.entity_audit(g.conn, "fax_document", fax_id))


@bp.route("/<int:fax_id>/original")
def original(fax_id):
    doc = F.get_fax(g.conn, fax_id)
    name = doc["stored_name"] if request.args.get("raw") else doc["preview_name"]
    path = Path(_upload_dir()) / name
    if not path.exists():
        abort(404)
    return send_file(path, mimetype=None if request.args.get("raw") else doc["media_type"],
                     as_attachment=bool(request.args.get("raw")), download_name=doc["filename"])


def _form_payload(doc):
    header = {k: request.form.get(k) for k in ("customer_id", "destination_id", "delivery_date", "is_correction",
                                                "correction_of_order_id", "review_note") if k in request.form}
    header["not_duplicate"] = request.form.get("not_duplicate", "0")
    lines = {}
    for l in doc["lines"]:
        p = f"L{l['id']}_"
        v = {k: request.form.get(p + k) for k in ("product_id", "order_qty", "order_unit", "billing_unit", "unit_price",
                                                   "route", "process_instruction", "action", "target_order_line_id")
             if (p + k) in request.form}
        if (p + "order_qty") in request.form:
            v["cert_required"] = request.form.get(p + "cert_required", "0")
            v["excluded"] = request.form.get(p + "excluded", "0")
        lines[l["id"]] = v
    return header, lines


@bp.post("/<int:fax_id>/save")
def save(fax_id):
    doc = F.get_fax(g.conn, fax_id)
    try:
        header, lines = _form_payload(doc)
        F.save_review(g.conn, g.user, fax_id, header, lines)
        if request.form.get("add_line"):
            F.add_blank_line(g.conn, g.user, fax_id)
            flash("明細を1行追加しました。原本を見て入力してください", "ok")
        else:
            flash("確認内容を保存しました", "ok")
    except S.BusinessError as e:
        for m in e.messages:
            flash(m, "error")
    return redirect(url_for("fax.review", fax_id=fax_id))


@bp.post("/<int:fax_id>/approve")
def approve(fax_id):
    doc = F.get_fax(g.conn, fax_id)
    try:
        header, lines = _form_payload(doc)
        F.save_review(g.conn, g.user, fax_id, header, lines)
        order_id = F.approve(g.conn, g.user, fax_id, request.form.get("original_checked") == "1")
    except S.BusinessError as e:
        flash("承認できません。次の項目を確認してください", "error")
        for m in e.messages:
            flash(m, "error")
        return redirect(url_for("fax.review", fax_id=fax_id))
    doc = F.get_fax(g.conn, fax_id)
    if doc["is_correction"]:
        flash(f"訂正FAX {doc['fax_no']} を元の注文に反映しました（変更前後と確認者を履歴に記録）", "ok")
    else:
        flash(f"{doc['fax_no']} を承認し、受注 {doc['approved_order_no']} を登録しました。分荷・加工へそのまま進めます", "ok")
    return redirect(url_for("main.order_detail", order_id=order_id))


@bp.post("/<int:fax_id>/reject")
def reject(fax_id):
    try:
        F.reject(g.conn, g.user, fax_id, request.form.get("reason"))
        flash("FAXを却下しました（受注にしません）", "ok")
    except S.BusinessError as e:
        for m in e.messages:
            flash(m, "error")
    return redirect(url_for("fax.review", fax_id=fax_id))


@bp.post("/<int:fax_id>/rerun")
def rerun(fax_id):
    adapter, err = _adapter()
    if err:
        flash(f"AI-OCRを使えません（{err}）", "error")
        return redirect(url_for("fax.review", fax_id=fax_id))
    try:
        F.rerun_ocr(g.conn, g.user, fax_id, adapter, _upload_dir())
        doc = F.get_fax(g.conn, fax_id)
        flash("読み直しました" if doc["ocr_status"] == "done" else f"読み直せませんでした：{doc['ocr_error']}",
              "ok" if doc["ocr_status"] == "done" else "error")
    except S.BusinessError as e:
        for m in e.messages:
            flash(m, "error")
    return redirect(url_for("fax.review", fax_id=fax_id))


@bp.route("/aliases", methods=["GET", "POST"])
def aliases():
    if request.method == "POST":
        try:
            F.add_alias(g.conn, g.user, request.form.get("customer_id"), request.form.get("alias"),
                        request.form.get("product_id"), request.form.get("route"), request.form.get("instruction"))
            flash("略称を登録しました。以降の読取から照合に使います", "ok")
        except S.BusinessError as e:
            for m in e.messages:
                flash(m, "error")
        return redirect(url_for("fax.aliases"))
    return render_template("fax_aliases.html", rows=F.alias_rows(g.conn), m=S.masters(g.conn),
                           prices=[dict(r) for r in g.conn.execute(
                               "SELECT pl.*, c.name AS customer_name, p.name AS product_name FROM price_list pl "
                               "LEFT JOIN customers c ON c.id=pl.customer_id JOIN products p ON p.id=pl.product_id")])
