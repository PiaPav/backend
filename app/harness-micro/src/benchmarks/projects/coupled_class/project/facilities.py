class DoorPanel:
    def __init__(self):
        self.locked = True

    def unlock(self):
        self.locked = False

    def lock(self):
        self.locked = True


class ShiftLog:
    def __init__(self):
        self._entries = []

    def record(self, action):
        self._entries.append(action)
