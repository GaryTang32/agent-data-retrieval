"""The code-built graph sources (Phase 5 spec §5.2, P2): `common` (structure, units, versions,
near-duplicates; shared by every corpus) and one module per corpus (`gov`, `research`,
`bench`). Each builder takes a `build.SourceCtx` and returns (nodes, edges)."""
