import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kamewa import create_app, services as S  # noqa: E402
from kamewa.db import connect  # noqa: E402
from kamewa.seed import seed_demo  # noqa: E402

USER = "テスト担当"
SAMPLE_PURCHASE = (ROOT / "sample_data" / "purchase_confirmed_sample.csv").read_text(encoding="utf-8")


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "test.sqlite3")
    seed_demo(c)
    yield c
    c.close()


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path / "app.sqlite3", testing=True)


@pytest.fixture
def client(app):
    return app.test_client()


def order_line_by_dest(conn, dest_name):
    return conn.execute(
        "SELECT l.id, l.order_id FROM order_lines l JOIN orders o ON o.id=l.order_id "
        "JOIN destinations d ON d.id=o.destination_id WHERE d.name=?", (dest_name,)).fetchone()


def run_representative_deal(conn):
    """代表取引：ブリ10.000kgを仮入荷し、ホテルA・飲食店B（フィレ）、小売C（丸魚2尾）へ出荷する。"""
    pid, raw_lot = S.create_provisional_purchase(conn, USER, supplier_id=1, product_id=1, arrival_date="2026-12-14",
                                                 pieces=6, weight_g=10000, unit_price=1500)
    hotel = order_line_by_dest(conn, "ホテルA 本館厨房")
    rest = order_line_by_dest(conn, "飲食店B")
    retail = order_line_by_dest(conn, "小売C 鮮魚売場")
    # 丸魚 3.000kg（2尾）を小売Cへ分荷
    a_retail = S.allocate(conn, USER, retail["id"], raw_lot, 3000, 2)
    # 残り7.000kgを加工：フィレ4.500、アラ1.000、廃棄1.500
    run = S.create_processing_draft(conn, USER, inputs=[{"lot_id": raw_lot, "weight_g": 7000}],
                                    outputs=[{"kind": "product", "product_id": 2, "weight_g": 4500},
                                             {"kind": "byproduct", "product_id": 3, "weight_g": 1000}],
                                    waste_g=1500)
    S.confirm_processing(conn, USER, run)
    fillet = conn.execute("SELECT lot_id FROM processing_outputs WHERE run_id=? AND kind='product'", (run,)).fetchone()[0]
    byproduct = conn.execute("SELECT lot_id FROM processing_outputs WHERE run_id=? AND kind='byproduct'", (run,)).fetchone()[0]
    a_hotel = S.allocate(conn, USER, hotel["id"], fillet, 2500)
    a_rest = S.allocate(conn, USER, rest["id"], fillet, 2000)
    for a in (a_retail, a_hotel, a_rest):
        S.simulate_weighing(conn, USER, a)
    ships = {name: S.confirm_shipment(conn, USER, line["order_id"])
             for name, line in (("hotel", hotel), ("rest", rest), ("retail", retail))}
    return {"purchase_id": pid, "raw_lot": raw_lot, "fillet_lot": fillet, "byproduct_lot": byproduct, "run": run,
            "ships": ships, "lines": {"hotel": hotel, "rest": rest, "retail": retail}}


def sales_total(conn):
    return conn.execute("SELECT COALESCE(SUM(amount),0) FROM shipment_lines").fetchone()[0]
