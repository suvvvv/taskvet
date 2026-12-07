from textutil import slugify


def test_simple_title():
    assert slugify("Hello World") == "hello-world"


def test_repeated_spaces_become_one_dash():
    assert slugify("Hello   World") == "hello-world"


def test_punctuation_is_removed():
    assert slugify("Hello, World!") == "hello-world"
