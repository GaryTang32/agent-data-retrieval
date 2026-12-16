"""Phase 5 retrieval harness (spec §7, §14, ruling P11, constraint 3): the `p5-ppr` system, the
metrics of every golden set it is measured on, and its dev-only tuning. No model is called here.
The Phase 4 harness (`adr_eval.phase4`) is the model and is reused, not copied: pieces, the
2,000-token cut, the `touches` recall, the chunk and unit systems and the rule and procedure
scores are its own.

**Golden sets** (`GOLDENS`, `load_items`):
- `gov-graph`, `research-graph` (`GRAPH_DIRS`: the directories `golden.graph` owns,
  `GOV_GRAPH_DIR` and `RESEARCH_GRAPH_DIR`; `golden.graph.GraphItem` lines): each phrased item
  (`question` set) as a `P5Item` whose gold is its `gold_evidence`. Until `adr-eval golden graph
  --gen` generates them they are absent: `GoldenMissing` (a `RunError`) says so, `adr-eval
  p5-retrieval` reports the run skipped and `tune_ppr` leaves the set out.
- `gov-rules`, `gov-procedures`, `bench-procedures`: `phase4.load_items` (`P4Item`s).
- `gov-v0.2` (`V02_PATH`, the committed gov v0.2 items, rejected ones left out): `P5Item`s
  whose gold is the item's `evidence`, with its question type (`qtype`); `groups` are one group
  per span until a run attaches the copy groups (`v02_groups`, below).

**Systems** (`SYSTEMS`, `build_system5`). `p2-default`, `p4-units` and `p4-unit-search` are
`phase4.build_system`'s, run as `run_p4` runs them (the same rankings for the same items);
`p4-units` routes by item type (P21), so it runs on the rule and procedure sets only.

`p5-ppr` (`PprSystem`, §7) for one item, as `config["p2_caller"]` (`user:auditor`):
1. **View.** The caller's visible subgraph of graph/HEAD (`graph.view.visible`, P8), of the
   documents of the caller's access that `p2-default`'s filters for the item admit (its `as_of`,
   P36), exactly as the graph tools scope a call (`Tools._graph_scope`).
2. **Seeds** (`tools_graph.text_seeds`, the function `related(text=)` uses): the visible nodes
   whose labels occur in the question, longest match first (`w_lex` each), and the section nodes
   of the top `k_seed` chunks of `p2-default`'s ranking for the item (after its dedup;
   `w_dense` times the score over the best score).
3. **Walk.** `graph.ppr.ppr` on the view: `damping`, `ITERATIONS` (30) fixed steps, the
   predicates `contains` and `near_duplicate_of` (`STRUCTURAL`) weighted `structural` and every
   other predicate 1.0 (`predicate_weights`; `config/graph/ppr.json` stays the defaults of the
   `related` tool, whose two weights are those of `structural` 0.5).
4. **Rank.** The section and unit nodes (`tools_graph.RELATED_KINDS`) by mass, then id. A
   section gives the chunks of the store's active index that start inside it (in document
   order), a unit node its visible evidence spans; a piece lying inside a piece already given
   is not given again and one overlapping pieces already given is trimmed to its uncovered
   parts (`uncovered`; each a piece, the verbatim slice), so no character is given twice; a
   node with nothing new is passed over. Nodes are taken while fewer
   than `depth` (`DEPTH`, 100) ranked items are out or their tokens are under `budget`.

`p5-pages` (`PagesSystem`, §14.1, §16.2 L5) for one item, as `config["p2_caller"]`:
`p4-unit-search`'s hits (`phase4.UnitSystem.search_hits`: unit id, score, pieces) plus the hits
of a page index: a `units.index.UnitIndex`, lexical-only and built in memory, over the caller's
pages (`GraphView.pages` of the view `p5-ppr` would use, `caller_view`: the view's page-worthy
concepts by degree in the view, only visible claims;
`graph.pages.page_docs`, type `concept` with the corpus's concept field weights of the unit
tuning). The two pools are fused as the unit index fuses its lexical pool (`scaled`: each score
over its pool's best, `units.index.fuse` at `w = 1`) and merged by score, then id. A unit keeps
`p4-unit-search`'s pieces unchanged; a page's pieces are its visible claims' spans, the verbatim
text, each trimmed to what no earlier piece gave (`uncovered`, as `p5-ppr` trims), so a page
counts by the spans its claims quote and no character's tokens count twice (a page with nothing
new gives no piece). The rendered framing (headings, sources) is not a piece.

`p5-communities` (`CommunitiesSystem`, §8, §14.1, §16.2 L3, ruling P24) for one item, as
`config["p2_caller"]`: on an overview item (`qtype` "overview", `OVERVIEW`) the communities of
the view `p5-ppr` would use (`PprSystem.view`), at corpus scope (`graph.communities`: computed
on first use and cached write-once in the store), and the two of them (`N_COMMUNITIES`) holding
the most of `p5-ppr`'s seed mass for the item (`PprSystem.seeds`, §7 step 1;
`communities.seeded`) take the first two places, each one piece, its summary
(`SummaryPiece`), ahead of `p2-default`'s ranking for the item, unchanged; a summary is
prepended only while the summaries' tokens stay within the budget, so none is ever cut. On any
other item it is `p2-default`, unchanged. A summary piece's tokens are its whole text's, it takes
one of the ten places of Recall@10, and it touches only the gold evidence its quoted spans
(`SummaryPiece.quoted`) overlap: its own span is none (no document); one the budget cuts (never
the case in `p5-communities`) touches nothing.

**L5's items** (P23, `select_l5_items`): the items whose question names a page-worthy concept
of `user:auditor`'s default view of graph/HEAD (`auditor_page_worthy`: selection by degree in
the view, `graph.pages.view_page_worthy`) by the longest-match lexical scan of the question
against the graph's lexicon (`tools_graph.lexicon_scan`, an n-gram matching only through a
page-worthy concept), fixed by code before any result. `config["l5_items"]` true restricts a
run to them (`l5_items`, recorded in the run config as `l5_items`), whatever the system.

The parameters (`damping`, `w_lex`, `k_seed`, `structural`, and `w_dense`, fixed at 1.0) are the
corpus's entry of `config/graph/tuning.json` (`load_tuning`; `DEFAULT_PARAMS` when it has none),
or `config["ppr_params"]` when given.

**Metrics** (`score_item`, §14.2; tokens at the cut, `tokens`, everywhere):
- `gov-graph`, `research-graph`: `recall`, evidence recall at 2,000 tokens: the share of
  `gold_evidence` spans a piece of the cut touches (`evidence_recall` = `phase4.rule_recall`,
  the Phase 0 `touches` rule; every piece type counts by the span it quotes).
- `gov-rules`: `phase4.score_rule` (rule-ID recall at 2,000 tokens and its companions).
- `gov-procedures`, `bench-procedures`: `phase4.score_procedure` (Hit@5 and its companions).
- `gov-v0.2`: `recall` as for the graph sets, over the item's evidence spans; beside it
  `recall@10` and `ndcg@10`, the Phase 1 functions (`scoring.retrieval_metrics`) over the
  item's evidence groups and the first ten pieces of the ranked list (each piece standing for
  a chunk: for `p2-default` they are its chunks; among them a summary piece stands for the
  spans it quotes, `places_recall`, `places_ndcg`). An item without evidence (`insufficient`) has
  None for each. The groups are a recorded choice (`config["v02_groups"]`, run config
  `groups`): `copy-groups` (the default; `v02_groups`: each span with its identical copies in
  the gov corpus, `scoring.evidence_groups` over the items of `V02_PATH`, as Phase 1 credits
  them; the gov corpus must load) or `per-span` (one group per span, no corpus needed).

**Runs** (`run_p5`) write `<out_root>/<golden>-<system>-<split>-p5-<started>/p5.json` (config,
summary, rows) under `runs/` (local, gitignored; `OUT_ROOT`, which the tests redirect).

**Tuning** (`tune_ppr`, §7): every point of `PPR_GRID` (216: in `PARAMS` order, values as
listed; `w_dense` is not a dimension, it is fixed at 1.0, `FIXED`, since the walk normalises
the seeds and only the w_lex : w_dense ratio matters, so each point is a distinct effective
configuration) is scored on the dev items of the goldens given (`OBJECTIVE`): the macro mean of
the per-set means of each set's headline metric (`HEADLINE`: evidence or rule-ID recall, Hit@5),
each set weighing equally; the best wins, ties to the earlier point. The corpus's entry of
`TUNING_PATH` is written with the parameters, `fixed`, `edge` (the tuned parameters at the
smallest or largest value of their grid: the 4A lesson), the score, the per-set means, the
objective and the dev counts. Recall at 2,000 tokens reads spans only, so tuning reads gov v0.2
per span.

**Comparisons** (`compare`, `adr-eval p5-compare`; §16.2): `run_b − run_a` of two p5-retrieval
runs (same golden set, split, budget, groups and L5 restriction) or of two arms of one agent
comparison (`agent5`: same kind, split, model, prompt version and caps), the rows paired by
item id; runs scoring other items are refused with their counts, never intersected, as are two
p5-retrieval runs on different graphs, and an agent run whose `summary.json` is not complete,
has fewer items done than planned, or names a served model other than the run's (the
profile's) model (FR4). Per metric
(`metrics_of`; G `exact`, `f1`, N `found`, and `tokens`) the paired difference and its 95%
interval (`phase4._ci`: paired bootstrap, 10,000 resamples, seed 20261108) over the items
scoring it in both, the median per-item tokens of each (prompt plus completion for an agent
row), and the same per question type (`by_qtype`) when the rows record one (gov v0.2). Totals
only: no item id. **Beats** (`beats`): the accuracy route (the headline's lower bound above
+`MARGIN`, no point loss, a difference below −`MARGIN`, on any other set the layer is run on)
or the token route (lower bound above −`MARGIN` at median tokens at most `TOKEN_RATIO` × the
reference's), every bound, difference and token count read at `ROUND` (9) decimals so that a
value on the boundary up to float error is on it. **Latency** (`latency`, `adr-eval
p5-latency`): per-item wall clock of a system's ranking and of its references' (`REFERENCES`),
built once in one process, over `runs` repeats (per-item caches dropped each repeat), pooled;
median and p95 (nearest rank); acceptable at median ≤ `LAT_MEDIAN` × and p95 ≤ `LAT_P95` ×
the reference's. Wall clock is read here only (`LATENCY_CLOCK`), never in T2.

**Verdicts** (`verdicts`, `adr-eval p5-verdicts`; §16.2's table, P23–P25), each layer of
`LAYERS` kept, dropped or not measured; any input absent gives "not measured", never "kept".
Every comparison must be of test items; the p5 runs of the evidence must read one graph per
corpus and each p5 system one `system_config` per corpus (`_one_graph`, FR6); L2 and L3 refuse
an L5-restricted run:
- L1 `graph_tools`: comparison G (flat arm a, graph arm b) beats, and K2, the graph arm's
  exact-set accuracy on the test items, ≥ `K2_MIN` (0.90).
- L2 `ppr`: `p5-ppr` against the stronger of `p2-default` and `p4-unit-search` on each set
  (the higher reference mean of its headline; recorded per set; both references compared with
  one p5-ppr run) beats on both graph sets with
  no point loss on gov-rules, gov-procedures, bench-procedures and gov v0.2, at acceptable
  latency on both graph sets.
- L3 `communities`: `p5-communities` against `p2-default` on gov v0.2 test, its overview items
  (`by_qtype`) only.
- L4 `tree`: comparison N (flat arm a, tree arm b) beats, and N1 (`adr graph lint --json`) and
  F1 (`adr graph facets --json`: every failing facet's failures listed) pass.
- L5 `pages`: `p5-pages` against `p4-unit-search` beats on L5's gov v0.2 test items
  (`select_l5_items`) and on gov-rules test.
`write_layers` writes the switches (`LAYERS_PATH`): kept `on`, dropped `off`, not measured
`not_measured`; only `on` is served by `adr mcp` and the tree.
"""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import math
import statistics
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from adr_eval import phase4, runner
from adr_eval.corpora import REPO_ROOT
from adr_eval.golden.graph import GOV_GRAPH_DIR, RESEARCH_GRAPH_DIR
from adr_eval.models import Evidence
from adr_eval.phase4 import (
    DEPTH,
    HIT_K,
    RECALL_K,
    TOKEN_BUDGET,
    UNIT_DEPTH,
    ChunkSystem,
    Piece,
    budget_cut,
    n_tokens,
    rule_recall,
    score_procedure,
    score_rule,
    summarize,
)
from adr_eval.runner import RunError
from adr_eval.scoring.retrieval_metrics import ndcg_at_k, recall_at_k
from adr_store.tools_graph import LAYERS_PATH

SYSTEMS = ("p2-default", "p4-units", "p4-unit-search", "p5-ppr", "p5-pages", "p5-communities")
GOLDENS = ("gov-graph", "research-graph", "gov-rules", "gov-procedures", "bench-procedures",
           "gov-v0.2")
CORPUS = {"gov-graph": "gov", "research-graph": "research", "gov-rules": "gov",
          "gov-procedures": "gov", "bench-procedures": "bench", "gov-v0.2": "gov"}
KIND = {"gov-graph": "evidence", "research-graph": "evidence", "gov-rules": "rule",
        "gov-procedures": "procedure", "bench-procedures": "procedure", "gov-v0.2": "evidence"}
HEADLINE = {"evidence": "recall", "rule": "recall", "procedure": f"hit@{HIT_K}"}
EVIDENCE_METRICS = ("recall", "tokens")
V02_METRICS = ("recall", "recall@10", "ndcg@10", "tokens")
PROCEDURE_METRICS = (*phase4.PROCEDURE_METRICS, "tokens")
PPR_GRID = {"damping": (0.5, 0.65, 0.8, 0.9), "w_lex": (0.0, 0.25, 0.5, 1.0, 2.0, 4.0),
            "k_seed": (5, 10, 20), "structural": (0.25, 0.5, 1.0)}
PARAMS = ("damping", "w_lex", "k_seed", "structural")     # the tuned parameters, grid order
FIXED = {"w_dense": 1.0}    # ppr() normalises the seeds: only w_lex / w_dense matters
STRUCTURAL = ("contains", "near_duplicate_of")   # weighted `structural`; every other one 1.0
DEFAULT_PARAMS = {"w_lex": 1.0, "w_dense": 1.0, "k_seed": 10, "damping": 0.65,
                  "structural": 0.5}
GROUPS = ("copy-groups", "per-span")   # gov v0.2 evidence groups for Recall@10 / nDCG@10
OBJECTIVE = ("macro mean over the golden sets given of each set's mean headline metric on its "
             "dev items (each set weighs equally; items without a gold left out)")
OVERVIEW = ("overview",)            # the question types p5-communities prepends summaries to
N_COMMUNITIES = 2                   # the seeded communities p5-communities prepends (P24)
# the graph sets' directories are owned by `golden.graph` (Task 10), which writes them
GRAPH_DIRS = {"gov-graph": GOV_GRAPH_DIR, "research-graph": RESEARCH_GRAPH_DIR}
V02_PATH = REPO_ROOT / "golden" / "gov" / "v0.2" / "items.jsonl"
FORMAT = "p5-retrieval@1"
OUT_ROOT = Path("runs")   # where `adr-eval p5-retrieval` writes by default (tests redirect it)
TUNING_PATH = REPO_ROOT / "config" / "graph" / "tuning.json"

# §16.2 result criteria and layer gates (P25; Task 13)
MARGIN = 0.02; TOKEN_RATIO = 0.8; LAT_MEDIAN = 2.0; LAT_P95 = 3.0  # noqa: E702
ROUND = 9           # decimals the gates read bounds, differences and token counts at (1e-9)
LAYERS = ("graph_tools", "ppr", "communities", "tree", "pages")   # = tools_graph.LAYER_NAMES
CRITERIA = {"graph_tools": "L1", "ppr": "L2", "communities": "L3", "tree": "L4", "pages": "L5"}
SWITCH = {"kept": "on", "dropped": "off", "not_measured": "not_measured"}
K2_MIN = 0.90
L2_TARGETS = ("gov-graph", "research-graph")
L2_OTHERS = ("gov-rules", "gov-procedures", "bench-procedures", "gov-v0.2")
L2_REFERENCES = ("p2-default", "p4-unit-search")
L5_SETS = ("gov-v0.2", "gov-rules")
REFERENCES = {"p5-ppr": L2_REFERENCES, "p5-communities": ("p2-default",),
              "p5-pages": ("p4-unit-search",)}     # what `latency` times beside each system
AGENT_METRICS = {"G": ("exact", "f1", "tokens"), "N": ("found", "tokens")}
AGENT_HEADLINE = {"G": "exact", "N": "found"}
EVIDENCE_KEYS = ("G", "K2", "N", "N1", "F1", "L2", "latency", "L3", "L5")
STRATIFICATION = ("the user's stratification (Task 15), pre-registered before the test run: "
                  "within_caps when the item's plan answers it from what the graph arm is shown "
                  "within G_MAX_CALLS replies, else cap_bound; reported beside K2 and L1, which "
                  "read every test item (P25)")
COMPARE_FORMAT = "p5-compare@1"
LATENCY_FORMAT = "p5-latency@1"
LATENCY_CLOCK = time.perf_counter   # latency timing only (never in T2); tests replace it


class GoldenMissing(RunError):
    """A golden set's items file is not there (the graph sets until Task 10 generates them)."""


# -- items -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class P5Item:
    """An evidence item (the graph sets, gov v0.2) as the harness reads it."""

    id: str
    question: str
    as_of: date | None
    split: str
    kind: Literal["evidence"] = "evidence"
    gold: tuple[Evidence, ...] = ()                  # the spans recall counts
    groups: tuple[tuple[Evidence, ...], ...] = ()    # gov v0.2: evidence groups (Recall@10)
    template: str | None = None                      # graph sets: the item's template
    part: str | None = None
    qtype: str | None = None                         # gov v0.2: the item's question type


def golden_file(golden: str) -> Path:
    if golden in GRAPH_DIRS:
        return GRAPH_DIRS[golden] / "items.jsonl"
    if golden == "gov-v0.2":
        return V02_PATH
    return phase4._golden_file(golden)


def _missing(golden: str, path: Path) -> GoldenMissing:
    how = ("Task 10's `adr-eval golden graph --gen` generates it" if golden in GRAPH_DIRS
           else f"run `adr-eval golden {golden.split('-')[1]} --gen`" if golden != "gov-v0.2"
           else "restore it from git")
    return GoldenMissing(f"{path}: golden set {golden} not found; {how}")


def _graph_item(obj: dict) -> P5Item | None:
    if obj.get("question") is None:          # drawn but not phrased: not an item of the set
        return None
    gold = tuple(Evidence.model_validate(e) for e in obj["gold_evidence"])
    as_of = obj.get("as_of")
    return P5Item(obj["item_id"], obj["question"],
                  date.fromisoformat(as_of) if isinstance(as_of, str) else as_of,
                  obj["split"], gold=gold, groups=tuple((e,) for e in gold),
                  template=obj.get("template"))


def load_items(golden: str) -> list:
    """The items of `golden` (`GOLDENS`), sorted by id: `P5Item`s for the evidence sets,
    `phase4.P4Item`s for the rule and procedure sets (module docstring). `GoldenMissing` when
    its items file is not there."""
    from adr_eval.models import jsonl_lines
    from adr_eval.models import load_items as load_golden_items

    if golden not in GOLDENS:
        raise RunError(f"unknown golden set {golden!r}; one of {', '.join(GOLDENS)}")
    path = golden_file(golden)
    if not path.is_file():
        raise _missing(golden, path)
    if KIND[golden] != "evidence":
        return phase4.load_items(golden)
    if golden in GRAPH_DIRS:
        try:
            rows = [json.loads(x) for x in jsonl_lines(path.read_text(encoding="utf-8"))]
            items = [i for i in map(_graph_item, rows) if i is not None]
        except (ValueError, KeyError, TypeError) as e:
            raise RunError(f"{path}: not a graph golden set ({e})") from e
        return sorted(items, key=lambda i: i.id)
    items = [P5Item(i.id, i.question, i.as_of, i.split or "none", gold=tuple(i.evidence),
                    groups=tuple((e,) for e in i.evidence), qtype=i.qtype)
             for i in load_golden_items(path) if i.status != "rejected"]
    return sorted(items, key=lambda i: i.id)


def v02_groups(items: list[P5Item], how: str) -> list[P5Item]:
    """gov v0.2 items with the evidence groups `how` (`GROUPS`) names: `per-span` as loaded
    (one group per span); `copy-groups` each span with its identical copies in the gov corpus
    (`scoring.evidence_groups.build_all` over the non-rejected items of `V02_PATH` and the
    loaded corpus's documents). RunError when the corpus does not load."""
    from adr_eval.models import load_items as load_golden_items
    from adr_eval.scoring import evidence_groups

    if how not in GROUPS:
        raise RunError(f"v02_groups must be one of {', '.join(GROUPS)}, got {how!r}")
    if how == "per-span":
        return items
    loaded = runner.load_checked_corpus("gov")
    golden = [i for i in load_golden_items(V02_PATH) if i.status != "rejected"]
    groups = evidence_groups.build_all(golden, loaded.docs)
    return [replace(i, groups=tuple(tuple(g) for g in groups[i.id])) if groups.get(i.id)
            else i for i in items]


# -- metrics -----------------------------------------------------------------------------------

def evidence_recall(pieces: list[Piece], gold: list[Evidence]) -> float:
    """The share of gold evidence spans a piece touches (`phase4.rule_recall`)."""
    return rule_recall(pieces, gold)


@dataclass(frozen=True)
class _AsChunk:
    chunk_id: str
    doc_id: str
    char_start: int
    char_end: int


def as_chunk(p: Piece) -> _AsChunk:
    """A piece standing for a chunk in the Phase 1 metrics (its id names source and span)."""
    return _AsChunk(f"{p.source}@{p.doc_id}:{p.char_start}-{p.char_end}", p.doc_id,
                    p.char_start, p.char_end)


@dataclass(frozen=True)
class SummaryPiece(Piece):
    """A community summary as one piece (P24): `text` is the summary, whose tokens count; it
    has no span of its own (`doc_id` ""), and touches only the spans it quotes (`quoted`,
    `graph.model.EvidenceRef`s)."""

    quoted: tuple = ()


def spans_of(p: Piece) -> list[Piece]:
    """What a piece touches with: itself, or a summary's quoted spans (one piece each)."""
    if isinstance(p, SummaryPiece):
        return [Piece(r.doc_id, r.start, r.end, "", p.source) for r in p.quoted]
    return [p]


def _place_touches(place: Piece, group: list[Evidence]) -> bool:
    from adr_eval.scoring.retrieval_metrics import touches

    return any(touches(as_chunk(s), group) for s in spans_of(place))


def places_recall(places: list[Piece], groups: list[list[Evidence]], k: int = RECALL_K
                  ) -> float:
    """`recall_at_k` over pieces as places, a summary touching by its quoted spans."""
    if not groups:
        return 0.0
    top = places[:k]
    return sum(any(_place_touches(p, g) for p in top) for g in groups) / len(groups)


def places_ndcg(places: list[Piece], groups: list[list[Evidence]], k: int = RECALL_K) -> float:
    """`ndcg_at_k` over pieces as places (binary gain, the first not-yet-credited group a
    place touches is credited; a repeated place is skipped), a summary touching by its quoted
    spans."""
    if not groups:
        return 0.0
    dcg, seen, credited = 0.0, set(), set()
    for i, p in enumerate(places[:k], 1):
        pid = as_chunk(p).chunk_id
        if pid in seen:
            continue
        seen.add(pid)
        j = next((j for j, g in enumerate(groups) if j not in credited
                  and _place_touches(p, g)), None)
        if j is not None:
            credited.add(j)
            dcg += 1.0 / math.log2(i + 1)
    ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(k, len(groups)) + 1))
    return dcg / ideal


def metrics_of(golden: str) -> tuple[str, ...]:
    kind = KIND[golden]
    if kind == "rule":
        return phase4.RULE_METRICS
    if kind == "procedure":
        return PROCEDURE_METRICS
    return V02_METRICS if golden == "gov-v0.2" else EVIDENCE_METRICS


def score_item(golden: str, item, ranked: list[list[Piece]], *, sections: dict | None = None,
               budget: int = TOKEN_BUDGET) -> dict:
    """The row metrics of `item` of `golden` for a system's ranked items (module
    docstring); `sections` (`phase4.irm_section_map`) keys the procedure sets' ranks."""
    kind = KIND[golden]
    if kind == "rule":
        return score_rule(item, ranked, budget)
    pieces = [p for it in ranked for p in it]
    cut = budget_cut(pieces, budget)
    if cut and isinstance(cut[-1], SummaryPiece) and cut[-1] is not pieces[len(cut) - 1]:
        cut[-1] = replace(cut[-1], quoted=())     # a summary cut by the budget touches nothing
    tokens = sum(n_tokens(p.text) for p in cut)
    if kind == "procedure":
        return {**score_procedure(item, ranked, sections or {}), "tokens": tokens}
    touching = [s for p in cut for s in spans_of(p)]
    out = {"recall": evidence_recall(touching, list(item.gold)) if item.gold else None,
           "tokens": tokens}
    if golden == "gov-v0.2":
        groups = [list(g) for g in item.groups]
        if any(isinstance(p, SummaryPiece) for p in pieces[:RECALL_K]):
            out["recall@10"] = places_recall(pieces, groups) if groups else None
            out["ndcg@10"] = places_ndcg(pieces, groups) if groups else None
        else:
            top = [as_chunk(p) for p in pieces[:RECALL_K]]
            out["recall@10"] = recall_at_k(top, groups, RECALL_K) if groups else None
            out["ndcg@10"] = ndcg_at_k(top, groups, RECALL_K) if groups else None
    return out


def summarize5(rows: list[dict], golden: str) -> dict:
    """Means of every metric of `golden` (each over the items where it is defined, with its
    count), pooled, by part (rule items), by template (the graph sets) and by question type
    (gov v0.2, whose rows record their `qtype`)."""
    if KIND[golden] == "rule":
        return summarize(rows, "rule")
    keys = metrics_of(golden)

    def block(rs: list[dict]) -> dict:
        return {"n": len(rs),
                **{k: phase4._mean([r["metrics"][k] for r in rs]) for k in keys},
                "n_defined": {k: sum(r["metrics"][k] is not None for r in rs) for k in keys}}

    out = {"pooled": block(rows)}
    templates = sorted({r["template"] for r in rows if r.get("template")})
    if templates:
        out["by_template"] = {t: block([r for r in rows if r.get("template") == t])
                              for t in templates}
    qtypes = sorted({r["qtype"] for r in rows if r.get("qtype")})
    if qtypes:
        out["by_qtype"] = {q: block([r for r in rows if r.get("qtype") == q]) for q in qtypes}
    return out


# -- parameters --------------------------------------------------------------------------------

def check_params(params: dict) -> dict:
    """The PPR parameters of `params` (`DEFAULT_PARAMS`' keys; `w_dense` 1.0 when absent;
    others ignored), checked; RunError naming the first bad one."""
    if not isinstance(params, dict):
        raise RunError(f"PPR parameters must be an object, got {params!r}")
    out = {}
    for k in DEFAULT_PARAMS:
        v = params.get(k, FIXED.get(k))
        if k == "k_seed":
            ok = isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= DEPTH
        else:
            ok = isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) \
                and v >= 0 and (k != "damping" or v <= 1)
        if not ok:
            raise RunError(f"PPR parameter {k} must be "
                           + (f"an integer from 1 to {DEPTH}" if k == "k_seed" else
                              "a number from 0 to 1" if k == "damping" else
                              "a number of at least 0") + f", got {v!r}")
        out[k] = v
    return out


def predicate_weights(structural: float) -> dict[str, float]:
    """Every predicate's walk weight: `structural` for `STRUCTURAL`, 1.0 for the others."""
    return {p: float(structural) if p in STRUCTURAL else 1.0 for p in _predicate_names()}


@functools.cache
def _default_weight() -> float:
    """`ppr.json`'s weight of a predicate the walk weights do not list (none: they list every
    predicate, `predicate_weights`)."""
    from adr_store.graph.ppr import load_ppr_config

    return load_ppr_config().default_weight


@functools.cache
def _predicate_names() -> tuple[str, ...]:
    from adr_store.graph.model import load_predicates

    return tuple(sorted(load_predicates()))


def effective(params: dict) -> tuple:
    """What a parameter set changes in the walk: damping, the w_lex : w_dense ratio (the seeds
    are normalised), k_seed and the predicate weights."""
    p = check_params(params)
    ratio = math.inf if p["w_dense"] == 0 else p["w_lex"] / p["w_dense"]
    return (p["damping"], ratio, p["k_seed"], tuple(predicate_weights(p["structural"]).items()))


def _read_tuning(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RunError(f"{path}: not readable JSON ({e})") from e
    if not isinstance(data, dict):
        raise RunError(f"{path}: expected an object of corpus entries")
    return data


def load_tuning(corpus: str, path: Path | None = None) -> dict:
    """The PPR parameters of `corpus` in the tuning file (`TUNING_PATH`), checked;
    `DEFAULT_PARAMS` when the file or the corpus's entry is absent."""
    entry = _read_tuning(TUNING_PATH if path is None else Path(path)).get(corpus)
    return dict(DEFAULT_PARAMS) if entry is None else check_params(entry)


def write_tuning(corpus: str, entry: dict, path: Path | None = None) -> Path:
    """Replace `corpus`'s entry of the tuning file (others kept); the path written."""
    path = TUNING_PATH if path is None else Path(path)
    data = _read_tuning(path)
    data[corpus] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


# -- the p5-ppr system -------------------------------------------------------------------------

def uncovered(start: int, end: int, taken: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The parts of [start, end) that no span of `taken` covers, in order (empty when one
    holds it all)."""
    out, pos = [], start
    for a, b in sorted(taken):
        if b <= pos or a >= end:
            continue
        if a > pos:
            out.append((pos, a))
        pos = max(pos, b)
        if pos >= end:
            break
    if pos < end:
        out.append((pos, end))
    return out


class Covered:
    """The spans given so far in one document, kept as their union: sorted, disjoint,
    non-adjacent intervals. `uncovered(start, end)` equals `uncovered(start, end, taken)` over
    every non-empty span `add`ed (it depends on the union only) at a bisection's cost instead of
    a sort of every span given; `p5-ppr` gives thousands of pieces an item, over every tuning
    point. An empty span covers nothing and is not kept (a piece always holds a character)."""

    def __init__(self) -> None:
        self.starts: list[int] = []
        self.ends: list[int] = []

    def add(self, a: int, b: int) -> None:
        if a >= b:
            return
        i = bisect_left(self.ends, a)              # the first interval ending at or after a
        j = bisect_right(self.starts, b)           # the intervals starting at or before b
        if i < j:                                  # overlapping or adjacent: merge them
            a, b = min(a, self.starts[i]), max(b, self.ends[j - 1])
        self.starts[i:j] = [a]
        self.ends[i:j] = [b]

    def uncovered(self, start: int, end: int) -> list[tuple[int, int]]:
        out, pos = [], start
        for k in range(bisect_right(self.ends, start), len(self.starts)):
            a, b = self.starts[k], self.ends[k]
            if a >= end:
                break
            if a > pos:
                out.append((pos, a))
            pos = max(pos, b)
            if pos >= end:
                break
        if pos < end:
            out.append((pos, end))
        return out


def caller_view(store, graph, access: frozenset[str] | None, f, cache: dict):
    """The caller's visible subgraph of `graph` under the filters `f`: the documents of the
    caller's `access` (None: every document) that the applicability overlay admits under `f`
    (`graph.view.visible`, as `Tools._graph_scope` makes it for a graph call), memoised in
    `cache` by the filters."""
    from adr_store.applicability import load_overlay
    from adr_store.graph import view as graph_view

    key = ("view", json.dumps(f.to_dict(), sort_keys=True, default=str))
    if key in cache:
        return cache[key]
    everything = store.doc_ids()
    docs = everything if access is None else [d for d in everything if d in access]
    hidden = access is not None and len(docs) < len(everything)
    if "overlay" not in cache:
        cache["overlay"] = load_overlay(store.path, store.snapshot_id)
    overlay = cache["overlay"]
    if overlay is None:
        if f.needs_overlay():
            raise RunError(f"{store.path}: no applicability overlay for the filters "
                           f"{f.to_dict()}")
        allowed = frozenset(docs) if hidden else None
    else:
        admitted, excluded = overlay.allowed_docs(docs, f)
        allowed = admitted if excluded or hidden else None
    view = graph_view.visible(graph, allowed, as_of=f.as_of,
                              include_superseded=f.include_superseded, known_at=None)
    cache[key] = view
    return view


@dataclass
class PprSystem:
    """`p5-ppr` (module docstring) over the p2 store of a corpus, seeded from `base`
    (`p2-default`)."""

    name: str
    base: ChunkSystem       # p2-default: the ranking the dense seeds come from
    graph: object           # adr_store.graph.overlay.Graph: graph/HEAD of the store
    params: dict            # DEFAULT_PARAMS' keys
    access: frozenset[str] | None   # the caller's documents (None: no ACL layer)
    caller: str | None
    budget: int = TOKEN_BUDGET
    depth: int = DEPTH
    as_of_applied: bool = True
    cache: dict = field(default_factory=dict)   # shared by `with_params` copies

    @property
    def store(self):
        return self.base.store

    @property
    def weights(self) -> dict[str, float]:
        """Every predicate's walk weight (`predicate_weights` of `structural`)."""
        return predicate_weights(self.params["structural"])

    def with_params(self, params: dict) -> PprSystem:
        """This system with other PPR parameters (the caches shared)."""
        return replace(self, params=check_params(params))

    def p2_hits(self, item) -> list[tuple[str, float]]:
        """`p2-default`'s ranking for `item` (chunk id, score), deduped, at depth `DEPTH`."""
        key = ("hits", item.question, item.as_of)
        if key not in self.cache:
            self.cache[key] = self.base.hits(item)
        return self.cache[key]

    def view(self, item):
        """The caller's visible subgraph under `p2-default`'s filters for `item` (as
        `Tools._graph_scope` makes it for a graph call; `caller_view`)."""
        return caller_view(self.store, self.graph, self.access,
                           self.base.base.filters_for(item.as_of), self.cache)

    def seeds(self, item) -> dict[str, float]:
        """The seed weights for `item` (`tools_graph.text_seeds`, as `related(text=)`)."""
        from adr_store import tools_graph as tg

        chunks = self.base.base.chunks
        hits = [(chunks[c].doc_id, chunks[c].char_start, chunks[c].char_end, float(s))
                for c, s in self.p2_hits(item)[:self.params["k_seed"]]]
        seeds, _ = tg.text_seeds(self.graph, self.view(item), item.question, hits,
                                 w_lex=self.params["w_lex"], w_dense=self.params["w_dense"])
        return seeds

    def nodes(self, item) -> list[tuple[str, float]]:
        """The visible section and unit nodes by PPR mass, then id."""
        from adr_store import tools_graph as tg
        from adr_store.graph.ppr import ppr

        view = self.view(item)
        return [(i, s) for i, s in ppr(view, self.seeds(item), damping=self.params["damping"],
                                       weights=self.weights, default_weight=_default_weight())
                if view.nodes[i].kind in tg.RELATED_KINDS]

    def _doc_chunks(self, doc_id: str) -> tuple[list[int], list[str]]:
        """(the starts, the ids) of the index's chunks of `doc_id`, by (start, id)."""
        if "by_doc" not in self.cache:
            by: dict[str, list[tuple[int, str]]] = {}
            for cid, c in self.base.base.chunks.items():
                by.setdefault(c.doc_id, []).append((c.char_start, cid))
            self.cache["by_doc"] = {d: ([s for s, _ in sorted(v)], [c for _, c in sorted(v)])
                                    for d, v in by.items()}
        return self.cache["by_doc"].get(doc_id, ([], []))

    def _pieces(self, node) -> list[Piece]:
        if node.kind == "section":
            a = node.attrs
            starts, ids = self._doc_chunks(a["doc_id"])
            chunks = self.base.base.chunks
            out = []
            for cid in ids[bisect_left(starts, a["start"]):bisect_left(starts, a["end"])]:
                c = chunks[cid]
                out.append(Piece(c.doc_id, c.char_start, c.char_end,
                                 self.base.text(c.doc_id, c.char_start, c.char_end), cid))
            return out
        return [Piece(r.doc_id, r.start, r.end, self.base.text(r.doc_id, r.start, r.end),
                      node.node_id) for r in node.evidence]

    def ranked_nodes(self, item) -> list[tuple[str, list[Piece]]]:
        """(node id, its pieces) in rank order, cut as the module docstring says: no character
        of a document is given twice (`uncovered`)."""
        view = self.view(item)
        given: dict[str, Covered] = {}
        out: list[tuple[str, list[Piece]]] = []
        tokens = 0
        for nid, _ in self.nodes(item):
            if len(out) >= self.depth and tokens >= self.budget:
                break
            pieces = []
            for p in self._pieces(view.nodes[nid]):
                spans = given.setdefault(p.doc_id, Covered())
                for a, b in spans.uncovered(p.char_start, p.char_end):
                    part = p if (a, b) == (p.char_start, p.char_end) else Piece(
                        p.doc_id, a, b, self.base.text(p.doc_id, a, b), p.source)
                    if n_tokens(part.text):
                        pieces.append(part)
                spans.add(p.char_start, p.char_end)
            if pieces:
                out.append((nid, pieces))
                tokens += sum(n_tokens(p.text) for p in pieces)
        return out

    def ranked(self, item) -> list[list[Piece]]:
        return [pieces for _, pieces in self.ranked_nodes(item)]

    def run_config(self) -> dict:
        from adr_store.graph.ppr import ITERATIONS

        return {"params": dict(self.params), "fixed": dict(FIXED),
                "predicate_weights": self.weights,
                "iterations": ITERATIONS, "graph": self.graph.graph_id,
                "graph_seq": self.graph.manifest.seq, "caller": self.caller,
                "budget": self.budget, "depth": self.depth, "as_of_applied": True,
                "seeded_by": "p2-default", "p2_default": self.base.config()}

    def config(self) -> dict:          # the run config, as the Phase 4 systems name it
        return self.run_config()


# -- the p5-pages system and L5's items ------------------------------------------------------------

def scaled(hits: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """A pool of hits scaled as the unit index scales its lexical pool (`units.index.fuse` at
    `w = 1`, no dense pool): each score over the pool's best, rounded to 6 decimals, by
    (-score, id)."""
    from adr_store.units.index import fuse

    return fuse(hits, [], 1.0)


@dataclass
class PagesSystem:
    """`p5-pages` (module docstring): `p4-unit-search` (`units`) with the caller's pages added
    to the candidates through a page index."""

    name: str
    units: phase4.UnitSystem        # p4-unit-search
    graph: object                   # adr_store.graph.overlay.Graph: graph/HEAD of the store
    access: frozenset[str] | None   # the caller's documents (None: no ACL layer)
    caller: str | None
    weights: dict                   # the page index's field weights (the corpus's concept ones)
    as_of_applied: bool = True
    cache: dict = field(default_factory=dict)

    @property
    def store(self):
        return self.units.store

    def view(self, item):
        """The caller's visible subgraph under `p2-default`'s filters for `item`
        (`caller_view`): its pages are the caller's pages."""
        from adr_store.applicability import Filters

        f = Filters(as_of=item.as_of) if item.as_of is not None else Filters()
        return caller_view(self.store, self.graph, self.access, f, self.cache)

    def page_index(self, view):
        """The lexical page index of the view's pages (`pages.page_docs`, a
        `units.index.UnitIndex` built in memory, nothing written), None without pages."""
        from adr_store.graph.pages import page_docs
        from adr_store.units.index import UnitIndex

        key = ("index", id(view))
        hit = self.cache.get(key)
        if hit is not None and hit[0] is view:
            return hit[1]
        index = None
        if view.pages:
            index = UnitIndex.build(self.store.path, f"pages-{self.graph.graph_id}",
                                    page_docs(view.pages), None,
                                    {"weights": {"concept": dict(self.weights)}, "w": 1.0},
                                    install=False)
        self.cache[key] = (view, index)
        return index

    def page_hits(self, item) -> list[tuple[str, float]]:
        """The page index's hits for the question (page id, BM25 score), at most
        `UNIT_DEPTH`."""
        index = self.page_index(self.view(item))
        if index is None:
            return []
        return index.search(item.question, types=None, view=None, k=UNIT_DEPTH)

    def ranked_items(self, item) -> list[tuple[str, float, list[Piece]]]:
        """(source, scaled score, pieces) in rank order (module docstring): a unit's pieces as
        `p4-unit-search` gives them; a page's its visible claims' spans, each trimmed to what no
        earlier piece gave (`uncovered`), possibly none."""
        view = self.view(item)
        hits = self.units.search_hits(item)
        units = {u: pieces for u, _, pieces in hits}
        pages = {p.page_id: p for p in view.pages}
        merged = sorted([*scaled([(u, s) for u, s, _ in hits]),
                         *scaled(self.page_hits(item))], key=lambda h: (-h[1], h[0]))
        given: dict[str, list[tuple[int, int]]] = {}     # doc id -> spans given so far
        out = []
        for src, score in merged:
            if src in units:                    # p4-unit-search's pieces, unchanged
                pieces = units[src]
                for p in pieces:
                    given.setdefault(p.doc_id, []).append((p.char_start, p.char_end))
            else:                               # a page: its claims' untaken parts
                pieces = []
                for c in pages[src].claims:
                    r = c.evidence
                    spans = given.setdefault(r.doc_id, [])
                    for a, b in uncovered(r.start, r.end, spans):
                        text = c.text[a - r.start:b - r.start]   # = the stored text at [a, b)
                        if n_tokens(text):
                            pieces.append(Piece(r.doc_id, a, b, text, src))
                    spans.append((r.start, r.end))
            out.append((src, score, pieces))
        return out

    def ranked(self, item) -> list[list[Piece]]:
        return [pieces for _, _, pieces in self.ranked_items(item) if pieces]

    def config(self) -> dict:
        return {"graph": self.graph.graph_id, "graph_seq": self.graph.manifest.seq,
                "caller": self.caller, "as_of_applied": True,
                "unit_search": self.units.config(),
                "page_index": {"lexical_only": True, "type": "concept",
                               "weights": dict(self.weights), "depth": UNIT_DEPTH},
                "fusion": "each pool over its best score, merged by score then id",
                "pieces": "a page's visible claims' spans, trimmed to the uncovered parts"}


# -- the p5-communities system ---------------------------------------------------------------------

@dataclass
class CommunitiesSystem:
    """`p5-communities` (module docstring): `p2-default` with the summaries of the two
    communities holding the most of `p5-ppr`'s seed mass prepended, on overview items."""

    name: str
    ppr: PprSystem                  # its view and seeds (§7 step 1) and its base, p2-default
    n: int = N_COMMUNITIES
    budget: int = TOKEN_BUDGET
    as_of_applied: bool = True

    @property
    def store(self):
        return self.ppr.store

    @property
    def base(self) -> ChunkSystem:
        return self.ppr.base

    def communities(self, item) -> list:
        """The communities of the item's view at corpus scope (`graph.communities`)."""
        from adr_store.graph import communities as cm

        view = self.ppr.view(item)
        return cm.communities(self.store.path, view, cm.view_key(view), "corpus")

    def summaries(self, item) -> list[SummaryPiece]:
        """The seeded communities' summaries, one piece each, while within the budget."""
        from adr_store.graph import communities as cm

        out, tokens = [], 0
        for c in cm.seeded(self.ppr.view(item), self.ppr.seeds(item), self.communities(item),
                           self.n):
            tokens += n_tokens(c.summary)
            if tokens > self.budget:
                break
            out.append(SummaryPiece("", 0, 0, c.summary, f"community:{c.cid}", c.quoted))
        return out

    def ranked(self, item) -> list[list[Piece]]:
        rest = self.base.ranked(item)
        if getattr(item, "qtype", None) not in OVERVIEW:
            return rest
        return [[p] for p in self.summaries(item)] + rest

    def config(self) -> dict:
        from adr_store.graph import communities as cm

        return {"graph": self.ppr.graph.graph_id, "graph_seq": self.ppr.graph.manifest.seq,
                "caller": self.ppr.caller, "as_of_applied": True, "applies_to": list(OVERVIEW),
                "n": self.n, "scope": "corpus", "seed": cm.SEED, "resolution": cm.RESOLUTION,
                "excluded": list(cm.EXCLUDED), "top_nodes": cm.TOP_NODES,
                "summary_tokens": cm.SUMMARY_TOKENS, "excerpt_tokens": cm.EXCERPT_TOKENS,
                "seeded_by": "p5-ppr seeds (seed mass per community)",
                "ppr_params": dict(self.ppr.params), "budget": self.budget,
                "pieces": "one per summary, touching only its quoted spans",
                "p2_default": self.base.config()}


def select_l5_items(items: list, lexicon: dict, page_worthy) -> list:
    """L5's items (P23): those whose question names a page-worthy concept, by the longest-match
    lexical scan (`tools_graph.lexicon_scan`) of the question against the graph's `lexicon`,
    an n-gram matching only through a page-worthy concept; in the order given. Code only,
    fixed before any result."""
    from adr_store.tools_graph import lexicon_scan

    worthy = frozenset(page_worthy)
    keys = {k: ids for k, ids in lexicon.items() if any(i in worthy for i in ids)}
    if not keys:
        return []
    most = max(len(k.split()) for k in keys)
    return [it for it in items if lexicon_scan(keys, it.question, max_words=most,
                                               accept=lambda i, _k: i in worthy)[0]]


def _head_graph(store):
    from adr_store import handles
    from adr_store.graph import view as graph_view
    from adr_store.graph.model import GraphError

    graph_id = handles.graph_head(store.path, store.snapshot_id)
    if graph_id is None:
        raise RunError(f"{store.path}: no promoted graph for content snapshot "
                       f"{store.snapshot_id[:12]}\nfix: `adr graph build` the store and "
                       f"promote it")
    try:
        return graph_view.load(store.path, graph_id)
    except GraphError as e:
        raise RunError(str(e)) from e


def auditor_page_worthy(store, g, corpus: str, acl: bool = True) -> list[str]:
    """The page-worthy concepts of `user:auditor`'s default view of `g` (`phase4.AUDITOR`, no
    `as_of`, superseded documents not admitted; `pages.view_page_worthy`): the selection L5
    uses. Without the ACL layer (`acl` False), every document's default view."""
    from adr_store.applicability import Filters
    from adr_store.graph.pages import view_page_worthy

    access = None
    if acl:
        t = phase4._unit_tools(store.path, phase4.AUDITOR)
        got = t._access()
        access = None if got is None else frozenset(got.docs)
    return view_page_worthy(caller_view(store, g, access, Filters(), {}), corpus)


def l5_items(items: list, corpus: str, config: dict) -> tuple[list, dict]:
    """`select_l5_items` of `items` against graph/HEAD of the corpus's p2 store: its lexicon and
    the page-worthy concepts of `user:auditor`'s view (`auditor_page_worthy`); (the items, a
    record of the selection for the run config)."""
    from adr_eval import systems
    from adr_store.store import Store

    store = Store.open(systems.p2_store_dir(config, corpus))
    g = _head_graph(store)
    acl = config.get("p2_caller") is not None
    worthy = auditor_page_worthy(store, g, corpus, acl)
    chosen = select_l5_items(items, g.lexicon, worthy)
    return chosen, {"graph": g.graph_id, "page_worthy": len(worthy), "of": len(items),
                    "selected": len(chosen),
                    "view": f"{phase4.AUDITOR if acl else 'no ACL'}, default filters",
                    "rule": "P23: the question names a page-worthy concept of the view "
                            "(lexicon match)"}


def build_system5(name: str, corpus: str, config: dict):
    """The system `name` of `SYSTEMS` for `corpus` (module docstring)."""
    if name not in SYSTEMS:
        raise RunError(f"unknown system {name!r}; one of {', '.join(SYSTEMS)}")
    if name == "p5-pages":
        from adr_store.units import index as units_index

        units = phase4.build_system("p4-unit-search", corpus, config, "rule")
        g = _head_graph(units.store)
        t = units.tools
        access = t._access() if getattr(t, "acl", False) else None
        weights = units_index.load_tuning(corpus)["weights"]["concept"]
        return PagesSystem(name, units, g, None if access is None else frozenset(access.docs),
                           t.caller if access is not None else None, weights)
    if name == "p5-communities":
        return CommunitiesSystem(name, build_system5("p5-ppr", corpus, config))
    if name != "p5-ppr":
        return phase4.build_system(name, corpus, config, "rule")   # kind: the scoped one only
    base = phase4.build_system("p2-default", corpus, config, "rule")
    g = _head_graph(base.store)
    params = check_params(config["ppr_params"]) if config.get("ppr_params") else \
        load_tuning(corpus)
    searcher = base.base.searcher
    access = searcher._access() if getattr(searcher, "acl", False) else None
    return PprSystem(name, base, g, params,
                     None if access is None else frozenset(access.docs),
                     getattr(searcher, "caller", None) if access is not None else None)


# -- runs --------------------------------------------------------------------------------------

def _items_for(golden: str, groups: str | None) -> list:
    items = load_items(golden)
    return v02_groups(items, groups) if golden == "gov-v0.2" else items


def _row(golden: str, item, ranked: list[list[Piece]], built, sections: dict) -> dict:
    metrics = score_item(golden, item, ranked, sections=sections)
    row = {"item_id": item.id, "kind": KIND[golden], "part": getattr(item, "part", None),
           "as_of": (item.as_of.isoformat() if item.as_of and built.as_of_applied else None),
           "ranked": [it[0].source for it in ranked if it][:RECALL_K * 2], "metrics": metrics}
    if getattr(item, "template", None):
        row["template"] = item.template
    if getattr(item, "qtype", None):
        row["qtype"] = item.qtype
    if KIND[golden] == "procedure":
        row["keys"] = phase4.item_keys(ranked, sections)[:RECALL_K * 2]
    return row


def run_p5(golden: str, system: str, split: Literal["dev", "test"], config: dict,
           out_root: Path | None = None) -> Path:
    """Run `system` over the `split` items of `golden` (module docstring); writes
    `<out_root>/<run id>/p5.json` (`out_root` default `OUT_ROOT`) and returns the run
    directory. `GoldenMissing` when the set is absent. No model is called."""
    from adr_eval import systems

    t0 = time.perf_counter()
    started = datetime.now(UTC)
    if golden not in GOLDENS:
        raise RunError(f"unknown golden set {golden!r}; one of {', '.join(GOLDENS)}")
    if system not in SYSTEMS:
        raise RunError(f"unknown system {system!r}; one of {', '.join(SYSTEMS)}")
    corpus, kind = CORPUS[golden], KIND[golden]
    if system == "p4-units" and kind == "evidence":
        raise RunError(f"p4-units routes rule and procedure sets only (P21); {golden} is "
                       f"neither: use p4-unit-search")
    groups = config.get("v02_groups", "copy-groups") if golden == "gov-v0.2" else None
    if groups is not None and groups not in GROUPS:
        raise RunError(f"v02_groups must be one of {', '.join(GROUPS)}, got {groups!r}")
    items = [i for i in _items_for(golden, groups) if i.split == split]
    l5 = None
    if config.get("l5_items"):
        items, l5 = l5_items(items, corpus, config)
    if not items:
        raise RunError(f"{golden}: no items in split {split!r}"
                       + (" naming a page-worthy concept (l5_items)" if l5 else ""))
    built = build_system5(system, corpus, config)
    sections = phase4.irm_section_map(built.store) if kind == "procedure" else {}
    rows = [_row(golden, item, built.ranked(item), built, sections) for item in items]
    out_root = OUT_ROOT if out_root is None else Path(out_root)
    run_dir = runner._new_run_dir(out_root, f"{golden}-{system}-{split}-p5-{started:%Y%m%dT%H%M%S}")
    gfile = golden_file(golden)
    store_path = systems.p2_store_dir(config, corpus)
    cfg = {"run_id": run_dir.name, "format": FORMAT, "golden": golden, "corpus": corpus,
           "kind": kind, "system": system, "split": split, "n_items": len(items),
           "budget": TOKEN_BUDGET, "depth": DEPTH, "unit_depth": UNIT_DEPTH, "hit_k": HIT_K,
           "store": runner._display_path(store_path), "store_snapshot": built.store.snapshot_id,
           "caller": config.get("p2_caller"), "system_config": built.config(),
           **({"groups": groups} if groups is not None else {}),
           **({"l5_items": l5} if l5 is not None else {}),
           "golden_file": runner._display_path(gfile),
           "golden_sha256": hashlib.sha256(gfile.read_bytes()).hexdigest(),
           "started": started.isoformat(), "finished": datetime.now(UTC).isoformat(),
           "wall_clock_s": round(time.perf_counter() - t0, 1)}
    data = {"config": cfg, "summary": summarize5(rows, golden), "rows": rows}
    (run_dir / "p5.json").write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                                     encoding="utf-8")
    return run_dir


def load_run(run: Path) -> dict:
    run = Path(run)
    path = run / "p5.json" if run.is_dir() else run
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RunError(f"{run}: not a p5-retrieval run (p5.json)") from e
    if data.get("config", {}).get("format") != FORMAT:
        raise RunError(f"{run}: not a p5-retrieval run of format {FORMAT}")
    return data


# -- tuning (dev only) -------------------------------------------------------------------------

def grid_points() -> list[dict]:
    """Every point of `PPR_GRID`, in `PARAMS` order with each parameter's values as listed
    (the last parameter varies fastest), with `FIXED` added."""
    return [{**dict(zip(PARAMS, combo, strict=True)), **FIXED}
            for combo in itertools.product(*(PPR_GRID[k] for k in PARAMS))]


def tune_ppr(corpus: str, goldens: tuple[str, ...], *, config: dict | None = None,
             path: Path | None = None, report: dict | None = None) -> dict:
    """Tune `p5-ppr` for `corpus` on the dev items of `goldens` (module docstring) and write
    the corpus's entry of the tuning file (`path`, default `TUNING_PATH`); the entry. A set
    whose items are absent is left out (`report["skipped"]`); RunError when no dev item is
    left. Test items are never read for a score."""
    goldens = list(dict.fromkeys(goldens))
    bad = [g for g in goldens if g not in GOLDENS]
    if not goldens or bad:
        raise RunError(f"tune_ppr takes golden sets of {', '.join(GOLDENS)}, got "
                       f"{', '.join(goldens) or 'none'}")
    other = [g for g in goldens if CORPUS[g] != corpus]
    if other:
        raise RunError(f"{', '.join(other)} are not of {corpus} (of "
                       f"{', '.join(sorted({CORPUS[g] for g in other}))})")
    config = runner.load_config() if config is None else config
    dev: dict[str, list] = {}
    skipped: dict[str, str] = {}
    for g in goldens:
        try:
            every = _items_for(g, "per-span")     # recall reads spans only
        except GoldenMissing as e:
            skipped[g] = str(e)
            continue
        dev[g] = [i for i in every if i.split == "dev"]
    if not any(dev.values()):
        raise RunError(f"no dev items in {', '.join(goldens)}"
                       + "".join(f"\n  {g}: {why}" for g, why in skipped.items()))
    system = build_system5("p5-ppr", corpus, config)
    sections = (phase4.irm_section_map(system.store)
                if any(KIND[g] == "procedure" for g in dev) else {})
    best, best_score, best_sets = None, None, None
    for params in grid_points():
        s = system.with_params(params)
        means = {}
        for g, items in dev.items():
            vals = [v for item in items if (v := score_item(
                g, item, s.ranked(item), sections=sections)[HEADLINE[KIND[g]]]) is not None]
            if vals:
                means[g] = sum(float(v) for v in vals) / len(vals)
        if not means:
            raise RunError(f"no dev item of {', '.join(dev)} has a gold to score")
        score = sum(means.values()) / len(means)
        if best_score is None or score > best_score:         # ties keep the earlier point
            best, best_score, best_sets = params, score, means
    edge = [k for k in PARAMS if best[k] in (min(PPR_GRID[k]), max(PPR_GRID[k]))]
    entry = {**check_params(best), "fixed": dict(FIXED), "edge": edge, "score": best_score,
             "by_golden": best_sets, "objective": OBJECTIVE, "source": "tuned",
             "dev": {g: len(items) for g, items in dev.items()},
             "metric": {g: HEADLINE[KIND[g]] for g in dev},
             "grid": {k: list(PPR_GRID[k]) for k in PARAMS}}
    written = write_tuning(corpus, entry, path)
    if report is not None:
        report.update(corpus=corpus, skipped=skipped, path=str(written),
                      points=len(grid_points()), graph=system.graph.graph_id)
    return entry


# -- comparisons, latency and layer verdicts (§16.2, P25; Task 13) -------------------------------

def _p5_side(run: Path) -> dict:
    data = load_run(run)
    cfg = data["config"]
    golden = cfg["golden"]
    keys = metrics_of(golden)
    rows, qtypes = {}, {}
    for r in data["rows"]:
        m = r["metrics"]
        missing = [k for k in keys if k not in m]
        if missing:
            raise RunError(f"{run}: a row lacks {', '.join(missing)} of {golden}")
        rows[r["item_id"]] = {k: None if m[k] is None else float(m[k]) for k in keys}
        if r.get("qtype"):
            qtypes[r["item_id"]] = r["qtype"]
    sc = cfg.get("system_config")
    return {"source": FORMAT, "set": golden, "split": cfg["split"], "system": cfg["system"],
            "run": Path(run).name if Path(run).is_dir() else Path(run).parent.name,
            "graph": sc.get("graph") if isinstance(sc, dict) else None,
            "system_config_sha256": hashlib.sha256(json.dumps(
                sc, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "headline": HEADLINE[KIND[golden]], "metrics": keys, "rows": rows,
            "qtypes": qtypes, "l5_items": bool(cfg.get("l5_items")),
            "match": {"golden": golden, "split": cfg["split"], "budget": cfg.get("budget"),
                      "groups": cfg.get("groups"), "l5_items": bool(cfg.get("l5_items"))}}


def _agent_summary_ok(run: Path, cfg: dict) -> None:
    """FR4: an agent run is evidence only when its `summary.json` says it is complete, every
    planned item was done, and every call was served by the run's (the profile's) model."""
    try:
        sm = json.loads((run / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RunError(f"{run}: no readable summary.json; an unfinished run is no evidence") from e
    if sm.get("status") != "complete":
        raise RunError(f"{run}: status {sm.get('status')!r}, not complete; an unfinished run "
                       f"is no evidence")
    items = sm.get("items") or {}
    if items.get("done") != items.get("planned"):
        raise RunError(f"{run}: {items.get('done')} of {items.get('planned')} planned items "
                       f"done")
    model, served = cfg.get("model"), sm.get("served_models")
    if not served or any(m != model for m in served):
        raise RunError(f"{run}: served by {served or 'no recorded model'}, not only the "
                       f"profile's model {model!r}")


def _agent_side(run: Path) -> dict:
    from adr_eval import agent5

    cfg = json.loads((run / "config.json").read_text(encoding="utf-8"))
    if cfg.get("format") != agent5.CONFIG_FORMAT:
        raise RunError(f"{run}: not an agent comparison run of format {agent5.CONFIG_FORMAT}")
    if cfg.get("canary"):
        raise RunError(f"{run}: a canary run is for inspection, not for a comparison")
    _agent_summary_ok(run, cfg)
    kind = cfg["kind"]
    keys = AGENT_METRICS[kind]
    rows, strata = {}, {}
    for line in (run / "rows.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            rows[r["item_id"]] = {
                **{k: float(r[k]) for k in keys if k != "tokens"},
                "tokens": float(r["prompt_tokens"] + r["completion_tokens"])}
            if r.get("stratum") is not None:
                strata[r["item_id"]] = r["stratum"]
    split = (cfg.get("meta") or {}).get("split")
    return {"source": "agent", "set": kind, "split": split, "system": cfg["arm"],
            "run": run.name, "graph": None, "system_config_sha256": None,
            "headline": AGENT_HEADLINE[kind], "metrics": keys, "rows": rows,
            "qtypes": {}, "strata": strata, "l5_items": False,
            "match": {"kind": kind, "split": split, "model": cfg.get("model"),
                      "prompt_version": cfg.get("prompt_version"),
                      "max_calls_per_item": cfg.get("max_calls_per_item"),
                      "result_chars": cfg.get("result_chars")}}


def _side(run: Path) -> dict:
    run = Path(run)
    if (run / "config.json").is_file() and (run / "rows.jsonl").is_file():
        return _agent_side(run)
    return _p5_side(run)


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _paired(a: dict, b: dict, ids: list[str]) -> dict:
    """Per metric the paired difference b − a over the items of `ids` scoring it in both
    (`phase4._ci`), and the median per-item tokens of each."""
    metrics = {}
    for k in a["metrics"]:
        both = [i for i in ids if a["rows"][i][k] is not None and b["rows"][i][k] is not None]
        metrics[k] = (phase4._ci([a["rows"][i][k] for i in both], [b["rows"][i][k] for i in both])
                      if both else {"n": 0, "mean_a": None, "mean_b": None, "diff": None,
                                    "ci": None})
    ma = _median([a["rows"][i]["tokens"] for i in ids])
    mb = _median([b["rows"][i]["tokens"] for i in ids])
    return {"n_items": len(ids), "metrics": metrics,
            "tokens": {"median_a": ma, "median_b": mb,
                       "ratio": mb / ma if ma and mb is not None else None}}


def compare(run_a: Path, run_b: Path) -> dict:
    """`run_b − run_a`, paired by item id (module docstring): two p5-retrieval runs of one
    golden set, split, budget and groups, or two arms of one agent comparison (same kind,
    split, model, prompt version and caps). RunError when the two runs score other items
    (their counts named; never intersected). Totals only: no item id."""
    a, b = _side(run_a), _side(run_b)
    if a["source"] != b["source"]:
        raise RunError(f"cannot compare a {a['source']} run ({a['run']}) with a "
                       f"{b['source']} run ({b['run']})")
    for k in a["match"]:
        if a["match"][k] != b["match"][k]:
            raise RunError(f"cannot compare runs of different {k}: {a['match'][k]} "
                           f"({a['run']}) and {b['match'][k]} ({b['run']})")
    if a["graph"] is not None and b["graph"] is not None and a["graph"] != b["graph"]:
        raise RunError(f"cannot compare runs on different graphs: {a['graph'][:12]} "
                       f"({a['run']}) and {b['graph'][:12]} ({b['run']})")
    ia, ib = set(a["rows"]), set(b["rows"])
    if ia != ib:
        raise RunError(f"{a['run']} and {b['run']} score different items: {len(ia)} and "
                       f"{len(ib)} items, {len(ia & ib)} in common; a comparison pairs rows by "
                       f"item id and needs the same items in both")
    ids = sorted(ia)
    if not ids:
        raise RunError(f"{a['run']} and {b['run']} score no item")
    if any(a["qtypes"].get(i) != b["qtypes"].get(i) for i in ids):
        raise RunError(f"{a['run']} and {b['run']} give items other question types")
    sa, sb = a.get("strata") or {}, b.get("strata") or {}
    if any(sa.get(i) != sb.get(i) for i in ids):
        raise RunError(f"{a['run']} and {b['run']} give items other pre-registered strata")
    head = a["headline"]
    out = {"format": COMPARE_FORMAT, "source": a["source"], "set": a["set"], "split": a["split"],
           "difference": "b - a",
           **{k: {"run": x["run"], "system": x["system"], "graph": x["graph"],
                  "system_config_sha256": x["system_config_sha256"]}
              for k, x in (("a", a), ("b", b))},
           "l5_items": a["l5_items"],
           "headline": head, "margin": MARGIN, "seed": phase4.SEED,
           "resamples": phase4.N_RESAMPLES, **_paired(a, b, ids)}
    if out["metrics"][head]["n"] == 0:
        raise RunError(f"{a['run']} and {b['run']}: no item scores {head!r} in both")
    if sa:
        from adr_eval.golden.graph_plans import STRATA
        if any(i not in sa for i in ids):
            raise RunError(f"{a['run']}: some items carry no pre-registered stratum")
        out["stratification"] = STRATIFICATION
        out["by_stratum"] = {s_: {"set": f"{a['set']} {s_}", "headline": head,
                                  **_paired(a, b, [i for i in ids if sa[i] == s_])}
                             for s_ in STRATA}
    qtypes = sorted({a["qtypes"][i] for i in ids if i in a["qtypes"]})
    if qtypes:
        out["by_qtype"] = {q: {"set": f"{a['set']} {q}", "headline": head,
                               **_paired(a, b, [i for i in ids if a["qtypes"].get(i) == q])}
                           for q in qtypes}
    return out


def _head(c: dict) -> tuple[str, dict]:
    """(name, headline metric block) of a comparison (or of a bare metric block)."""
    if "metrics" in c:
        return c.get("set", "target"), c["metrics"][c["headline"]]
    return c.get("set", "target"), c


def _at(x: float) -> float:
    """A bound, difference or token count as the gates read it: at `ROUND` decimals, so a
    value on ±`MARGIN` (or on `TOKEN_RATIO` ×) up to float error is on the boundary."""
    return round(x, ROUND)


def _beats(target: dict, others: list[dict], tokens: dict | None) -> tuple[bool, str, str]:
    name, t = _head(target)
    if t.get("ci") is None:
        return False, "none", f"not measured: no item of {name} scores its metric in both"
    lo = _at(t["ci"][0])
    seen = [_head(o) for o in others]
    loss = [(n, b["diff"]) for n, b in seen
            if b.get("diff") is not None and _at(b["diff"]) < -MARGIN]
    if lo > MARGIN and not loss:
        tail = (f", no point loss below -{MARGIN} on {', '.join(n for n, _ in seen)}"
                if seen else "")
        return True, "accuracy", (f"accuracy route: lower bound {lo:+.4f} above +{MARGIN} "
                                  f"on {name}{tail}")
    acc = (f"lower bound {lo:+.4f} not above +{MARGIN} on {name}" if lo <= MARGIN else
           "point loss " + ", ".join(f"{d:+.4f} on {n}" for n, d in loss))
    if not tokens or tokens.get("median_a") is None or tokens.get("median_b") is None:
        tok = "no token medians"
    else:
        ma, mb = tokens["median_a"], tokens["median_b"]
        if lo <= -MARGIN:
            tok = f"lower bound {lo:+.4f} not above -{MARGIN}"
        elif _at(mb) > _at(TOKEN_RATIO * ma):
            tok = f"median tokens {mb:g} above {TOKEN_RATIO} x {ma:g}"
        else:
            return True, "tokens", (f"token route: lower bound {lo:+.4f} above -{MARGIN} at "
                                    f"median tokens {mb:g} <= {TOKEN_RATIO} x {ma:g} on {name}")
    return False, "none", f"neither route: accuracy ({acc}); tokens ({tok})"


def beats(target: dict, others: list[dict], tokens: dict | None) -> tuple[bool, str]:
    """§16.2 "beats" of `target` (a `compare` result, b the layer's system, a its reference;
    or its headline metric block) with `others` (the comparisons of the other sets the layer
    is run on) and `tokens` ({"median_a", "median_b"}: the reference's and the system's median
    per-item tokens; None: no token route). Accuracy route: the interval's lower bound above
    +`MARGIN` and no point loss (a difference below −`MARGIN`) on any of `others`; token
    route: the lower bound above −`MARGIN` at median tokens at most `TOKEN_RATIO` × the
    reference's. (passed, why): why names the route that passed, or why both failed."""
    ok, _, why = _beats(target, others, tokens)
    return ok, why


# latency

def _p95(values: list[float]) -> float:
    s = sorted(values)
    return s[max(0, math.ceil(0.95 * len(s)) - 1)]


def latency_acceptable(system: dict, reference: dict) -> bool:
    """§16.2 "acceptable latency": median ≤ `LAT_MEDIAN` × and p95 ≤ `LAT_P95` × the
    reference's ({"median", "p95"} seconds each)."""
    return (system["median"] <= LAT_MEDIAN * reference["median"]
            and system["p95"] <= LAT_P95 * reference["p95"])


def latency_summary(system: str, golden: str, split: str, runs: int, n_items: int,
                    samples: dict[str, list[float]]) -> dict:
    """The latency record of `system` and its references from the pooled per-item seconds
    of each (`samples`, keyed by system)."""
    def sec(v: list[float]) -> dict:
        return {"median": statistics.median(v), "p95": _p95(v)}

    own = sec(samples[system])
    refs = {}
    for r in sorted(k for k in samples if k != system):
        s = sec(samples[r])
        refs[r] = {"seconds": s,
                   "median_ratio": own["median"] / s["median"] if s["median"] else None,
                   "p95_ratio": own["p95"] / s["p95"] if s["p95"] else None,
                   "acceptable": latency_acceptable(own, s)}
    return {"format": LATENCY_FORMAT, "system": system, "golden": golden, "split": split,
            "runs": runs, "n_items": n_items, "samples": len(samples[system]),
            "clock": "wall clock of each item's ranking (time.perf_counter), the system and its "
                     "references in one process; latency only, never in T2",
            "seconds": own, "references": refs,
            "bounds": {"median": LAT_MEDIAN, "p95": LAT_P95}}


def _forget_items(built) -> None:
    """Drop a system's per-item cached hits, so every repeat ranks each item afresh."""
    for s in (built, getattr(built, "ppr", None)):
        cache = getattr(s, "cache", None)
        if isinstance(cache, dict):
            for k in [k for k in cache if isinstance(k, tuple) and k[:1] == ("hits",)]:
                del cache[k]


def latency(system: str, golden: str, split: str, runs: int = 3, *,
            config: dict | None = None, references: tuple[str, ...] | None = None,
            clock=None) -> dict:
    """Per-item retrieval wall clock of `system` and its references (`references`, default
    `REFERENCES[system]`) on the `split` items of `golden`: each built once, then `runs`
    repeats, each repeat ranking every item with each system in turn (per-item caches
    dropped), in this process; the per-item seconds pooled over the repeats; median and p95
    (nearest rank) of each, and whether `system`'s are acceptable against each reference
    (`latency_acceptable`). `clock` (default `LATENCY_CLOCK`) is read around each ranking.
    No model is called; the record holds totals only."""
    if system not in SYSTEMS:
        raise RunError(f"unknown system {system!r}; one of {', '.join(SYSTEMS)}")
    if golden not in GOLDENS:
        raise RunError(f"unknown golden set {golden!r}; one of {', '.join(GOLDENS)}")
    if runs < 1:
        raise RunError("runs must be at least 1")
    refs = REFERENCES.get(system, ()) if references is None else tuple(references)
    if system in refs or any(r not in SYSTEMS for r in refs):
        raise RunError(f"references must be other systems of {', '.join(SYSTEMS)}")
    clock = LATENCY_CLOCK if clock is None else clock
    config = runner.load_config() if config is None else config
    items = [i for i in _items_for(golden, "per-span") if i.split == split]
    if not items:
        raise RunError(f"{golden}: no items in split {split!r}")
    names = (system, *refs)
    built = {n: build_system5(n, CORPUS[golden], config) for n in names}
    samples: dict[str, list[float]] = {n: [] for n in names}
    for _ in range(runs):
        for n in names:
            _forget_items(built[n])
            for item in items:
                t0 = clock()
                built[n].ranked(item)
                samples[n].append(clock() - t0)
    return latency_summary(system, golden, split, runs, len(items), samples)


# verdicts

def _expect(c: dict, what: str, *, set_: str, a: str, b: str, l5: bool | None = None) -> None:
    if not isinstance(c, dict) or c.get("format") != COMPARE_FORMAT:
        raise RunError(f"{what}: not a p5-compare result (`adr-eval p5-compare`)")
    if (c["set"], c["a"]["system"], c["b"]["system"]) != (set_, a, b):
        raise RunError(f"{what} must compare {b} with {a} on {set_}, not "
                       f"{c['b']['system']} with {c['a']['system']} on {c['set']}")
    if c.get("split") != "test":
        raise RunError(f"{what}: measured on {c.get('split') or 'no named split of'} items; "
                       f"the gates read test items")
    if l5 is not None and bool(c.get("l5_items")) != l5:
        raise RunError(f"{what}: {'not ' if l5 else ''}restricted to L5's items (P23)")


def _measured(c: dict | None) -> bool:
    """Present, its headline scored on at least one item (a malformed one counts as present,
    so that `_expect` refuses it rather than calling it unmeasured)."""
    if c is None:
        return False
    try:
        return _head(c)[1].get("n", 0) > 0
    except (KeyError, TypeError, AttributeError):
        return True


def _verdict(layer: str, ok: bool, why: str, **extra) -> dict:
    return {"criterion": CRITERIA[layer], "verdict": "kept" if ok else "dropped", "why": why,
            **extra}


def _not_measured(layer: str, missing: list[str], **extra) -> dict:
    return {"criterion": CRITERIA[layer], "verdict": "not_measured",
            "why": "not measured: missing " + "; ".join(missing), **extra}


def _passed(report, what: str) -> bool:
    """N1 (`adr graph lint --json`: "ok") or F1 (`adr graph facets --json`, or a list of
    them: every facet's failures listed, `ok` exactly when none) as pass or fail; a bool or
    {"ok": bool} is taken as it is."""
    if isinstance(report, bool):
        return report
    if isinstance(report, list):
        return bool(report) and all(_passed(r, what) for r in report)
    if isinstance(report, dict):
        if isinstance(report.get("ok"), bool):
            return report["ok"]
        if isinstance(report.get("facets"), list):
            fs = report["facets"]
            return bool(fs) and all(isinstance(f.get("ok"), bool) and isinstance(
                f.get("failed"), list) and f["ok"] == (not f["failed"]) for f in fs)
    raise RunError(f"{what}: not a report this reads (a bool, {{'ok': bool}} or the "
                   f"`--json` report)")


def stratified(g: dict) -> dict | None:
    """The user's stratification of comparison G (Task 15), reported beside K2 and L1 and never
    a gate: per stratum and overall, each arm's exact-set accuracy (flat `a`, graph `b`), the
    paired difference graph − flat with its interval (§14.2; none when the stratum has no item),
    mean F1 and median tokens. None when the comparison carries no strata."""
    if not isinstance(g, dict) or not g.get("by_stratum"):
        return None

    def one(c: dict) -> dict:
        m, f = c["metrics"]["exact"], c["metrics"]["f1"]
        return {"n": c["n_items"], "exact_flat": m["mean_a"], "exact_graph": m["mean_b"],
                "diff": m["diff"], "ci": m["ci"], "f1_flat": f["mean_a"],
                "f1_graph": f["mean_b"], "tokens_median_flat": c["tokens"]["median_a"],
                "tokens_median_graph": c["tokens"]["median_b"],
                "tokens_ratio": c["tokens"]["ratio"]}

    return {"label": g.get("stratification", STRATIFICATION), "overall": one(g),
            **{s_: one(c) for s_, c in g["by_stratum"].items()}}


def _l1(ev: dict) -> dict:
    g = ev.get("G")
    if not _measured(g):
        return _not_measured("graph_tools", ["comparison G (flat arm vs graph arm, test)"])
    _expect(g, "comparison G", set_="G", a="flat", b="graph")
    k2 = g["metrics"]["exact"]["mean_b"]       # the graph arm's exact-set accuracy
    if ev.get("K2") is not None and abs(float(ev["K2"]) - k2) > 1e-9:
        raise RunError(f"K2 {ev['K2']} is not comparison G's graph-arm accuracy {k2}")
    ok, route, why = _beats(g, [], g["tokens"])
    k2_ok = k2 >= K2_MIN
    extra = {}
    if (st := stratified(g)) is not None:       # beside the verdict, never part of it
        extra["stratified"] = st
    return _verdict("graph_tools", ok and k2_ok,
                    f"{why}; K2 {k2:.4f} {'>=' if k2_ok else 'below'} {K2_MIN}",
                    route=route, k2=k2, k2_passed=k2_ok, **extra)


def _ratio(x: float | None) -> str:
    return "-" if x is None else f"{x:.2f}x"


def _l2(ev: dict) -> dict:
    pairs, lat = ev.get("L2") or {}, ev.get("latency") or {}
    missing, chosen, refs = [], {}, {}
    for s in (*L2_TARGETS, *L2_OTHERS):
        got = pairs.get(s) or {}
        absent = [r for r in L2_REFERENCES if not _measured(got.get(r))]
        if absent:
            missing += [f"p5-ppr vs {r} on {s}" for r in absent]
            continue
        for r in L2_REFERENCES:
            _expect(got[r], f"L2 on {s}", set_=s, a=r, b="p5-ppr", l5=False)
        if len({json.dumps(got[r]["b"], sort_keys=True) for r in L2_REFERENCES}) > 1:
            raise RunError(f"L2 on {s}: both references must be compared with one p5-ppr run "
                           f"(one graph, one set of params), not "
                           f"{', '.join(got[r]['b']['run'] for r in L2_REFERENCES)}")
        # the stronger reference on the set (higher mean of its headline; ties: the first)
        best = max(L2_REFERENCES, key=lambda r: (_head(got[r])[1]["mean_a"],
                                                 -L2_REFERENCES.index(r)))
        chosen[s], refs[s] = got[best], best
    for s in L2_TARGETS:
        rec = lat.get(s)
        if rec is None:
            missing.append(f"latency of p5-ppr on {s}")
            continue
        if (rec.get("format"), rec.get("system"), rec.get("golden"), rec.get("split")) != (
                LATENCY_FORMAT, "p5-ppr", s, "test"):
            raise RunError(f"latency on {s}: not a p5-latency record of p5-ppr on {s} test")
        if s in refs and refs[s] not in rec["references"]:
            missing.append(f"latency of {refs[s]} on {s}")
    if missing:
        return _not_measured("ppr", missing, references=refs)
    whys, ok_all, latency_ok = [], True, {}
    for s in L2_TARGETS:
        ok, _, why = _beats(chosen[s], [chosen[o] for o in L2_OTHERS], chosen[s]["tokens"])
        r = lat[s]["references"][refs[s]]
        latency_ok[s] = r["acceptable"]
        whys.append(f"{s} vs {refs[s]}: {why}; latency median {_ratio(r['median_ratio'])}, "
                    f"p95 {_ratio(r['p95_ratio'])} "
                    f"({'acceptable' if r['acceptable'] else 'not acceptable'})")
        ok_all = ok_all and ok and r["acceptable"]
    return _verdict("ppr", ok_all, " | ".join(whys), references=refs, latency=latency_ok)


def _l3(ev: dict) -> dict:
    c = ev.get("L3")
    if c is None:
        return _not_measured("communities", ["comparison p5-communities vs p2-default on "
                                             "gov-v0.2 test"])
    _expect(c, "L3", set_="gov-v0.2", a="p2-default", b="p5-communities", l5=False)
    o = (c.get("by_qtype") or {}).get("overview")
    if not _measured(o):
        return _not_measured("communities", ["overview items in the L3 comparison"])
    ok, route, why = _beats(o, [], o["tokens"])
    return _verdict("communities", ok, why, route=route, n_items=o["n_items"])


def _l4(ev: dict) -> dict:
    n = ev.get("N")
    missing = ([] if _measured(n) else ["comparison N (flat arm vs tree arm, test)"]) + \
        [f"{k} report" for k in ("N1", "F1") if ev.get(k) is None]
    if missing:
        return _not_measured("tree", missing)
    _expect(n, "comparison N", set_="N", a="flat", b="tree")
    n1, f1 = _passed(ev["N1"], "N1"), _passed(ev["F1"], "F1")
    ok, route, why = _beats(n, [], n["tokens"])
    return _verdict("tree", ok and n1 and f1,
                    f"{why}; N1 {'passes' if n1 else 'fails'}; F1 {'passes' if f1 else 'fails'}",
                    route=route, n1=n1, f1=f1)


def _l5(ev: dict) -> dict:
    got = ev.get("L5") or {}
    missing = [f"p5-pages vs p4-unit-search on {s}" for s in L5_SETS if not _measured(got.get(s))]
    if missing:
        return _not_measured("pages", missing)
    for s in L5_SETS:
        _expect(got[s], f"L5 on {s}", set_=s, a="p4-unit-search", b="p5-pages",
                l5=s == "gov-v0.2")
    whys, ok_all = [], True
    for s in L5_SETS:
        ok, _, why = _beats(got[s], [got[o] for o in L5_SETS if o != s], got[s]["tokens"])
        whys.append(f"{s}: {why}")
        ok_all = ok_all and ok
    return _verdict("pages", ok_all, " | ".join(whys))


def _comparisons(evidence: dict) -> list[dict]:
    """The p5-retrieval comparisons of `evidence` (L2, L3, L5), as given."""
    out = [evidence.get("L3")]
    out += [c for refs in (evidence.get("L2") or {}).values() if isinstance(refs, dict)
            for c in refs.values()]
    out += list((evidence.get("L5") or {}).values())
    return [c for c in out if isinstance(c, dict) and c.get("format") == COMPARE_FORMAT
            and c.get("source") == FORMAT]


def _one_graph(evidence: dict) -> None:
    """FR6: the p5 runs of the evidence read one graph per corpus, and each p5 system one
    `system_config` per corpus (the same tuned parameters on every set); RunError naming the
    difference otherwise."""
    graphs: dict[str, set] = {}
    configs: dict[tuple[str, str], set] = {}
    for c in _comparisons(evidence):
        corpus = CORPUS.get(c.get("set"), c.get("set"))
        for side in ("a", "b"):
            x = c.get(side) or {}
            if not str(x.get("system", "")).startswith("p5-"):
                continue
            graphs.setdefault(corpus, set()).add(x.get("graph"))
            configs.setdefault((x["system"], corpus), set()).add(x.get("system_config_sha256"))
    for corpus, gs in sorted(graphs.items()):
        if len(gs) > 1:
            raise RunError(f"the p5 evidence on {corpus} must read one graph, not "
                           f"{', '.join(sorted(str(g)[:12] for g in gs))}")
    for (system, corpus), cs in sorted(configs.items()):
        if len(cs) > 1:
            raise RunError(f"the {system} runs on {corpus} must share one system_config (one "
                           f"set of params), not {len(cs)}")


def verdicts(evidence: dict) -> dict[str, dict]:
    """Each layer's §16.2 verdict (module docstring) from `evidence` (`EVIDENCE_KEYS`; see
    `resolve_evidence`): layer → {"criterion", "verdict": "kept" | "dropped" | "not_measured",
    "why", ...}. A layer any of whose inputs is absent is "not_measured", never "kept"."""
    unknown = sorted(set(evidence) - set(EVIDENCE_KEYS))
    if unknown:
        raise RunError(f"unknown evidence {', '.join(unknown)}; one of "
                       f"{', '.join(EVIDENCE_KEYS)}")
    _one_graph(evidence)
    return {"graph_tools": _l1(evidence), "ppr": _l2(evidence), "communities": _l3(evidence),
            "tree": _l4(evidence), "pages": _l5(evidence)}


def write_layers(verdicts: dict, path: Path = LAYERS_PATH) -> None:
    """The layer switches of `verdicts` written to `path` (`tools_graph.check_layers`): kept
    `on`, dropped `off`, not measured (or absent) `not_measured`, which `adr mcp` and the tree
    serve no more than `off` (only `on` is served)."""
    from adr_store.tools_graph import check_layers

    unknown = sorted(set(verdicts) - set(LAYERS))
    if unknown:
        raise RunError(f"unknown layers {', '.join(unknown)}; one of {', '.join(LAYERS)}")
    layers = {}
    for name in LAYERS:
        v = (verdicts.get(name) or {}).get("verdict", "not_measured")
        if v not in SWITCH:
            raise RunError(f"{name}: verdict must be one of {', '.join(SWITCH)}, got {v!r}")
        layers[name] = SWITCH[v]
    path = Path(path)
    path.write_text(json.dumps(check_layers(layers), indent=2) + "\n", encoding="utf-8")


def resolve_evidence(manifest: dict) -> dict:
    """The evidence `verdicts` reads from an evidence file: a comparison given as two run
    paths [run_a, run_b] is `compare`d (G, N, L3; L2 per set and reference; L5 per set); a
    report or latency record given as a path is read as JSON; anything else is taken as it
    is."""
    def cmp(v):
        return compare(Path(v[0]), Path(v[1])) if isinstance(v, list) else v

    def read(v):
        if isinstance(v, str):
            try:
                return json.loads(Path(v).read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise RunError(f"{v}: not readable JSON") from e
        return v

    out = {}
    for k, v in manifest.items():
        if k in ("G", "N", "L3"):
            out[k] = cmp(v)
        elif k == "L2":
            out[k] = {s: {r: cmp(x) for r, x in refs.items()} for s, refs in v.items()}
        elif k == "L5":
            out[k] = {s: cmp(x) for s, x in v.items()}
        elif k == "latency":
            out[k] = {s: read(x) for s, x in v.items()}
        elif k in ("N1", "F1"):
            out[k] = read(v)
        else:
            out[k] = v
    return out
