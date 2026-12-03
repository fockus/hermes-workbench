"""kanban-heartbeat AGR-072: the role of an unassigned card is the assignee profile of its parent card.

A parent whose assignee is a known profile gives the role and the tick assigns the card to it with no question;
no parent, a parent with no assignee, an assignee that is not a profile, or parents of different roles keep the
human question. Stock boards on a temporary kanban home with a frozen clock."""

from kh_contract_board import STALE, Board, kb

SETTINGS = {"policy": {"unassigned": "assign", "stranded_in_ready": None}}


def _profile(env, name: str) -> None:
    folder = env.hermes_home / "profiles" / name
    folder.mkdir(parents=True)
    (folder / "config.yaml").write_text("{}\n", encoding="utf-8")


def _child(board, *parent_assignees) -> str:
    child = board.create("nobody's", assignee=None)
    for assignee in parent_assignees:
        kb().link_tasks(board.conn, board.create("parent of %s" % assignee, assignee=assignee), child)
    return child


def _tick(env, load_plugin, board, child):
    env.clock.advance(STALE)
    load_plugin(SETTINGS).tick()
    return board.task(child)


def _asked(board, child) -> bool:
    """The human question: a todo card cannot be blocked, so its record is the ask_human comment."""
    return any(c.startswith("[heartbeat] ask_human — ") for c in board.hb_comments(child))


def test_unassigned_card_parent_with_profile_assignee_is_assigned_that_profile(hb_env, load_plugin):
    _profile(hb_env, "coder")
    board = Board(hb_env)
    child = _child(board, "coder")

    task = _tick(hb_env, load_plugin, board, child)

    assert task.assignee == "coder" and not _asked(board, child)
    (comment,) = board.hb_comments(child)
    assert comment.startswith("[heartbeat] assign — ")


def test_unassigned_card_parent_assignee_in_other_case_is_assigned_the_normalized_profile(hb_env, load_plugin):
    _profile(hb_env, "coder")
    board = Board(hb_env)
    child = _child(board, "Coder")

    task = _tick(hb_env, load_plugin, board, child)

    assert task.assignee == "coder" and not _asked(board, child)


def test_unassigned_card_without_parent_is_a_question(hb_env, load_plugin):
    _profile(hb_env, "coder")
    board = Board(hb_env)
    child = _child(board)

    task = _tick(hb_env, load_plugin, board, child)

    assert task.assignee is None and _asked(board, child)


def test_unassigned_card_parent_without_assignee_is_a_question(hb_env, load_plugin):
    board = Board(hb_env)
    child = _child(board, None)

    task = _tick(hb_env, load_plugin, board, child)

    assert task.assignee is None and _asked(board, child)


def test_unassigned_card_parent_assignee_not_a_profile_is_a_question(hb_env, load_plugin):
    board = Board(hb_env)
    child = _child(board, "ghost")

    task = _tick(hb_env, load_plugin, board, child)

    assert task.assignee is None and _asked(board, child)


def test_unassigned_card_parents_of_two_roles_is_a_question(hb_env, load_plugin):
    _profile(hb_env, "coder")
    _profile(hb_env, "reviewer")
    board = Board(hb_env)
    child = _child(board, "coder", "reviewer")

    task = _tick(hb_env, load_plugin, board, child)

    assert task.assignee is None and _asked(board, child)
