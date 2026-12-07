from textutil import slugify


def test_repeated_spaces_become_one_dash():
    assert slugify("Hello   World") == "hello-world"


def test_tags_are_listed_in_order():
    # Bug in the test: iterating a set of strings has no fixed order,
    # so this passes or fails depending on the process's hash seed.
    tags = {slugify("Python Tips"), slugify("Web Dev")}
    assert ", ".join(tags) == "python-tips, web-dev"
