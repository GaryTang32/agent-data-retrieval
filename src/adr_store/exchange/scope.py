"""Which rows of a store an export holds: one user's view of it, or everything (Phase 6B spec §7).

**A view** holds what the user may see now. Access is resolved once, by the code that answers a
tool call (`acl.resolve`), and its documents decide every rule of `model.Table.rule`; the nodes and
edges are those of `graph.view.visible`. Records of a hidden document are not made into rows at all
(`rows.Cut`), so nothing about them can stop a view, or be counted, numbered or hashed in it. A view
has no table that only the owner reads. Of `identity` it has the `exchange_id`, made of its own
rows: every other id there names a state of the whole store, which hidden documents change.

**What a view cannot say it refuses to be.** `validity` names the other versions of a document, and
the dates and status of a unit come from them. This is safe only while all versions of a source
have the same readers. `layout.parts` refuses a store where they have not, and `_View` refuses a
version link that leaves the view; it is never cut out.

**A refusal does not say what is hidden.** Damage is found in files that also hold hidden
documents, and its message can name one. For a view it is always `REFUSED`, whatever and wherever
the fault; `__cause__` has the reason. The refusals of the access check itself keep the words of
the tools, but for a damaged list, whose words can hold a document or a principal.

**A full export** needs an access list too, since it says who may read what. A stale one will do
where nothing goes on enforcing it."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path

from adr_store import acl
from adr_store.acl import AclDenied, utc_now
from adr_store.exchange.layout import parts
from adr_store.exchange.model import ExchangeError, Row, Table
from adr_store.exchange.rows import AccessFiles, Rows, check_access, rows_of, search_settings
from adr_store.graph.overlay import Graph
from adr_store.graph.view import visible
from adr_store.store import Store

REFUSED = ("the store cannot be exported for one user now: a part of it is damaged, or cannot be "
           "exported yet; a full export tells the owner why")
DAMAGED_LIST = "the access list is missing or damaged; run `adr acl sync`"
_VERSIONS = ("supersedes", "superseded_by")


@dataclass(frozen=True)
class Scope:
    """For whom an export is: a user of the store, or with None the owner, who gets everything."""

    user: str | None


@dataclass(frozen=True)
class Scoped:
    """`rows` as `rows.full_rows` gives them; a view has no key for a table that only the owner
    reads, but `identity`."""

    rows: dict[str, Rows]
    access_synced_at: datetime
    not_public: int     # documents that `public` may not read; 0 for a view, which must not tell


def scoped(store_path: Path, scope: Scope, access: AccessFiles | None, *, needs_fresh: bool,
           clock: Callable[[], datetime] = utc_now) -> Scoped:
    """The rows of an export of the store. ExchangeError when it is refused. `access`: the owner's
    access files, for a full export only. `needs_fresh`: refuse a stale access list; for a view it
    is always refused."""
    if scope.user is None:
        return _full(Path(store_path), access, needs_fresh, clock)
    if access is not None:
        raise ExchangeError("the access files go with a full export only: a view must not hold "
                            "them")
    return _view(Path(store_path), scope.user, clock)


def _full(store_path: Path, access: AccessFiles | None, needs_fresh: bool,
          clock: Callable[[], datetime]) -> Scoped:
    p = parts(store_path)
    if needs_fresh:
        try:
            acl.check_fresh(p.acl, clock=clock)
        except AclDenied as e:
            raise ExchangeError(str(e)) from e
    return Scoped(rows_of(p, access, search_settings(store_path)), p.acl.synced_at,
                  sum("public" not in p.acl.docs.get(d, ()) for d in p.store.doc_ids()))


def _view(store_path: Path, user: str, clock: Callable[[], datetime]) -> Scoped:
    may = _resolve(store_path, user, clock)
    try:
        p = parts(store_path)
    except Exception as e:      # as in `_told`
        raise ExchangeError(REFUSED) from e
    if p.acl_id != may.acl_snapshot:
        raise ExchangeError("the access list changed while it was read; run the command again")
    made = rows_of(p, None, None, cut=_View(may.docs, frozenset(may.principals)))
    return Scoped({name: partial(_told, rows) for name, rows in made.items()}, p.acl.synced_at, 0)


def _resolve(store_path: Path, user: str, clock: Callable[[], datetime]) -> acl.Access:
    """What the user may see now. It comes before everything else, so who has no access learns
    nothing of the store's state."""
    if acl.USER.fullmatch(user) is None:
        raise ExchangeError(f"{user[:40]!r} is not a user principal")
    try:
        return acl.resolve(store_path, user, Store.open(store_path).snapshot_id, clock=clock)
    except AclDenied as e:      # the user's name is in order, so F5 is of the list, as F1 is
        text = f"access denied ({e.code}): {DAMAGED_LIST}" if e.code in ("F1", "F5") else str(e)
        raise ExchangeError(text) from e
    except Exception as e:      # as in `_told`; the snapshot is read before the user is looked up
        raise ExchangeError(REFUSED) from e


def _told(rows: Rows) -> Iterator[Row]:
    """The rows; whatever is raised while they are read becomes `REFUSED`. Every exception, not
    only those of a damaged store: any of them can name a hidden document or the path of its
    file."""
    try:
        yield from rows()
    except Exception as e:
        raise ExchangeError(REFUSED) from e


@dataclass(frozen=True)
class _View:
    """The rules for one user (`rows.Cut`)."""

    docs: frozenset[str]
    principals: frozenset[str]

    def graph(self, g: Graph) -> Graph:
        """The graph with the nodes and edges that the user sees, the invalidated edges among them,
        in its order; each node with what visible documents say of it."""
        v = visible(g, self.docs, as_of=None, include_superseded=True, known_at=None)
        edges = {(e.edge_id, e.recorded_from) for es in v.out.values() for e in es}
        edges |= {(e.edge_id, e.recorded_from) for e in v.history}
        return replace(
            g, nodes=v.nodes, lexicon={}, pages=(),
            edges=tuple(e for e in g.edges if (e.edge_id, e.recorded_from) in edges),
            contributions={i: tuple((d, n) for d, n in g.contributions[i] if d in self.docs)
                           for i in v.nodes})

    def keep(self, t: Table, row: Row) -> bool:
        """Whether the rule of the table lets the user see the row. The rows of the graph come from
        `graph`, which applied theirs."""
        if t.rule in ("all", "node", "edge"):
            return True
        if t.rule not in ("doc", "docs", "held"):
            return False
        inside = all(row[c] in self.docs for c in t.docs)
        if t.name == "validity" and inside:
            self._inside(row[c] for c in _VERSIONS)
        if t.name == "unit_links" and row["relation"] in _VERSIONS and not inside and (
                row["from_doc"] in self.docs):
            self._inside([row["to_doc"]])
        return inside and (t.rule != "held" or row["principal"] in self.principals)

    def _inside(self, versions: Iterable[str | None]) -> None:
        if any(d is not None and d not in self.docs for d in versions):
            raise ExchangeError("a document of the view names a version of it that is hidden: all "
                                "versions of a source must have the same readers")


# -- the owner's access files ----------------------------------------------------------------------

def access_files(store_path: Path, directory: Path, policy: Path) -> AccessFiles:
    """The two files that the access list in use was made from. ExchangeError, which names the
    file, for any other: the next sync with it would change who may see what."""
    try:
        _, access = acl.read_head(Path(store_path))
    except AclDenied as e:
        raise ExchangeError(f"{store_path}: {e.reason}") from e
    data = []
    for path in (Path(directory), Path(policy)):
        try:
            data.append(path.read_bytes())
        except OSError as e:
            raise ExchangeError(f"cannot read the access file {path}: {e.strerror or e}") from e
    files = AccessFiles(*data)
    check_access(files, access, (f"directory {directory}", f"policy {policy}"))
    return files
