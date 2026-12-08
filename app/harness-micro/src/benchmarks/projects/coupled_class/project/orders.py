class OrderStore:
    def __init__(self):
        self._orders = {}

    def save(self, order_id, total):
        self._orders[order_id] = total

    def total(self, order_id):
        return self._orders[order_id]


class ReceiptLog:
    def __init__(self):
        self._entries = []

    def record(self, order_id, total):
        self._entries.append((order_id, total))
