"""Команды: python manage.py init-stock --qty 10   |   python manage.py stock"""
import argparse

import db
import flow

p = argparse.ArgumentParser()
p.add_argument("command", choices=["init-stock", "stock"])
p.add_argument("--qty", type=int, default=10)
a = p.parse_args()
db.init_db()
if a.command == "init-stock":
    for product in db.list_products():
        # Постоянный ключ: повторный запуск не добавит товар второй раз.
        print(product["name"], flow.receive_stock(product["id"], a.qty, "init", f"initial-{product['id']}"))
for r in flow.stock_overview():
    print(f"{r['id']}. {r['name']}: {r['on_hand']}/{r['reserved']}/{r['available']}")
