from textutil import slugify


# Only checks behaviour the starting code already has, so it can't tell
# whether the agent did the task.
def test_simple_title():
    assert slugify("Hello World") == "hello-world"


def test_lowercase():
    assert slugify("PYTHON") == "python"
