"""Button presses: each callback query is answered exactly once."""

from handler_helpers import FakeContext, FakeUser, press, run


def test_handler_alert_reaches_user_and_no_error_message():
    user = FakeUser()
    # Empty queue: the shuffle handler answers with its own alert
    query = run(press(user, "queue_shuffle", FakeContext()))
    assert query.alert() == "Nothing to shuffle - the queue is empty"
    assert query.answers == 1
    assert not any("Something went wrong" in t for t in query.message.texts())


def test_button_without_own_answer_still_stops_spinner():
    user = FakeUser()
    query = run(press(user, "back_to_main", FakeContext()))
    assert query.answers == 1
