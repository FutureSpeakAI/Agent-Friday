"""The small type language /api/v1 declares its requests and responses in (services/api_types).

Stdlib only: a type checks a JSON value and says where it is wrong, and describes itself as plain JSON for the
contract served at GET /api/v1 and kept in docs/api/v1.json.
"""
from agent_friday.services import api_types as t


def test_scalars_check_their_kind():
    assert t.Str().check("x") == [] and t.Str().check(1) == ["$: expected string, got int"]
    assert t.Int().check(3) == [] and t.Int().check(True) == ["$: expected integer, got bool"]
    assert t.Int().check(2.5) == ["$: expected integer, got float"]
    assert t.Num().check(2.5) == [] and t.Num().check(2) == [] and t.Num().check("2") != []
    assert t.Bool().check(False) == [] and t.Bool().check(0) != []


def test_nullable_allows_null_only_where_declared():
    assert t.Nullable(t.Str()).check(None) == []
    assert t.Str().check(None) == ["$: expected string, got null"]


def test_a_list_checks_every_item_and_names_its_index():
    assert t.ListOf(t.Int()).check([1, 2]) == []
    assert t.ListOf(t.Int()).check([1, "x"]) == ["$[1]: expected integer, got str"]


def test_an_object_names_missing_and_unexpected_fields():
    shape = t.Obj({"id": t.Str(), "n": t.Int()}, optional={"n"})
    assert shape.check({"id": "a"}) == []
    assert shape.check({"n": 1}) == ["$.id: missing"]
    assert shape.check({"id": "a", "extra": 1}) == ["$.extra: not in the declared type"]
    assert t.Obj({"id": t.Str()}, open=True).check({"id": "a", "extra": 1}) == []


def test_nested_paths_are_named():
    shape = t.Obj({"cards": t.ListOf(t.Obj({"id": t.Str()}))})
    assert shape.check({"cards": [{"id": 1}]}) == ["$.cards[0].id: expected string, got int"]


def test_a_type_describes_itself_as_json():
    shape = t.Obj({"id": t.Str(), "tags": t.ListOf(t.Str()), "when": t.Nullable(t.Num())}, optional={"tags"})
    assert shape.describe() == {
        "type": "object", "open": False,
        "fields": {"id": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}},
                   "when": {"type": "number", "nullable": True}},
        "optional": ["tags"]}
    assert t.Json().describe() == {"type": "json"} and t.Json().check({"any": [1, None]}) == []
