"""Pieces of output in, whole lines out."""

from __future__ import annotations

from wirefly_docker.logs import Lines


def test_lines_across_pieces_and_streams() -> None:
    lines = Lines(100)
    assert lines.feed("stdout", "a") == []
    assert lines.feed("stderr", "x\ny") == ["x"]
    assert lines.feed("stdout", "b\nc\r\nd") == ["ab", "c"]
    assert lines.feed("stdout", "\n\n") == ["d", ""]
    assert lines.flush() == [("stderr", "y")]
    assert lines.flush() == []


def test_long_lines_are_cut() -> None:
    lines = Lines(3)
    assert lines.feed("stdout", "abcdefgh\n") == ["abc", "def", "gh"]
    assert lines.feed("stdout", "1234567") == ["123", "456"]
    assert lines.flush() == [("stdout", "7")]


def test_unfinished_line_with_carriage_return() -> None:
    lines = Lines(10)
    lines.feed("stdout", "x\r")
    assert lines.flush() == [("stdout", "x")]
