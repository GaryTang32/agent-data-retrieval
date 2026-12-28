"""The bench source builders (Phase 5 spec §4.1, §5.2, P6).

- `procedures`: the steps of the bench procedure units and their `next_step` edges
  (`common.procedure_steps`).
- `mentions`: per document, `mentions` of the ticket keys, emails, `#channels` and `@users` its
  text names (`patterns.json`), each match its own evidence span. They are typed nodes for exact
  strings, never business relations (P6): which ticket or customer a document is about is not
  in the graph.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from adr_store.graph.sources.common import (
    doc_node_id,
    load_patterns,
    mentions_in,
    procedure_steps,
)

if TYPE_CHECKING:
    from adr_store.graph.build import Emitted, SourceCtx


def procedures(ctx: SourceCtx) -> Emitted:
    nodes, edges, _ = procedure_steps(ctx)
    return nodes, edges


def mentions(ctx: SourceCtx) -> Emitted:
    names = load_patterns()["corpora"]["bench"]["patterns"]
    nodes, edges = [], []
    for d in ctx.store.doc_ids():
        if not ctx.touches(d):
            continue
        ns, es = mentions_in(ctx, doc_node_id(d), d, 0, len(ctx.text(d)), names)
        nodes += ns
        edges += es
    return nodes, edges
