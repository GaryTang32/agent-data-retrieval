"""Graph contracts (Phase 5 spec §5): nodes, bitemporal edges, the closed predicate vocabulary,
ids and the structural check every build must pass."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from adr_eval.corpora import REPO_ROOT
from adr_store.store import StoreError

PREDICATES_PATH = REPO_ROOT / "config" / "graph" / "predicates.json"
NODE_KINDS = ("document", "section", "provision", "concept", "procedure", "faq", "table_record",
              "step", "fr_document", "cfr_part", "agency", "docket", "waterway", "paper",
              "author", "venue", "topic", "system_code", "form", "irm_ref", "ticket", "email",
              "channel", "user", "page")
_SELF_EVIDENT = ("document", "section")  # evidence is the node itself, so may be empty


class GraphError(StoreError):
    """A graph violates its contract, or a graph file is missing, altered or would be
    overwritten."""


class EvidenceRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    doc_id: str
    start: int
    end: int


class Node(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str
    kind: str
    labels: tuple[str, ...]
    evidence: tuple[EvidenceRef, ...]
    attrs: dict[str, Any] = {}


class Edge(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    edge_id: str
    predicate: str
    src: str
    dst: str
    evidence: tuple[EvidenceRef, ...]
    valid_from: date | None
    valid_to: date | None
    valid_reason: Literal["envelope", "no_valid_time"]
    recorded_from: int
    recorded_to: int | None = None


class Predicate(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    domain: tuple[str, ...]
    range: tuple[str, ...]
    cardinality: Literal["one_to_one", "many_to_one", "one_to_many", "many_to_many"]
    versioned: bool
    source: str


def load_predicates(path: Path = PREDICATES_PATH) -> dict[str, Predicate]:
    """The closed vocabulary, by name. Refuses (GraphError) a file that does not parse, repeats
    a name or names a node kind outside `NODE_KINDS`."""
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        preds = [Predicate.model_validate(r) for r in rows]
    except (OSError, ValueError, TypeError, ValidationError) as e:
        raise GraphError(f"{path}: not a valid predicate file: {e}") from e
    out: dict[str, Predicate] = {}
    for p in preds:
        if p.name in out:
            raise GraphError(f"{path}: predicate {p.name!r} is listed twice")
        if bad := [k for k in (*p.domain, *p.range) if k not in NODE_KINDS]:
            raise GraphError(f"{path}: predicate {p.name!r} names unknown node kinds {bad}")
        out[p.name] = p
    return out


def node_id(kind: str, key: str) -> str:
    return f"{kind}:{key}"


def edge_id(predicate: str, src: str, dst: str, evidence: tuple[EvidenceRef, ...]) -> str:
    """First 24 hex of the SHA-256 of the canonical JSON of the four; time fields are left out
    so an unchanged edge keeps its id across builds."""
    payload = json.dumps([predicate, src, dst, [e.model_dump(mode="json") for e in evidence]],
                         sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def merge_nodes(emitted: Iterable[Node]) -> dict[str, Node]:
    """Nodes by id, the rows of one id merged in the order given: the kind must agree, labels
    keep their first-seen order, evidence is the sorted union, attrs the union (a key given two
    different values is refused). GraphError on a conflict. A build merges what its builders
    emit for one document this way (that document's contribution); `merge_contributions`
    merges the contributions of several documents."""
    out: dict[str, Node] = {}
    for n in emitted:
        old = out.get(n.node_id)
        if old is None:
            out[n.node_id] = n
            continue
        if old.kind != n.kind:
            raise GraphError(f"node {n.node_id!r} is emitted as {old.kind} and as {n.kind}")
        clash = sorted(k for k in old.attrs.keys() & n.attrs.keys() if old.attrs[k] != n.attrs[k])
        if clash:
            raise GraphError(f"node {n.node_id!r} is given conflicting attrs {clash}")
        labels = tuple(dict.fromkeys((*old.labels, *n.labels)))
        evidence = tuple(sorted(set(old.evidence) | set(n.evidence),
                                key=lambda e: (e.doc_id, e.start, e.end)))
        out[n.node_id] = old.model_copy(update={"labels": labels, "evidence": evidence,
                                                "attrs": {**n.attrs, **old.attrs}})
    return out


def merge_contributions(rows: Iterable[tuple[str, Node]]) -> dict[str, Node]:
    """The graph's nodes from per-document contributions, (doc_id, node) pairs: the
    contributions of one id merged (`merge_nodes`) in a fixed order, by their first label's
    bytes, then document id. So a node's first label is the byte-smallest first label of its
    contributions (a waterway's display name, Phase 3 P3) whatever documents hold it."""
    ordered = sorted(rows, key=lambda r: (r[1].node_id, r[1].labels[0].encode("utf-8")
                                          if r[1].labels else b"", r[0]))
    return merge_nodes(n for _, n in ordered)


def check_graph(nodes: Mapping[str, Node], edges: Iterable[Edge],
                preds: Mapping[str, Predicate]) -> None:
    """Raise GraphError naming every violation: a node under a wrong key, of an unknown kind,
    without labels or (except document and section) without evidence; an edge with an unknown
    predicate, an endpoint that is not a node, endpoint kinds outside the predicate's domain or
    range, no evidence, an id that is not `edge_id(...)`, an inverted valid interval, or a
    `no_valid_time` edge with dates."""
    problems: list[str] = []
    for key, n in nodes.items():
        if key != n.node_id:
            problems.append(f"node {key!r} is stored under another id {n.node_id!r}")
        if n.kind not in NODE_KINDS:
            problems.append(f"node {key!r} has unknown kind {n.kind!r}")
        if not n.labels:
            problems.append(f"node {key!r} has no labels")
        if not n.evidence and n.kind not in _SELF_EVIDENT:
            problems.append(f"node {key!r} ({n.kind}) has no evidence")
    for e in edges:
        who = f"edge {e.edge_id!r}"
        p = preds.get(e.predicate)
        if p is None:
            problems.append(f"{who}: predicate {e.predicate!r} is not in the vocabulary")
        for end, ends in (("src", p.domain if p else None), ("dst", p.range if p else None)):
            n = nodes.get(getattr(e, end))
            if n is None:
                problems.append(f"{who}: {end} {getattr(e, end)!r} is not a node")
            elif ends is not None and n.kind not in ends:
                problems.append(f"{who}: {end} kind {n.kind!r} is outside {e.predicate} "
                                f"{'domain' if end == 'src' else 'range'} {list(ends)}")
        if not e.evidence:
            problems.append(f"{who}: no evidence")
        if e.edge_id != edge_id(e.predicate, e.src, e.dst, e.evidence):
            problems.append(f"{who}: id is not the hash of predicate, src, dst and evidence")
        if e.valid_from and e.valid_to and e.valid_from > e.valid_to:
            problems.append(f"{who}: valid_from is after valid_to")
        if e.valid_reason == "no_valid_time" and (e.valid_from or e.valid_to):
            problems.append(f"{who}: no_valid_time but has valid dates")
    if problems:
        shown = "; ".join(problems[:10]) + (f"; and {len(problems) - 10} more"
                                            if len(problems) > 10 else "")
        raise GraphError(f"{len(problems)} graph violation(s): {shown}")
