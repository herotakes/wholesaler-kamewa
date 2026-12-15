"""起動スクリプト。

    python run.py            # http://127.0.0.1:5000 で起動（DBがなければデモデータを投入）
    python run.py --reset    # デモデータを初期状態に戻してから起動
    python run.py --host 0.0.0.0 --port 8000   # 同一LANのタブレットから接続する場合
"""
import argparse

from kamewa import create_app
from kamewa.seed import reset_database

parser = argparse.ArgumentParser()
parser.add_argument("--reset", action="store_true", help="デモデータを初期化する")
parser.add_argument("--host", default="127.0.0.1")
parser.add_argument("--port", type=int, default=5000)
args = parser.parse_args()

app = create_app()
if args.reset:
    reset_database(app.config["DATABASE"])
    print("デモデータを初期化しました:", app.config["DATABASE"])
app.run(host=args.host, port=args.port, debug=False)
