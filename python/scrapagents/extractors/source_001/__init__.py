"""Deterministic extractor for PvPoke (Pokemon GO PvP rankings and leagues catalog)."""

from scrapagents.extractors.source_001.extractor import (
    DEFAULT_LEAGUE,
    MAX_LIMIT,
    compute_type_matchups,
    extract_leagues,
    extract_rankings,
    parse_league_id,
    resolve_base_species,
)

__all__ = [
    "DEFAULT_LEAGUE",
    "MAX_LIMIT",
    "compute_type_matchups",
    "extract_leagues",
    "extract_rankings",
    "parse_league_id",
    "resolve_base_species",
]
