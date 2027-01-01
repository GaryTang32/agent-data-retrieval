"""The commands `adr export` and `adr import` (Phase 6B spec §7, §8). `cli.py` calls `register` and
turns an ExchangeError into exit code 2 with its message, never its cause: of a refused view that
can name a hidden document (`exchange.scope`). The work is in `adr_store.exchange.run`; the
libraries of the target systems are loaded there, when one is used."""

from __future__ import annotations

import argparse
from pathlib import Path

from adr_store import acl
from adr_store.exchange.backend import SYSTEMS
from adr_store.exchange.model import ExchangeError

WHERE = ("a new directory, or an empty one (for ducklake and iceberg); the name of a new schema "
         "(for postgres), in the database that the PG* variables of the environment name; the name "
         "of a database without any node (for neo4j; the community edition has one, neo4j), on the "
         "server of NEO4J_URI, with NEO4J_USERNAME and NEO4J_PASSWORD")
NO_PROTECTION = ("An export leaves the access check of the store behind. Nothing in ducklake, "
                 "iceberg or neo4j protects it. Whoever can open it reads all of it. In "
                 "postgres a full "
                 "export has row rules: a login role reads only what the user may see to whom the "
                 "owner maps it. They do not hold for superusers, for the role that made the "
                 "export, for roles with BYPASSRLS, REPLICATION or access to the server's files, "
                 "or for members of such roles. A view in postgres is readable for the role that "
                 "made it, and whoever is granted it reads all of it. ")


def register(subparsers) -> None:
    """Add both commands to the subparsers of `adr`."""
    p = subparsers.add_parser(
        "export", help="write a store, or what one user may see of it, to another system "
                       "(Phase 6B)",
        description="Write a store to another system, with where each value came from and who may "
                    "read it. Say for whom: --as USER writes only what this user may see now, and "
                    "cannot be imported; --full writes everything, for the owner, and `adr import` "
                    f"makes the same store of it. {NO_PROTECTION}An export keeps the access list "
                    "of its moment: a permission that is withdrawn later is not withdrawn in it. "
                    "Delete the export then, and make a new one. Nothing that exists is "
                    "overwritten. Exit 0, or 2 when refused.")
    p.add_argument("--store", type=Path, required=True, help="store directory")
    p.add_argument("--to", required=True, choices=SYSTEMS, help="the system to write to")
    p.add_argument("--target", required=True, metavar="WHERE", help=WHERE)
    scope = p.add_mutually_exclusive_group(required=True)
    scope.add_argument("--as", dest="as_user", default=None, metavar="USER",
                       help="only what this user principal (e.g. user:acme-0) may see now")
    scope.add_argument("--full", action="store_true",
                       help="everything, with the names of all users and groups")
    p.add_argument("--directory", type=Path, default=None,
                   help=f"with --full: the directory that the access list was made from (default "
                        f"{acl.DIRECTORY_PATH.name} in {acl.DIRECTORY_PATH.parent})")
    p.add_argument("--policy", type=Path, default=None,
                   help=f"with --full: the policy that the access list was made from (default "
                        f"{acl.POLICY_PATH.name} there)")
    p.add_argument("--without-access-files", action="store_true",
                   help="with --full: leave these two files out; an imported store then needs them "
                        "from elsewhere")
    p.set_defaults(fn=lambda a: _export(p, a))

    p = subparsers.add_parser(
        "import", help="make a store again from a full export (Phase 6B)",
        description="Make the store of a full export again, file for file, in a new directory. "
                    "Every file is checked by the hash that the store's own ids state, and all "
                    "rows by the exchange id; a damaged, unfinished or changed export is refused "
                    "and nothing is left. The owner's access files go to NEW-access/ beside it. "
                    "The commands that are left to do are printed. Exit 0, or 2 when refused.")
    p.add_argument("--from", dest="from_", required=True, choices=SYSTEMS,
                   help="the system that holds the export")
    p.add_argument("--target", required=True, metavar="WHERE",
                   help="where the export is now: a directory, for postgres a schema, for "
                        "neo4j a database")
    p.add_argument("--store", type=Path, required=True, metavar="NEW",
                   help="the new store directory")
    p.set_defaults(fn=_import)


def _export(p: argparse.ArgumentParser, a: argparse.Namespace) -> int:
    from adr_store.exchange.run import export_store
    from adr_store.exchange.scope import Scope, access_files

    named = a.directory is not None or a.policy is not None
    if not a.full and (named or a.without_access_files):
        p.error("--directory, --policy and --without-access-files go with --full only")
    if named and a.without_access_files:
        p.error("--without-access-files leaves out what --directory and --policy name")
    files = None
    if a.full and not a.without_access_files:
        files = access_files(a.store, a.directory or acl.DIRECTORY_PATH,
                             a.policy or acl.POLICY_PATH)
    with _interruptible("the export"):
        r = export_store(a.store, a.to, a.target, Scope(a.as_user), files)
    print(f"exported to {a.to}, for {'the owner' if a.full else a.as_user}")
    _print(r)
    for note in r.notes:
        print(note)
    return 0


def _import(a: argparse.Namespace) -> int:
    from adr_store.exchange.run import import_store

    with _interruptible("the import"):
        r = import_store(a.from_, a.target, a.store)
    print(f"imported from {a.from_}")
    _print(r)
    print("Compare the exchange_id with the one that the export printed. The decisions' log, "
          "reported gaps, reports, stewards and search settings have no other proof.")
    for note in r.notes:
        print(note)
    if r.next_commands:
        print("Left to do:")
    for command in r.next_commands:
        print(f"  {command}")
    return 0


def _print(r) -> None:
    from adr_store.exchange.run import STATE

    print(f"exchange_id: {r.exchange_id}")
    for name, id_ in zip(STATE, r.ids, strict=True):
        if id_ is not None:
            print(f"  {name}: {id_}")
    print("rows:")
    for table, n in r.rows.items():
        print(f"  {table}: {n}")


class _interruptible:
    """Ctrl-C as an ordinary error. The traceback of Python would print the chain of causes."""

    def __init__(self, what: str):
        self.what = what

    def __enter__(self) -> None: ...

    def __exit__(self, kind: type[BaseException] | None, *_: object) -> None:
        if kind is not None and issubclass(kind, KeyboardInterrupt):
            raise ExchangeError(f"{self.what} was stopped; nothing of it is left") from None
