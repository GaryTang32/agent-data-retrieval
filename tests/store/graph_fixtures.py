"""Fixture stores for the Phase 5 graph tests: one per corpus, each with its Phase 4 units
promoted to units/HEAD (and its Phase 3 tables where the corpus has them), a lexical index and,
for gov, the dedup overlay of the index's chunks. Built from the Phase 3 and 4 fixture helpers;
nothing reads `data/` or `.cache/`, and no model is called.

- **gov** (`make_gov_store`): two versions of a 33 CFR 117 excerpt (`tests/fixtures/graph/
  ecfr_117_graph.xml`, the Phase 4 excerpt with only § 117.821 in a state group, North
  Carolina). The older version (`ECFR_OLD`) has no § 117.821 at all (the section the final
  rule below added) and says "within one hour of the requested time" in § 117.40(a), so
  § 117.40(a) has a provision in each version and § 117.5 one shared by both. Beside them the
  33 CFR 165 excerpt, the IRM chapter and three Federal Register documents (`GRAPH_FR_DOCS`):
  a final rule "Drawbridge Operation Regulation; Smith River, NC" (33 CFR 117, docket
  USCG-2025-0101), a proposed rule on 33 CFR 117 and 165 in the same docket, and an FCC rule
  on 47 CFR 73 in two MB dockets: 4 part references, 4 docket rows, and Smith River named once
  by an FR title and once by an eCFR heading.
- **research** (`make_research_store`): the Phase 3 papers manifest, a PDF-like paper whose
  path is the manifest's `local_file` of arXiv 2501.00001 (`paper_survey.txt`: a reference
  list citing the catalogue's DOI 10.1000/x, an arXiv id outside the catalogue and itself, and a
  DOI in the body text), and a markdown reading list (`reading_list.md`: list items with a
  catalogue DOI and arXiv id, one with neither, one outside the catalogue; an arXiv id in
  prose).
- **bench** (`make_bench_store`): the Phase 4 bench runbook, FAQ and KCS article and an
  incident review (`bench_incident.md`) with ticket keys, emails, channels and @-mentions.

For the graph tools (Task 4), `make_gov_graph_store` is the gov store with per-document access
(`GOV_GRAPH_RULES`, synced at the fixed clock `T0`) and its graph built and promoted to
graph/HEAD (`promote_graph`): acme-0 sees the eCFR excerpts and FR 2025-20001 and 2025-20003,
acme-1 the eCFR excerpts and FR 2025-20002 and 2025-20003, globex-0 the IRM chapter only, the
auditor everything.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from adr_eval.corpora.base import Document
from adr_eval.corpora.gov import ecfr_url
from adr_store import dedup, tools
from adr_store.graph.build import build_graph, graph_inputs
from adr_store.graph.overlay import _set_graph_head, write_graph
from adr_store.store import Store
from adr_store.tables.build import build_tables
from adr_store.tables.gate import gate
from tests.store.tables_fixtures import (
    DHS,
    ECFR_NEW,
    ECFR_OLD,
    FCC,
    MANIFEST,
    _doc,
    fr_doc,
)
from tests.store.units_fixtures import (
    BENCH_CONFIG,
    bench_doc,
    ecfr_165_doc,
    irm_doc,
    make_units_store,
    promote_units,
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "graph"
ECFR_117_GRAPH = (FIXTURES / "ecfr_117_graph.xml").read_bytes()
_SMITH_RIVER_GROUP = re.compile(rb'<DIV7 N="G1" TYPE="SUBJGRP">.*?</DIV7>\n', re.DOTALL)
COAST_GUARD = {"id": 2, "name": "Coast Guard", "parent_id": 1}


def ecfr_117_graph_doc(date: str) -> tuple[Document, bytes]:
    """The graph's 33 CFR 117 excerpt as of `date`: the newest (`ECFR_NEW`) as committed; any
    other date without § 117.821 (its state group) and with § 117.40(a) worded otherwise."""
    raw = ECFR_117_GRAPH
    if date != ECFR_NEW:
        raw = _SMITH_RIVER_GROUP.sub(b"", raw).replace(
            b"shall open the draw at the requested time",
            b"shall open the draw within one hour of the requested time")
    return _doc(raw, "xml", date, ecfr_url(33, "117", date))


GRAPH_FR_DOCS: list[tuple[Document, bytes]] = [
    fr_doc("2025-20001", title="Drawbridge Operation Regulation; Smith River, NC",
           published="2025-12-01", effective="2026-01-15", agencies=[DHS, COAST_GUARD],
           cfr=({"title": 33, "part": "117"},), dockets=("Docket No. USCG-2025-0101",)),
    fr_doc("2025-20002", type_="Proposed Rule", title="Regulated Navigation Areas; Bristol "
           "Harbor, Bristol, RI", published="2025-08-01", action="Notice of proposed rulemaking.",
           agencies=[DHS, COAST_GUARD],
           cfr=({"title": 33, "part": "117"}, {"title": 33, "part": "165"}),
           dockets=("Docket No. USCG-2025-0101",)),
    fr_doc("2025-20003", title="Television Broadcasting Services", published="2025-10-01",
           agencies=[FCC], cfr=({"title": 47, "part": "73"},),
           dockets=("MB Docket Nos. 25-1 and 25-2",)),
]

GOV_DOCS: list[tuple[Document, bytes]] = [
    ecfr_117_graph_doc(ECFR_OLD), ecfr_117_graph_doc(ECFR_NEW), ecfr_165_doc(), irm_doc(),
    *GRAPH_FR_DOCS]
DOC_117_OLD, DOC_117_NEW = (d.doc_id for d, _ in GOV_DOCS[:2])

PAPER_PDF_URI = "file://papers/01_surveys/2025_smith_survey_2501.00001.pdf"


def pdf_like(raw: bytes, uri: str) -> tuple[Document, bytes]:
    """A "pdf" given as plain text, taken as its own extraction (as the PDF parser tests do)."""
    doc_id = hashlib.sha256(raw).hexdigest()
    return Document(doc_id, raw.decode("utf-8"), "pdf", "sha256:" + doc_id[:12], uri), raw


def md_doc(raw: bytes, uri: str) -> tuple[Document, bytes]:
    return _doc(raw, "md", "sha256:" + hashlib.sha256(raw).hexdigest()[:12], uri)


RESEARCH_DOCS: list[tuple[Document, bytes]] = [
    MANIFEST, pdf_like((FIXTURES / "paper_survey.txt").read_bytes(), PAPER_PDF_URI),
    md_doc((FIXTURES / "reading_list.md").read_bytes(), "file://research_notes/reading_list.md")]
DOC_MANIFEST, DOC_PAPER, DOC_READING = (d.doc_id for d, _ in RESEARCH_DOCS)


def bench_incident() -> tuple[Document, bytes]:
    raw = (FIXTURES / "bench_incident.md").read_bytes()
    uri = f"{BENCH_CONFIG['documents']['url']}#row=4&doc_id=dsid_fixture_incident"
    return _doc(raw, "md", BENCH_CONFIG["revision"], uri)


BENCH_DOCS: list[tuple[Document, bytes]] = [
    bench_doc("runbook", 1), bench_doc("faq", 2), bench_doc("kcs", 3), bench_incident()]
DOC_INCIDENT = BENCH_DOCS[3][0].doc_id


def _index_and_dedup(path: Path) -> None:
    """A lexical index made active, and the dedup overlay of its chunks written."""
    t = tools.Tools(path)
    t.index("p1-struct", lexical_only=True)
    idx = t.active_index()
    dedup.write_overlay(path, dedup.build(list(idx.chunks.values()), idx.snapshot, idx.chunker))


def make_gov_store(path: Path, *, rules: list[dict] | None = None) -> Store:
    """`GOV_DOCS` with the 3A tables and the gov units promoted, an index and dedup overlay;
    with `rules` (ACL policy rules) the access-control state synced at `T0` too."""
    store = make_units_store(path, GOV_DOCS, rules=rules)
    assert gate(path, build_tables(path, "gov").tables_id, [], 0).promoted
    _index_and_dedup(path)
    promote_units(path, "gov")
    return store


def make_research_store(path: Path) -> Store:
    """`RESEARCH_DOCS` with the research tables and units promoted, an index and dedup."""
    store = make_units_store(path, RESEARCH_DOCS)
    assert gate(path, build_tables(path, "research").tables_id, [], 0).promoted
    _index_and_dedup(path)
    promote_units(path, "research")
    return store


def make_bench_store(path: Path) -> Store:
    """`BENCH_DOCS` with the bench units promoted (bench has no tables), an index and dedup."""
    store = make_units_store(path, BENCH_DOCS)
    _index_and_dedup(path)
    promote_units(path, "bench")
    return store


FR_URI = "https://www.federalregister.gov/api/v1/documents/"
GOV_GRAPH_RULES = [
    {"match": {"uri_prefix": FR_URI + "2025-20001."}, "access": ["group:acme/0"]},
    {"match": {"uri_prefix": FR_URI + "2025-20002."}, "access": ["group:acme/1"]},
    {"match": {"uri_prefix": FR_URI}, "access": ["tenant:acme"]},
    {"match": {"uri_prefix": "https://www.ecfr.gov/"}, "access": ["tenant:acme"]},
    {"match": {"uri_prefix": "https://www.irs.gov/"}, "access": ["tenant:globex"]},
]
DOC_FR1, DOC_FR2, DOC_FR3 = (d.doc_id for d, _ in GRAPH_FR_DOCS)


def promote_graph(path: Path) -> str:
    """Build the store's graph by code and make it graph/HEAD (as the graph merge gate would
    after a first build); the graph id."""
    graph_id, _ = write_graph(path, build_graph(graph_inputs(path)), None)
    _set_graph_head(path, graph_id)
    return graph_id


def make_gov_graph_store(path: Path) -> Store:
    """`make_gov_store` with `GOV_GRAPH_RULES` and its graph promoted to graph/HEAD."""
    store = make_gov_store(path, rules=GOV_GRAPH_RULES)
    promote_graph(path)
    return store


MAKERS = {"gov": make_gov_store, "research": make_research_store, "bench": make_bench_store}


# -- navigation tree stores (Task 7) -----------------------------------------------------------

BENCH_URL = BENCH_CONFIG["documents"]["url"]
# the Slack FAQ for group acme/0 only, every other bench document for tenant acme: acme-1 sees no
# Slack document (Review Focus 5: the slack group is absent from its root index)
BENCH_TREE_RULES = [
    {"match": {"uri_prefix": f"{BENCH_URL}#row=2&"}, "access": ["group:acme/0"]},
    {"match": {"uri_prefix": BENCH_URL}, "access": ["tenant:acme"]},
]


def bench_md(row: int, title: str, system: str, body: str = "") -> tuple[Document, bytes]:
    """A bench document rendered as the bench adapter renders one (title, source line, body)."""
    raw = f"# {title}\n\nSource: {system}\n\n{body or f'Body of document {row}.'}\n".encode()
    return _doc(raw, "md", BENCH_CONFIG["revision"], f"{BENCH_URL}#row={row}&doc_id=dsid_t{row}")


def make_bench_graph_store(path: Path, docs: list[tuple[Document, bytes]] | None = None, *,
                           rules: list[dict] | None = None) -> Store:
    """A bench store of `docs` (default `BENCH_DOCS`) with ACL state when `rules` are given (at
    `T0`), its units promoted, an index and dedup, and its graph promoted to graph/HEAD."""
    store = make_units_store(path, BENCH_DOCS if docs is None else docs, rules=rules)
    _index_and_dedup(path)
    promote_units(path, "bench")
    promote_graph(path)
    return store


def big_bench_docs(n_big: int = 60, n_small: int = 20) -> list[tuple[Document, bytes]]:
    """`n_big` gmail threads whose titles take about 200 bytes each (so their group's index
    exceeds 10 KB, and no further facet is coherent in it: channel is Slack's only) and
    `n_small` confluence pages."""
    words = ("quarterly", "capacity", "review", "follow-up", "customer", "escalation",
             "contract", "renewal", "pricing", "migration", "latency", "incident")
    out = []
    for i in range(n_big):
        title = f"Thread {i:03d}: " + " ".join(words[(i + k) % len(words)] for k in range(24))
        out.append(bench_md(100 + i, title[:200], "gmail"))
    for i in range(n_small):
        out.append(bench_md(300 + i, f"Confluence page {i:02d}", "confluence"))
    return out
