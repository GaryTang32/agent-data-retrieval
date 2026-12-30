"""What a store gives, said by the code that imports this file (Phase 6 criterion R1). The probe
runs it twice on one scratch copy: here with today's code, and in another process, as a script, with
the code from before Phase 6 first in `PYTHONPATH`. So it imports nothing that the older code lacks,
and nothing of the probes.

What it says is compared byte for byte, so it is given as the texts that the code itself writes,
with keys in their order. One thing is left out: `curation` among the properties of a handle in the
schemas of the MCP tools. That schema is declared for every store, and no handle of a store without
decisions holds the key, as the results compared here show."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

HANDLE = "<handle>"         # in the arguments of a call: the handle of the store as it is


class Replies:
    """A model client that gives the replies `known`; with `inner` it asks that one, and keeps what
    it says. A question that nobody asked before is an error."""

    def __init__(self, known: dict, inner: Any = None, name: str = "", model: str = ""):
        self.known, self.inner = known, inner
        self.name = inner.name if inner is not None else name
        self.model = getattr(inner, "model", self.name) if inner is not None else model

    def complete(self, system: str, user: str, *, max_tokens: int, repeat: int = 0, **kw: Any):
        from adr_eval import llm

        key = json.dumps([system, user, max_tokens, repeat])
        if self.inner is not None and key not in self.known:
            try:
                c = self.inner.complete(system, user, max_tokens=max_tokens, repeat=repeat, **kw)
                self.known[key] = {k: getattr(c, k) for k in (
                    "text", "input_tokens", "output_tokens", "model", "latency_s", "cached",
                    "provider", "notional_cost_usd", "served_model")}
            except llm.ModelError as e:
                self.known[key] = {"error": str(e)}
        said = self.known.get(key, {"error": "a prompt that the other code does not give"})
        if "error" in said:
            raise llm.ModelError(said["error"])
        return SimpleNamespace(**said)


def _text(x: Any) -> str:
    return json.dumps(x, ensure_ascii=True, default=str)


def _listed(server: Any) -> list[str]:
    out = []
    for t in asyncio.run(server.list_tools()):
        d = json.loads(_text(t.model_dump(mode="json")))
        for schema in ("input_schema", "output_schema"):
            (d.get(schema) or {}).get("$defs", {}).get("Handle", {"properties": {}})[
                "properties"].pop("curation", None)
        out.append(_text(d))
    return [*out, str(server.instructions)]


async def _call_all(server: Any, calls: list) -> list[str]:
    from mcp import Client

    out = []
    async with Client(server) as client:
        for name, args in calls:
            r = await client.call_tool(name, args)
            out.append(_text([r.is_error, [c.text for c in r.content], r.structured_content]))
    return out


def said(path: Path, spec: dict, client: Any = None) -> dict[str, str]:
    """What the store at `path` gives, by what was asked: its handle, the ids of its parts when they
    are built again, the tools that are served, and the results of the calls of `spec` for each of
    its callers, called straight and over MCP."""
    from adr_store import handles, mcp_server
    from adr_store.graph.build import build_graph, graph_inputs
    from adr_store.graph.overlay import write_graph
    from adr_store.store import Store
    from adr_store.tools import ToolError, Tools
    from adr_store.units.build import build_units

    path = Path(path)
    out: dict[str, str] = {}
    h = handles.current(path, Store.open(path).snapshot_id)
    out["handle"], out["handle as JSON"] = _text(h.model_dump()), h.model_dump_json()

    def done(calls: list) -> list:
        return [(name, {k: h.model_dump() if v == HANDLE else v for k, v in args.items()})
                for name, args in calls]

    active = spec["index"]
    if active is not None:
        out["id of the index"] = Tools(path).index(
            active["system"], lexical_only=active["lexical_only"], w_bc=active["w_bc"],
            weight=None if active["lexical_only"] else active["w"]).fingerprint
    out["id of the units"] = build_units(path, spec["corpus"], passes=tuple(spec["passes"]),
                                         client=client).units_id
    if spec["graph"]:
        out["id of the graph"] = write_graph(path, build_graph(graph_inputs(path)),
                                             spec["parent"])[0]
    for every in (False, True):
        server = mcp_server.build_server(path, spec["callers"][0], all_layers=every)
        for k, text in enumerate(_listed(server)):
            out[f"served tools, all layers {every}: {k}"] = text
    for caller in (None, *spec["callers"]):
        t = Tools(path, acl=caller is not None, caller=caller)
        for k, (name, args) in enumerate(done(spec["calls"])):
            try:
                r = _text(getattr(t, name)(**args).to_dict())
            except ToolError as e:
                r = f"{type(e).__name__}: {e}"
            out[f"call {k} of {name} by {caller}"] = r
        if caller is not None:
            calls = done(spec["calls"])
            server = mcp_server.build_server(path, caller, all_layers=True)
            for k, r in enumerate(asyncio.run(_call_all(server, calls))):
                out[f"call {k} of {calls[k][0]} by {caller}, over MCP"] = r
    return out


def main() -> int:
    import adr_store

    path, spec_file, out_file = map(Path, sys.argv[1:])
    spec = json.loads(spec_file.read_bytes())
    replies = Replies(spec["replies"], name=spec["client"][0], model=spec["client"][1])
    data = {"code": str(Path(adr_store.__file__).resolve().parent),
            "said": said(path, spec, replies if spec["passes"] else None)}
    out_file.write_text(json.dumps(data), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
