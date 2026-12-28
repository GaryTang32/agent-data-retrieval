"""`config/curation.json`: the optional curation tools, their limits, the table columns
`value_conflict` compares, and each corpus's golden file for `stale_golden` (Phase 6 spec §5,
§9)."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "curation.json"
GOLDEN_ROOT = CONFIG_PATH.parents[1]    # what the paths of `golden` are relative to


class CurationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    report_gap: bool  # serve the MCP tool `report_gap`
    kb_propose: bool  # serve the MCP tool `kb_propose`
    max_text: int = Field(ge=1)  # characters of one free text
    max_open_per_caller: int = Field(ge=1)
    value_columns: dict[str, list[str]]  # table -> columns `value_conflict` compares
    golden: dict[str, str]  # corpus -> golden items file, relative to the repository


def curation_config(path: Path = CONFIG_PATH) -> CurationConfig:
    return CurationConfig.model_validate_json(Path(path).read_bytes())
