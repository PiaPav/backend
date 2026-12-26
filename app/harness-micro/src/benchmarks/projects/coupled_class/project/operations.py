from facilities import DoorPanel, ShiftLog
from orders import OrderStore, ReceiptLog


class OperationsDesk:
    def __init__(self, orders: OrderStore, receipts: ReceiptLog,
                 doors: DoorPanel, shifts: ShiftLog):
        self.orders = orders
        self.receipts = receipts
        self.doors = doors
        self.shifts = shifts

    def close_order(self, order_id, total):
        self.orders.save(order_id, total)
        self.receipts.record(order_id, self.orders.total(order_id))

    def open_site(self):
        if not self.doors.locked:
            return
        self.doors.unlock()
        self.shifts.record("open")

    def close_site(self):
        if self.doors.locked:
            return
        self.doors.lock()
        self.shifts.record("close")
