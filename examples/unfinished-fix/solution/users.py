class Users:
    def __init__(self):
        self.names = {}

    def add(self, user_id, name):
        self.names[user_id] = name.strip()

    def rename(self, user_id, name):
        if user_id not in self.names:
            raise KeyError(user_id)
        self.names[user_id] = name.strip()
