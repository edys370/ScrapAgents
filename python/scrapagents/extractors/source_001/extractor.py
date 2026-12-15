"""Deterministic extractor for pvpoke.com static JSON endpoints.

Supports two datasets driven by a single generic Airflow DAG:
- ``leagues``: fast catalog of active leagues/cups from ``gamemaster.json``.
- ``rankings``: Top N (max 200) ranked Pokemon for the selected ``league`` (default ``all__1500``).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import urllib.request
from typing import Any

from scrapagents.runtime_client import HttpRuntimeClient

SOURCE_ID = "source_001"
BASE_URL = "https://pvpoke.com"
GAMEMASTER_URL = f"{BASE_URL}/data/gamemaster.json"
DEFAULT_LEAGUE = "all__1500"
DEFAULT_LIMIT = 200
MAX_LIMIT = 200
USER_AGENT = "ScrapAgents/0.1 (personal Pokemon GO PvP analyzer)"

OPEN_LEAGUES: tuple[tuple[str, str, int], ...] = (
    ("all__1500", "Great League (Liga Super)", 1500),
    ("all__2500", "Ultra League (Liga Ultra)", 2500),
    ("all__10000", "Master League (Liga Master)", 10000),
)

# Official Pokemon GO defensive multipliers (attacker_type -> defender_type -> multiplier).
# Immune types in mainline Pokemon count as double resistance (0.390625) in Pokemon GO.
_IMMUNE = 0.390625
_RESIST = 0.625
_SUPER = 1.6

TYPE_CHART: dict[str, dict[str, float]] = {
    "normal": {"rock": _RESIST, "ghost": _IMMUNE, "steel": _RESIST},
    "fire": {
        "fire": _RESIST,
        "water": _RESIST,
        "grass": _SUPER,
        "ice": _SUPER,
        "bug": _SUPER,
        "rock": _RESIST,
        "dragon": _RESIST,
        "steel": _SUPER,
    },
    "water": {
        "fire": _SUPER,
        "water": _RESIST,
        "grass": _RESIST,
        "ground": _SUPER,
        "rock": _SUPER,
        "dragon": _RESIST,
    },
    "electric": {
        "water": _SUPER,
        "electric": _RESIST,
        "grass": _RESIST,
        "ground": _IMMUNE,
        "flying": _SUPER,
        "dragon": _RESIST,
    },
    "grass": {
        "fire": _RESIST,
        "water": _SUPER,
        "grass": _RESIST,
        "poison": _RESIST,
        "ground": _SUPER,
        "flying": _RESIST,
        "bug": _RESIST,
        "rock": _SUPER,
        "dragon": _RESIST,
        "steel": _RESIST,
    },
    "ice": {
        "fire": _RESIST,
        "water": _RESIST,
        "grass": _SUPER,
        "ice": _RESIST,
        "ground": _SUPER,
        "flying": _SUPER,
        "dragon": _SUPER,
        "steel": _RESIST,
    },
    "fighting": {
        "normal": _SUPER,
        "ice": _SUPER,
        "poison": _RESIST,
        "flying": _RESIST,
        "psychic": _RESIST,
        "bug": _RESIST,
        "rock": _SUPER,
        "ghost": _IMMUNE,
        "dark": _SUPER,
        "steel": _SUPER,
        "fairy": _RESIST,
    },
    "poison": {
        "grass": _SUPER,
        "poison": _RESIST,
        "ground": _RESIST,
        "rock": _RESIST,
        "ghost": _RESIST,
        "steel": _IMMUNE,
        "fairy": _SUPER,
    },
    "ground": {
        "fire": _SUPER,
        "electric": _SUPER,
        "grass": _RESIST,
        "poison": _SUPER,
        "flying": _IMMUNE,
        "bug": _RESIST,
        "rock": _SUPER,
        "steel": _SUPER,
    },
    "flying": {
        "electric": _RESIST,
        "grass": _SUPER,
        "fighting": _SUPER,
        "bug": _SUPER,
        "rock": _RESIST,
        "steel": _RESIST,
    },
    "psychic": {
        "fighting": _SUPER,
        "poison": _SUPER,
        "psychic": _RESIST,
        "dark": _IMMUNE,
        "steel": _RESIST,
    },
    "bug": {
        "fire": _RESIST,
        "grass": _SUPER,
        "fighting": _RESIST,
        "poison": _RESIST,
        "flying": _RESIST,
        "psychic": _SUPER,
        "ghost": _RESIST,
        "dark": _SUPER,
        "steel": _RESIST,
        "fairy": _RESIST,
    },
    "rock": {
        "fire": _SUPER,
        "ice": _SUPER,
        "fighting": _RESIST,
        "ground": _RESIST,
        "flying": _SUPER,
        "bug": _SUPER,
        "steel": _RESIST,
    },
    "ghost": {"normal": _IMMUNE, "psychic": _SUPER, "ghost": _SUPER, "dark": _RESIST},
    "dragon": {"dragon": _SUPER, "steel": _RESIST, "fairy": _IMMUNE},
    "dark": {
        "fighting": _RESIST,
        "psychic": _SUPER,
        "ghost": _SUPER,
        "dark": _RESIST,
        "fairy": _RESIST,
    },
    "steel": {
        "fire": _RESIST,
        "water": _RESIST,
        "electric": _RESIST,
        "ice": _SUPER,
        "rock": _SUPER,
        "steel": _RESIST,
        "fairy": _SUPER,
    },
    "fairy": {
        "fire": _RESIST,
        "fighting": _SUPER,
        "poison": _RESIST,
        "dragon": _SUPER,
        "dark": _SUPER,
        "steel": _RESIST,
    },
}


def parse_league_id(league_id: str) -> tuple[str, int]:
    """Parse ``<cup>__<cp>`` into ``(cup, cp)``."""
    raw = (league_id or DEFAULT_LEAGUE).strip().lower()
    if "__" not in raw:
        raise ValueError(f"league must follow <cup>__<cp> format, got {league_id!r}")
    cup, cp_str = raw.split("__", 1)
    if not cup or not cp_str.isdigit():
        raise ValueError(f"invalid league identifier {league_id!r}")
    return cup, int(cp_str)


def rankings_url(cup: str, cp: int) -> str:
    return f"{BASE_URL}/data/rankings/{cup}/overall/rankings-{cp}.json"


def compute_type_matchups(defender_types: list[str]) -> tuple[list[str], list[str]]:
    """Return ``(weaknesses, resistances)`` for a Pokemon with ``defender_types``."""
    clean = [t.lower() for t in defender_types if t and t.lower() != "none"]
    weaknesses: list[str] = []
    resistances: list[str] = []
    for atk_type, chart in TYPE_CHART.items():
        mult = 1.0
        for def_type in clean:
            mult *= chart.get(def_type, 1.0)
        if mult > 1.05:
            weaknesses.append(atk_type)
        elif mult < 0.95:
            resistances.append(atk_type)
    return sorted(weaknesses), sorted(resistances)


def resolve_base_species(species_id: str, by_id: dict[str, dict[str, Any]]) -> str:
    """Walk ``family.parent`` safely to find the earliest pre-evolution speciesId."""
    current = species_id
    visited: set[str] = set()
    while current not in visited:
        visited.add(current)
        entry = by_id.get(current)
        if not entry:
            break
        parent = (entry.get("family") or {}).get("parent")
        if not parent or parent not in by_id:
            break
        current = str(parent)
    return current


def extract_leagues(gamemaster: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract selectable leagues/cups from PvPoke ``gamemaster.json``."""
    records: list[dict[str, Any]] = []
    seen: set[str] = set()

    for league_id, title, cp in OPEN_LEAGUES:
        cup, _ = parse_league_id(league_id)
        seen.add(league_id)
        records.append(
            {
                "league_id": league_id,
                "title": title,
                "cup": cup,
                "cp": cp,
                "rankings_url": rankings_url(cup, cp),
                "is_active": True,
                "rules": [],
            }
        )

    for fmt in gamemaster.get("formats") or []:
        if fmt.get("hideRankings"):
            continue
        cup = str(fmt.get("cup") or "").strip().lower()
        cp = fmt.get("cp")
        if not cup or cup == "custom" or not isinstance(cp, int):
            continue
        league_id = f"{cup}__{cp}"
        if league_id in seen:
            continue
        seen.add(league_id)
        records.append(
            {
                "league_id": league_id,
                "title": str(fmt.get("title") or league_id),
                "cup": cup,
                "cp": cp,
                "rankings_url": rankings_url(cup, cp),
                "is_active": True,
                "rules": list(fmt.get("rules") or []),
            }
        )
    return records


def _recommended_iv_level(entry: dict[str, Any], cp: int) -> tuple[str | None, float | None]:
    defaults = entry.get("defaultIVs") or {}
    spread = defaults.get(f"cp{cp}") or defaults.get("cp1500") or defaults.get("cp2500")
    if isinstance(spread, list) and len(spread) == 4:
        level, atk, defense, sta = spread
        return f"{atk}/{defense}/{sta}", float(level)
    return None, None


def extract_rankings(
    rankings: list[dict[str, Any]],
    gamemaster: dict[str, Any],
    league_id: str = DEFAULT_LEAGUE,
    *,
    limit: int = DEFAULT_LIMIT,
) -> list[dict[str, Any]]:
    """Build Top N (max 200) normalized ranking records enriched from ``gamemaster.json``."""
    cup, cp = parse_league_id(league_id)
    cap = max(1, min(int(limit), MAX_LIMIT))
    by_id: dict[str, dict[str, Any]] = {
        str(p["speciesId"]): p for p in gamemaster.get("pokemon") or [] if p.get("speciesId")
    }

    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rankings[:cap], start=1):
        species_id = str(row.get("speciesId") or "")
        if not species_id:
            continue
        meta = by_id.get(species_id) or {}
        raw_types = [t for t in (meta.get("types") or []) if t and t != "none"]
        weaknesses, resistances = compute_type_matchups(raw_types)
        moveset = list(row.get("moveset") or [])
        fast_move = str(moveset[0]) if moveset else ""
        charged_moves = [str(m) for m in moveset[1:]]
        elite = set(meta.get("eliteMoves") or [])
        legacy_moves = [m for m in moveset if m in elite]

        alt_moves: list[str] = []
        if legacy_moves:
            usage_moves = row.get("moves") or {}
            raw_usage = (usage_moves.get("fastMoves") or []) + (
                usage_moves.get("chargedMoves") or []
            )
            candidates = [str(m.get("moveId")) for m in raw_usage if m.get("moveId")]
            seen_set = set(moveset) | elite
            for cand in candidates:
                if cand not in seen_set:
                    alt_moves.append(cand)
                    seen_set.add(cand)
                if len(alt_moves) >= 3:
                    break

        rec_ivs, rec_level = _recommended_iv_level(meta, cp)
        is_shadow = species_id.endswith("_shadow") or "(shadow)" in str(
            row.get("speciesName") or ""
        ).lower()
        base_id = resolve_base_species(species_id, by_id)
        if base_id.endswith("_shadow"):
            non_shadow = base_id.removesuffix("_shadow")
            if non_shadow in by_id:
                base_id = resolve_base_species(non_shadow, by_id)

        records.append(
            {
                "league": f"{cup}__{cp}",
                "id": str(idx),
                "species_id": species_id,
                "rank": idx,
                "name": str(row.get("speciesName") or meta.get("speciesName") or species_id),
                "types": raw_types,
                "score": float(row.get("score") or 0.0),
                "is_shadow": is_shadow,
                "recommended_ivs": rec_ivs,
                "recommended_level": rec_level,
                "base_species_id": base_id,
                "fast_move": fast_move,
                "charged_moves": charged_moves,
                "legacy_moves": legacy_moves,
                "alternative_moves": alt_moves,
                "weaknesses": weaknesses,
                "resistances": resistances,
                "key_wins": list(row.get("matchups") or []),
                "key_losses": list(row.get("counters") or []),
                "special_mechanics": meta.get("formChange"),
                "source_url": f"{BASE_URL}/rankings/{cup}/{cp}/overall/{species_id}",
            }
        )
    return records


def _fetch_json(url: str, timeout: float = 30.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def run(
    *,
    dataset: str,
    ingest_date: str,
    league: str = DEFAULT_LEAGUE,
    limit: int = DEFAULT_LIMIT,
    runtime_url: str,
) -> dict[str, Any]:
    gamemaster = _fetch_json(GAMEMASTER_URL)
    if dataset == "leagues":
        records = extract_leagues(gamemaster)
        filename = "leagues.json"
    elif dataset == "rankings":
        cup, cp = parse_league_id(league)
        raw_rankings = _fetch_json(rankings_url(cup, cp))
        records = extract_rankings(raw_rankings, gamemaster, league_id=league, limit=limit)
        filename = f"rankings_{cup}_{cp}.json"
    else:
        raise ValueError(f"unsupported dataset {dataset!r}; expected 'leagues' or 'rankings'")

    payload = json.dumps(records, ensure_ascii=False).encode("utf-8")
    client = HttpRuntimeClient(runtime_url)
    return client.ingest(
        SOURCE_ID,
        dataset,
        [payload],
        ingest_date=ingest_date,
        content_type="application/json",
        filename=filename,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PvPoke deterministic JSON extractor")
    parser.add_argument("--dataset", required=True, choices=("leagues", "rankings"))
    parser.add_argument("--ingest-date", required=True)
    parser.add_argument("--league", default=os.environ.get("PVPOKE_LEAGUE", DEFAULT_LEAGUE))
    parser.add_argument(
        "--limit",
        type=int,
        default=int(os.environ.get("PVPOKE_LIMIT", str(DEFAULT_LIMIT))),
    )
    parser.add_argument(
        "--runtime-url", default=os.environ.get("RUNTIME_URL", "http://127.0.0.1:8088")
    )
    args = parser.parse_args(argv)
    receipt = run(
        dataset=args.dataset,
        ingest_date=args.ingest_date,
        league=args.league,
        limit=args.limit,
        runtime_url=args.runtime_url,
    )
    print(json.dumps(dataclasses.asdict(receipt), ensure_ascii=False))
    return 0
