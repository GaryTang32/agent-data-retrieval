# Unit probes through MCP (D1)

The 60 of 100 unit leak probes with the lowest SHA-256 of `<seed>:<store>/<probe id>` (seed 20261121), each through an `adr mcp` server of its caller. No model calls.

60 probes, 0 leaks, 0 invalid. Handle replays: 77 of 77 identical, 77 handles naming the units.

| store | probes | leaks | invalid |
|---|---|---|---|
| bench | 60 | 0 | 0 |

## Log fields

357 calls through MCP; 357 unit-tool log lines in the probed stores (equal per store: True). Complete (MCP and reference logs): True.
