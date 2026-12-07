import re


def slugify(text):
    """Turn a title into a URL slug."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words)
