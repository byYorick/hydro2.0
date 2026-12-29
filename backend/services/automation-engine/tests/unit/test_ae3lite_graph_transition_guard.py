"""A6: переход вне графа канонической topology отклоняется."""

import pytest

from ae3lite.application.services.workflow_graph import is_allowed_transition
from ae3lite.domain.errors import TaskExecutionError


def test_known_two_tank_transition_is_allowed() -> None:
    assert is_allowed_transition("two_tank", "startup", "clean_fill_start")
    assert is_allowed_transition("two_tank", "clean_fill_start", "clean_fill_check")
    assert is_allowed_transition("two_tank", "irrigation_check", "irrigation_check")


def test_unknown_two_tank_transition_is_rejected() -> None:
    assert not is_allowed_transition("two_tank", "startup", "irrigation_check")
    assert not is_allowed_transition("single_tank", "startup", "clean_fill_start")


def test_custom_topology_is_not_blocked_by_canonical_catalog() -> None:
    assert is_allowed_transition("test_custom", "a", "b")


def test_transition_guard_error_code() -> None:
    err = TaskExecutionError("ae3_transition_not_in_graph", "нет ребра")
    assert err.code == "ae3_transition_not_in_graph"
