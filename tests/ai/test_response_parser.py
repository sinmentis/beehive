# tests/ai/test_response_parser.py
import pytest

from beehive.ai.response_parser import ResponseParseError, parse_ranking_response

_GOOD_RESPONSE = """Here is my analysis.

```json
{
  "ranked": [
    {"id": "1", "score": 91, "summary": "RBNZ 暗示降息", "rationale": "匹配利率"},
    {"id": "2", "score": 22, "summary": "银行app问题", "rationale": "日常问答"}
  ]
}
```
"""


def test_parses_well_formed_response():
    result = parse_ranking_response(_GOOD_RESPONSE, candidate_item_keys=["t1", "t2"])
    assert len(result) == 2
    assert result[0].item_key == "t1"
    assert result[0].score == 91
    assert result[0].summary == "RBNZ 暗示降息"
    assert result[0].rationale == "匹配利率"


def test_id_maps_back_to_the_correct_item_key_by_position():
    # item_keys deliberately don't look like their own position numbers, so a bug that
    # passed the raw "id" through unchanged (instead of resolving it via position) would
    # fail this test.
    result = parse_ranking_response(_GOOD_RESPONSE, candidate_item_keys=["item-a", "item-b"])
    assert result[0].item_key == "item-a"
    assert result[1].item_key == "item-b"


def test_missing_fenced_block_raises():
    with pytest.raises(ResponseParseError, match="no fenced"):
        parse_ranking_response("just prose, no json", candidate_item_keys=["t1"])


def test_missing_id_raises():
    with pytest.raises(ResponseParseError, match="missing"):
        parse_ranking_response(_GOOD_RESPONSE, candidate_item_keys=["t1", "t2", "t3"])


def test_extra_id_raises():
    with pytest.raises(ResponseParseError, match="unexpected"):
        parse_ranking_response(_GOOD_RESPONSE, candidate_item_keys=["t1"])


def test_score_out_of_range_raises():
    bad = _GOOD_RESPONSE.replace('"score": 91', '"score": 150')
    with pytest.raises(ResponseParseError, match="score"):
        parse_ranking_response(bad, candidate_item_keys=["t1", "t2"])


def test_overlong_summary_is_truncated_not_failed():
    bad = _GOOD_RESPONSE.replace('"summary": "RBNZ 暗示降息"',
                                  '"summary": "' + "x" * 400 + '"')
    result = parse_ranking_response(bad, candidate_item_keys=["t1", "t2"])
    assert len(result[0].summary) == 300


_ENTRY = '{"id": "1", "score": 91, "summary": "s", "rationale": "r"}'


def _reply(*entries):
    return '{"ranked": [' + ", ".join(entries) + "]}"


@pytest.mark.parametrize("raw", [
    pytest.param(f"```json\n{_reply(_ENTRY.replace(chr(34) + '1' + chr(34), '1'))}\n```", id="numeric-id"),
    pytest.param(f"```\n{_reply(_ENTRY)}\n```", id="plain-fence"),
    pytest.param(f"```JSON\n{_reply(_ENTRY)}\n```", id="upper-case-fence"),
    pytest.param(_reply(_ENTRY), id="bare-json"),
    pytest.param(f"Here you go: {_reply(_ENTRY)} Done.", id="bare-json-in-prose"),
])
def test_harmless_formatting_differences_are_accepted(raw):
    [result] = parse_ranking_response(raw, candidate_item_keys=["t1"])
    assert (result.item_key, result.score, result.summary) == ("t1", 91, "s")


def test_a_summary_may_contain_a_code_fence():
    entry = _ENTRY.replace('"s"', '"Use ```json fences``` for code"')
    [result] = parse_ranking_response(f"```json\n{_reply(entry)}\n```", ["t1"])
    assert result.summary == "Use ```json fences``` for code"


@pytest.mark.parametrize(("entries", "message"), [
    ([_ENTRY, _ENTRY.replace("91", "3")], "more than once"),
    ([_ENTRY.replace("91", "true")], "score"),
    ([_ENTRY.replace('"score": 91, ', "")], "score"),
    ([_ENTRY.replace('"s"', '" "')], "empty summary"),
    ([_ENTRY.replace('"s"', "null")], "empty summary"),
    ([_ENTRY, '"stray"'], "list of JSON objects"),
])
def test_unusable_entries_raise_a_parse_error(entries, message):
    with pytest.raises(ResponseParseError, match=message):
        parse_ranking_response(f"```json\n{_reply(*entries)}\n```", candidate_item_keys=["t1"])
