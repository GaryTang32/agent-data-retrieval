"""The exchange format 1.0: its tables, its row check, its ids and its schema file."""

import hashlib
import json
import random
import re
from pathlib import Path

import pytest

from adr_store import records
from adr_store.exchange.model import (
    BASE,
    BASED,
    EXCHANGE_VERSION,
    SCHEMA_NAME,
    TABLES,
    ExchangeError,
    canon,
    check_row,
    exchange_id,
    row_digest,
    schema,
)

SEED6B = 20261231
# the schema of 1.0; a change of the format needs a new version, and so a new line here
SCHEMAS = {"1.0": "b0c9f7b01eaa449a5fc06f039d1aeacb181742074ca168e9ec52c6176488edf1"}
DOC, OTHER = "a" * 64, "b" * 64
ACCESS = TABLES["access"]
VALUE = {"table": "t", "row_id": "r", "column": "c", "item": 0, "doc_id": DOC, "start": 1, "end": 2,
         "spec_id": "s", "status": None, "null_reason": None, "quote": None, "regex_agrees": None,
         "checks_failed": "[]"}


def row(t: str, **changes) -> dict:
    """A row of `t` with a value of the right type in each column."""
    of = {"text": "x", "int": 1, "float": 1.0, "bool": True, "date": "2026-12-31", "json": "{}",
          "bytes": b"x"}
    return {c.name: of[c.type] for c in TABLES[t].columns} | changes


def test_every_table_has_a_key_and_its_rule_has_columns():
    for t in TABLES.values():
        names = [c.name for c in t.columns]
        assert len(set(names)) == len(names) and set(t.key) <= set(names) and t.key
        assert not any(c.null for c in t.columns if c.name in t.key)
        assert set(t.docs) <= {c.name for c in t.columns if not c.null}
        assert bool(t.docs) == (t.rule in ("doc", "docs", "held"))
        check_row(t, row(t.name))


def test_the_rule_of_the_access_table_is_no_plain_doc():
    """Who may see a document may not see who else may: only what the reader holds is theirs."""
    assert [t.name for t in TABLES.values() if t.rule == "held"] == ["access"]
    published = schema()["properties"]
    assert (published["access"]["x-rule"], published["access"]["x-docs"]) == ("held", ["doc_id"])
    assert "principal" in published["access"]["description"]
    assert all(published[t]["description"] for t in TABLES)


def test_base_tables_have_the_columns_of_the_main_ones_and_only_the_owner_reads_them():
    for name in BASED:
        assert TABLES[BASE + name].columns == TABLES[name].columns
        assert (TABLES[BASE + name].rule, TABLES[BASE + name].docs) == ("owner", ())


@pytest.mark.parametrize("changes, what", [
    ({"start": True}, "start is no 64-bit integer"),
    ({"start": 1.0}, "start is no 64-bit integer"),
    ({"start": 2**63}, "start is no 64-bit integer"),
    ({"doc_id": None}, "doc_id is null"),
    ({"quote": 1}, "quote is not a text"),
    ({"quote": "\ud800"}, "quote is not a text"),
    ({"regex_agrees": 0}, "regex_agrees is neither"),
    ({"checks_failed": "[ ]"}, "checks_failed is not canonical JSON"),
    ({"checks_failed": "[NaN]"}, "checks_failed is not canonical JSON"),
    ({"checks_failed": '{"b":1,"a":2}'}, "checks_failed is not canonical JSON"),
    ({"checks_failed": '{"a":1,"a":1}'}, "checks_failed is not canonical JSON"),
    ({"more": 1}, "unknown column more"),
])
def test_a_row_of_another_form_is_refused(changes, what):
    check_row(TABLES["value_sources"], VALUE)
    with pytest.raises(ExchangeError, match=f"^value_sources: .*{what}"):
        check_row(TABLES["value_sources"], VALUE | changes)


def test_a_missing_column_a_date_and_a_float_are_checked():
    with pytest.raises(ExchangeError, match="^access: .*no column principal"):
        check_row(ACCESS, {"doc_id": DOC})
    for bad in ("2026-1-1", "20261231", "2026-12-31T00:00:00", ""):
        with pytest.raises(ExchangeError, match="valid_from is not an ISO date"):
            check_row(TABLES["validity"], row("validity", valid_from=bad))
    for bad in (1, float("nan"), float("inf")):
        with pytest.raises(ExchangeError, match="confidence is no finite number"):
            check_row(TABLES["elements"], row("elements", confidence=bad))
    with pytest.raises(ExchangeError, match="bytes is not bytes"):
        check_row(TABLES["store_files"], row("store_files", bytes="x"))


def ids_of(rows: dict[str, list[dict]]) -> str:
    return exchange_id({t: [row_digest(TABLES[t], r) for r in rs] for t, rs in rows.items()})


def test_the_exchange_id_ignores_row_order_and_sees_any_value():
    rows = {t: [row(t), row(t, **{TABLES[t].key[-1]: v})] for t, v in {
        "access": "y", "elements": "y", "value_sources": 2, "units": "y", "store_files": "y"
    }.items()}
    want = ids_of(rows)
    rng = random.Random(SEED6B)
    for _ in range(5):
        tables = list(rows.items())
        rng.shuffle(tables)
        assert ids_of({t: rng.sample(rs, len(rs)) for t, rs in tables}) == want
    other = {"text": "z", "int": 7, "float": 0.5, "bool": False, "date": "2026-01-01",
             "json": "[]", "bytes": b"z"}
    seen = {want}
    for t, rs in rows.items():
        for c in TABLES[t].columns:
            seen.add(ids_of(rows | {t: [rs[0] | {c.name: other[c.type]}, rs[1]]}))
            if c.null:
                seen.add(ids_of(rows | {t: [rs[0] | {c.name: None}, rs[1]]}))
        for changed in ([rs[0]], [*rs, rs[0]], []):
            seen.add(ids_of(rows | {t: changed}))
    n = sum(1 + c.null for t in rows for c in TABLES[t].columns) + 3 * len(rows)
    assert len(seen) == n + 1


def test_the_id_tells_apart_what_a_target_could_mix_up():
    def of(data) -> bytes:
        return row_digest(TABLES["table_rows"], row("table_rows", data=canon(data)))
    values = [1, 1.0, "1", None, "", [], {}, 2**63 - 1, float(2**63), "\x00", "\ufffd", True]
    assert len({of({"v": v}) for v in values} | {of({})}) == len(values) + 1
    title = TABLES["elements"]
    assert row_digest(title, row("elements", title=None)) != row_digest(
        title, row("elements", title=""))


def test_a_row_does_not_move_between_tables_unseen():
    a, b = row("nodes"), row("nodes", node_id="y")
    assert ids_of({"nodes": [a, b], "base_nodes": []}) != ids_of({"nodes": [a], "base_nodes": [b]})


def test_a_later_column_or_table_leaves_the_id_of_an_older_export():
    """1.x may add nullable columns and tables: an export without them keeps its id."""
    from dataclasses import replace

    from adr_store.exchange.model import Column
    more = replace(ACCESS, columns=(*ACCESS.columns, Column("later", "text", True)))
    assert row_digest(more, row("access") | {"later": None}) == row_digest(ACCESS, row("access"))
    digests = [row_digest(ACCESS, row("access"))]
    assert exchange_id({"access": digests, "later": []}) == exchange_id({"access": digests})


def test_what_the_target_decides_is_not_in_the_id():
    t = TABLES["export"]
    assert row_digest(t, row("export")) == row_digest(
        t, row("export", access_enforced=False, complete=False))
    t = TABLES["identity"]
    assert row_digest(t, row("identity")) == row_digest(
        t, row("identity", exchange_id="y", tables=None))


def test_schema_file_is_current_and_named_by_the_version():
    file = records.SCHEMA_DIR / SCHEMA_NAME
    assert file.name == f"exchange-{EXCHANGE_VERSION}.schema.json"
    assert file.read_text(encoding="utf-8") == records.render_schema(schema())
    assert records.schemas()[SCHEMA_NAME] == schema()
    assert set(schema()["properties"]) == set(TABLES)
    assert hashlib.sha256(json.dumps(schema(), sort_keys=True).encode()).hexdigest() == SCHEMAS[
        EXCHANGE_VERSION], "the format changed: give it a new version (docs/exchange-format.md)"


def documented_tables() -> list[tuple[str, list[str]]]:
    """(table, columns) as docs/exchange-format.md lists them under "## Tables": a `#### `name``
    heading with a row per column, and one row per table of the build before repairs."""
    doc = Path(__file__).parents[2] / "docs" / "exchange-format.md"
    part = doc.read_text(encoding="utf-8").split("\n## Tables\n")[1].split("\n## ")[0]
    out: list[tuple[str, list[str]]] = []
    for line in part.splitlines():
        if m := re.match(r"#### `(\w+)`$", line):
            out.append((m[1], []))
        elif m := re.match(r"\| `(base_\w+)` \| `\w+` \| (.*) \|$", line):
            out.append((m[1], re.findall(r"`(\w+)`", m[2])))
        elif m := re.match(r"\| `(\w+)` \|", line):
            out[-1][1].append(m[1])
    return out


def test_the_format_page_lists_every_table_and_column_and_no_other():
    documented = documented_tables()
    assert sorted(t for t, _ in documented) == sorted(TABLES)     # each once
    assert dict(documented) == {t.name: [c.name for c in t.columns] for t in TABLES.values()}
