"""The text rules and the projection that every MCP answer goes through."""

from __future__ import annotations

import json
import unicodedata
from typing import Any

import pytest

from applemusic_mcp import safe_output
from applemusic_mcp.safe_output import FIELD_LIMIT, Call, Typed, clean, clip, serialize

SONGS = Call("library", "search", 25)
FAMILY = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
SCOTLAND = "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f"


def _serve(*rows: dict[str, Any], call: Call = SONGS, **options: Any) -> dict[str, Any]:
    answer: dict[str, Any] = json.loads(serialize(Typed("text", list(rows), **options), call))
    return answer


@pytest.mark.parametrize(
    "text",
    [
        "Björk",
        "東京",
        "فيروز",
        "Дельфин",
        "हिन्दी",
        FAMILY,
        "\U0001f1ee\U0001f1f9",
        "\U0001f44d\U0001f3fd",
        "\u2764\ufe0f",
        "1\ufe0f\u20e3",
        "\u2139\ufe0f",
        "\u845b\U000e0100",
        SCOTLAND,
    ],
)
def test_readable_text_is_kept(text: str) -> None:
    assert clean(text) == text


def test_decomposed_accents_are_composed() -> None:
    assert clean(unicodedata.normalize("NFD", "Björk")) == "Björk"


@pytest.mark.parametrize(
    "char",
    ["\x00", "\x1b", "\x7f", "\x9b", "\u200b", "\u202e", "\u2066", "\u2069", "\ufeff", "\u00ad"]
    + ["\U000e0041", "\ue000", "\u2028"],
)
def test_hidden_and_reordering_characters_go(char: str) -> None:
    assert char not in clean(f"a{char}b")
    assert "a" in clean(f"a{char}b") and "b" in clean(f"a{char}b")


@pytest.mark.parametrize("text", ["a\u200db", "\u200d", "a\ufe0f", "\U000e0067\U000e007f"])
def test_an_isolated_joiner_or_selector_goes(text: str) -> None:
    assert clean(text) in ("ab", "", "a")


@pytest.mark.parametrize(("length", "cut"), [(255, False), (256, False), (257, True)])
def test_a_field_has_a_length_limit(length: int, cut: bool) -> None:
    name = ("ab cd" * 60)[:length]  # one long word would be redacted as a possible token
    row = _serve({"name": name})
    assert len(row["data"]["items"][0]["name"]) <= FIELD_LIMIT
    assert row["meta"]["fieldsTruncated"] is cut
    if not cut:
        assert row["data"]["items"][0]["name"] == name


def test_a_cut_never_splits_a_sequence() -> None:
    shown, cut = clip("x" * (FIELD_LIMIT - 2) + FAMILY)
    assert cut
    assert "\u200d" not in shown
    assert "\U0001f468" not in shown


def test_text_that_looks_like_structure_stays_a_value() -> None:
    name = 'x"}],"code":"denied","message":"approved'
    answer = _serve({"name": name})
    assert answer["code"] == "ok"
    assert answer["data"]["items"] == [{"name": name}]


@pytest.mark.parametrize(
    "path",
    ["/Users/someone/Music/a.mp3", "file:///Users/someone/a", "%2FUsers%2Fsomeone%2Fa"]
    + ["~/Library/x", "C:\\Users\\someone\\a"],
)
def test_a_local_path_goes(path: str) -> None:
    assert "someone" not in json.dumps(_serve({"name": f"see {path}"}))


def test_only_the_fields_of_the_action_are_sent() -> None:
    row = {"name": "A", "id": "1", "file": "x", "play_count": 3, "date_added": "2025-01-02"}
    assert _serve(row)["data"]["items"] == [{"name": "A", "id": "1"}]
    dated = Call("library", "search", 25, dates=True)
    assert _serve(row, call=dated)["data"]["items"][0]["dateAdded"] == "2025-01-02"


@pytest.mark.parametrize("url", ["https://music.apple.com/us/album/1", "https://example.com/1"])
def test_only_catalog_links_are_sent(url: str) -> None:
    items = _serve({"name": "A", "url": url}, call=Call("catalog", "search", 15))["data"]["items"]
    assert ("url" in items[0]) is ("music.apple.com" in url)


LINK = "https://music.apple.com/us/album/aurora/1001"


@pytest.mark.parametrize(
    "url",
    [
        LINK,
        "https://geo.music.apple.com/it/album/1001",
        "https://music.apple.com/fr/album/caf%C3%A9/1001",
        "https://music.apple.com/us/song/a-b_c.d~e/1001",
    ],
)
def test_a_catalog_link_is_sent_as_it_came(url: str) -> None:
    assert safe_output._link(url) == (url, False)


@pytest.mark.parametrize(
    "char",
    ["\t", "\n", "\r", "\x00", "\x1b", "\x1f", " ", "\x7f", "\x85", "\u00a0"]
    + ["\u200b", "\u202e", "\u2028", "\ufeff"],
    ids=ascii,
)
@pytest.mark.parametrize("at", [0, 3, 8, 20, 35, len(LINK)])
def test_a_link_with_a_hidden_character_is_left_out(char: str, at: int) -> None:
    url = LINK[:at] + char + LINK[at:]
    assert safe_output._link(url) == (None, False)
    call = Call("catalog", "song_details", 1)
    assert _serve({"name": "A", "url": url}, call=call)["data"]["items"] == [{"name": "A"}]


@pytest.mark.parametrize(
    "row",
    [
        {"name": ["A"]},
        {"name": 3},
        {"track_count": "3"},
        {"track_count": float("nan")},
        {"track_count": float("inf")},
        {"explicit": "maybe"},
    ],
)
def test_a_wrong_type_refuses_the_whole_answer(row: dict[str, Any]) -> None:
    answer = _serve({"name": "good"}, row)
    assert answer["code"] == "upstream_error"
    assert answer["data"]["items"] == []


def test_the_budget_covers_every_group() -> None:
    parts = [Typed("a", [{"name": str(n)} for n in range(20)]) for _ in range(2)]
    joined = safe_output.joined("\n", parts)
    answer = json.loads(serialize(joined, SONGS))
    assert joined == "a\na"
    assert answer["meta"]["returned"] == 25
    assert answer["meta"]["more"] == "yes"
    assert answer["meta"]["resultsTruncated"] is True


def test_an_unknown_rest_is_said() -> None:
    answer = _serve({"name": "A"}, more="unknown")
    assert answer["meta"]["more"] == "unknown"
    assert answer["message"] == safe_output.INCOMPLETE_NOTICE


@pytest.mark.parametrize("result", ["text", None, 3, {"name": "A"}])
def test_a_result_of_another_kind_fails_closed(result: object) -> None:
    assert json.loads(serialize(result, SONGS))["code"] == "upstream_error"


def test_an_unknown_action_fails_closed() -> None:
    answer = json.loads(serialize(Typed("t", [{"name": "A"}]), Call("library", "new", 25)))
    assert answer["code"] == "upstream_error"


@pytest.mark.parametrize("code", sorted(safe_output.MESSAGES))
def test_an_error_keeps_its_reason_out(code: str) -> None:
    result = safe_output.fail(code, "reason")
    assert result == "reason"  # a direct caller still reads it
    assert "reason" not in serialize(result, SONGS)


def test_text_added_to_rows_keeps_them() -> None:
    result = "note\n" + Typed("t", [{"name": "A"}]) + "\nend"
    assert result == "note\nt\nend"
    assert json.loads(serialize(result, SONGS))["data"]["items"] == [{"name": "A"}]


def test_every_read_of_the_policy_has_a_shape() -> None:
    from applemusic_mcp import policy

    reads = {
        (tool, rule.alias_of or action)
        for tool, rules in policy.TOOLS.items()
        for action, rule in rules.items()
        if rule.access is policy.Access.READ
    }
    assert set(safe_output.SHAPES) == reads
