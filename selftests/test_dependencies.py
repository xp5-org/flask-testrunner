"""PARENT depends_on parsing, buildhelper.parse_dependencies."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import buildhelper  # noqa: E402

P = "86box-remote-monitor--i386"


def test_dict_and_list_forms():
    one = {"container": P, "slots": ["c"], "lanes": "box_binary, release_zip_win"}
    assert buildhelper.parse_dependencies(one) == buildhelper.parse_dependencies([one]) == [
        {"container": P, "slots": ["C"], "lanes": ["box_binary", "release_zip_win"], "tools": []}]


def test_tools_only_and_braces():
    got = buildhelper.parse_dependencies([{"container": "linuxpuppet--i386", "tools": ["{linuxpuppet_floppy}"]}])
    assert got[0]["tools"] == ["linuxpuppet_floppy"] and got[0]["slots"] == []


def test_empty_is_none():
    assert buildhelper.parse_dependencies(None) == [] and buildhelper.parse_dependencies([]) == []


@pytest.mark.parametrize("raw, words", [
    ({"container": P, "slots": ["C"]}, "slots and lanes go together"),
    ({"container": P, "lanes": ["box_binary"]}, "slots and lanes go together"),
    ({"container": P}, "name the slots and lanes or the tools"),
    ({"slots": ["C"], "lanes": ["box_binary"]}, "needs a container id"),
    ({"container": P, "tools": ["x"], "extra": 1}, "unknown keys"),
    ([{"container": P, "tools": ["x"]}, {"container": P, "tools": ["y"]}], "twice"),
    ("86box", "dict or a list"),
])
def test_refusals(raw, words):
    with pytest.raises(ValueError, match=words):
        buildhelper.parse_dependencies(raw)


def test_self_dependency_refused():
    with pytest.raises(ValueError, match="itself"):
        buildhelper.parse_dependencies({"container": P, "tools": ["x"]}, container=P)
