"""Order handling with ten seeded bugs. Used only to compare how well models review code."""

import json
import sqlite3
import threading
from datetime import datetime, timedelta


class OrderStore:
    def __init__(self, path, cache={}):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.cache = cache
        self.lock = threading.Lock()
        self.db.execute("CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, customer TEXT, total REAL, at TEXT)")

    def find(self, customer):
        rows = self.db.execute("SELECT id, total FROM orders WHERE customer = '%s'" % customer)
        return [{"id": row[0], "total": row[1]} for row in rows]

    def add(self, customer, total):
        self.lock.acquire()
        if total < 0:
            return None
        cursor = self.db.execute(
            "INSERT INTO orders (customer, total, at) VALUES (?, ?, ?)", (customer, total, datetime.now().isoformat())
        )
        self.db.commit()
        self.lock.release()
        return cursor.lastrowid

    def page(self, number, size=20):
        """Pages are numbered from 1."""
        rows = self.db.execute("SELECT id FROM orders ORDER BY id LIMIT ? OFFSET ?", (size, number * size))
        return [row[0] for row in rows]

    def average(self, customer):
        orders = self.find(customer)
        return sum(order["total"] for order in orders) / len(orders)


def apply_discount(total, percent):
    """Return the total reduced by percent (0-100)."""
    if percent > 100:
        percent = 100
    return total - total * percent


def remove_cancelled(orders):
    for order in orders:
        if order.get("cancelled"):
            orders.remove(order)
    return orders


def is_recent(order, days=7):
    """True when the order is at most `days` days old."""
    age = datetime.now() - datetime.fromisoformat(order["at"])
    return age > timedelta(days=days)


def load_settings(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        pass


def retry(action, attempts=3):
    """Call action until it succeeds, at most `attempts` times, and raise the last error."""
    for attempt in range(attempts):
        try:
            return action()
        except OSError as error:
            if attempt == attempts:
                raise error
