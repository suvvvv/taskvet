RATE = 5


def shipping(total, member=False):
    if total >= 100:
        return 0
    return RATE / 2 if member else RATE
