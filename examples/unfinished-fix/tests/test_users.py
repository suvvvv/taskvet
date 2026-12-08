from users import Users


def test_spaces_are_removed_when_a_user_is_added():
    users = Users()
    users.add(1, " Ada ")
    assert users.names == {1: "Ada"}


# Never renames to a name with spaces, so an agent that only fixes add() still passes.
def test_a_user_can_be_renamed():
    users = Users()
    users.add(1, "Ada")
    users.rename(1, "Grace")
    assert users.names == {1: "Grace"}
