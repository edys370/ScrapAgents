"""Deterministic extractor for pvpoke.com static JSON endpoints.

Supports two datasets driven by a single generic Airflow DAG:
- ``leagues``: fast catalog of active leagues/cups from ``gamemaster.json``.
- ``rankings``: Top N (max 200) ranked Pokemon for the selected ``league`` (default ``all__1500``).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import re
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


# Official Pokemon GO CP Multipliers for levels 1.0 to 50.0 (step 0.5).
CPM_BY_LEVEL: tuple[tuple[float, float], ...] = (
    (1.0, 0.094),
    (1.5, 0.1351374318),
    (2.0, 0.16639787),
    (2.5, 0.192650919),
    (3.0, 0.21573247),
    (3.5, 0.2365726613),
    (4.0, 0.25572005),
    (4.5, 0.2735303812),
    (5.0, 0.29024988),
    (5.5, 0.3060573775),
    (6.0, 0.3210876),
    (6.5, 0.3354450362),
    (7.0, 0.34921268),
    (7.5, 0.3624577511),
    (8.0, 0.3752356),
    (8.5, 0.387592416),
    (9.0, 0.39956728),
    (9.5, 0.4111935514),
    (10.0, 0.4225),
    (10.5, 0.4329264091),
    (11.0, 0.44310755),
    (11.5, 0.4530599591),
    (12.0, 0.4627984),
    (12.5, 0.472336093),
    (13.0, 0.48168495),
    (13.5, 0.4908558003),
    (14.0, 0.49985844),
    (14.5, 0.508701765),
    (15.0, 0.51739395),
    (15.5, 0.5259425113),
    (16.0, 0.5343543),
    (16.5, 0.5426357375),
    (17.0, 0.5507927),
    (17.5, 0.5588305862),
    (18.0, 0.5667545),
    (18.5, 0.57456913),
    (19.0, 0.5822789),
    (19.5, 0.5898879072),
    (20.0, 0.5974),
    (20.5, 0.6048236651),
    (21.0, 0.6121573),
    (21.5, 0.6194041216),
    (22.0, 0.6265671),
    (22.5, 0.6336491432),
    (23.0, 0.64065295),
    (23.5, 0.6475809666),
    (24.0, 0.65443563),
    (24.5, 0.6612192524),
    (25.0, 0.667934),
    (25.5, 0.6745818959),
    (26.0, 0.6811649),
    (26.5, 0.6876849038),
    (27.0, 0.69414365),
    (27.5, 0.70054287),
    (28.0, 0.7068842),
    (28.5, 0.7131691091),
    (29.0, 0.7193991),
    (29.5, 0.7255756136),
    (30.0, 0.7317),
    (30.5, 0.7347410093),
    (31.0, 0.7377695),
    (31.5, 0.7407855938),
    (32.0, 0.74378943),
    (32.5, 0.7467812109),
    (33.0, 0.74976104),
    (33.5, 0.7527290867),
    (34.0, 0.7556855),
    (34.5, 0.7586303683),
    (35.0, 0.76156384),
    (35.5, 0.7644860647),
    (36.0, 0.76739717),
    (36.5, 0.7702972656),
    (37.0, 0.7731865),
    (37.5, 0.7760649616),
    (38.0, 0.77893275),
    (38.5, 0.7817900548),
    (39.0, 0.784637),
    (39.5, 0.7874736075),
    (40.0, 0.7903),
    (40.5, 0.792803968),
    (41.0, 0.79530001),
    (41.5, 0.797800015),
    (42.0, 0.8003),
    (42.5, 0.802799995),
    (43.0, 0.8053),
    (43.5, 0.8078),
    (44.0, 0.81029999),
    (44.5, 0.812799985),
    (45.0, 0.81529999),
    (45.5, 0.81779999),
    (46.0, 0.82029999),
    (46.5, 0.82279999),
    (47.0, 0.82529999),
    (47.5, 0.82779999),
    (48.0, 0.83029999),
    (48.5, 0.83279999),
    (49.0, 0.83529999),
    (49.5, 0.83779999),
    (50.0, 0.84029999),
)
_SAFE_IDENT_RE = re.compile(r"^[a-z0-9_]+$")


def make_pokedex_id(dex: int | None, species_id: str) -> str:
    """Format ID as zero-padded Pokedex number, preserving form/shadow suffix if any."""
    if not dex:
        return species_id
    prefix = f"{int(dex):04d}"
    if "_" in species_id:
        _, suffix = species_id.split("_", 1)
        return f"{prefix}_{suffix}"
    return prefix


def league_table_name(league_id: str) -> str:
    """Return safe per-league PostgreSQL table name: ``pvpoke__<cup>__<cp>``."""
    cup, cp = parse_league_id(league_id)
    table = f"pvpoke__{cup}__{cp}"
    if not _SAFE_IDENT_RE.match(table):
        raise ValueError(f"unsafe league table name {table!r}")
    return table


def compute_optimal_iv_level(
    base_stats: dict[str, Any] | None,
    cp_cap: int,
    *,
    max_level: float = 50.0,
) -> tuple[str | None, float | None]:
    """Compute Rank #1 stat-product IV spread and exact level for ``cp_cap``."""
    if not base_stats:
        return None, None
    b_atk = int(base_stats.get("atk") or 0)
    b_def = int(base_stats.get("def") or 0)
    b_hp = int(base_stats.get("hp") or 0)
    if b_atk <= 0 or b_def <= 0 or b_hp <= 0:
        return None, None
    if cp_cap >= 10000:
        return "15/15/15", max_level

    best_product = -1.0
    best_cp = -1
    best_result: tuple[int, int, int, float] | None = None
    levels = [(lv, cpm) for lv, cpm in CPM_BY_LEVEL if lv <= max_level]

    for iv_a in range(16):
        eff_a = b_atk + iv_a
        for iv_d in range(16):
            eff_d = b_def + iv_d
            sqrt_d = math.sqrt(eff_d)
            for iv_h in range(16):
                eff_h = b_hp + iv_h
                sqrt_h = math.sqrt(eff_h)
                base_cp_factor = eff_a * sqrt_d * sqrt_h / 10.0
                # Find highest level where CP <= cp_cap (binary search over CPM).
                lo, hi = 0, len(levels) - 1
                chosen = -1
                while lo <= hi:
                    mid = (lo + hi) // 2
                    cpm = levels[mid][1]
                    cp = max(10, int(math.floor(base_cp_factor * cpm * cpm)))
                    if cp <= cp_cap:
                        chosen = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1
                if chosen < 0:
                    continue
                lv, cpm = levels[chosen]
                cp = max(10, int(math.floor(base_cp_factor * cpm * cpm)))
                hp_stat = max(10, int(math.floor(eff_h * cpm)))
                product = (eff_a * cpm) * (eff_d * cpm) * hp_stat
                if product > best_product or (
                    math.isclose(product, best_product, rel_tol=1e-12) and cp > best_cp
                ):
                    best_product = product
                    best_cp = cp
                    best_result = (iv_a, iv_d, iv_h, lv)

    if best_result is None:
        return None, None
    iv_a, iv_d, iv_h, lv = best_result
    return f"{iv_a}/{iv_d}/{iv_h}", lv


def _recommended_iv_level(entry: dict[str, Any], cp: int) -> tuple[str | None, float | None]:
    opt_ivs, opt_level = compute_optimal_iv_level(entry.get("baseStats"), cp)
    if opt_ivs is not None and opt_level is not None:
        return opt_ivs, opt_level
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

        dex_num = int(meta["dex"]) if meta.get("dex") is not None else None
        pokedex_id = make_pokedex_id(dex_num, species_id)

        records.append(
            {
                "league": f"{cup}__{cp}",
                "id": pokedex_id,
                "dex": dex_num,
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


def _pg_dsn() -> str:
    if url := os.environ.get("DATABASE_URL"):
        return url
    host = os.environ.get("POSTGRES_HOST", "postgres")
    port = os.environ.get("POSTGRES_PORT", "5432")
    db = os.environ.get("POSTGRES_DB", "scrapagents")
    user = os.environ.get("POSTGRES_USER", "scrapagents")
    password = os.environ.get("POSTGRES_PASSWORD", "change-me-local-only")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


def _ensure_schemas(cur: Any) -> None:
    for schema in ("bronze", "silver", "gold", "productos"):
        cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema};")


def sync_leagues_medallion(records: list[dict[str, Any]], dsn: str | None = None) -> dict[str, int]:
    """Sync ``leagues`` catalog across ``bronze`` -> ``silver`` -> ``gold``."""
    import psycopg2  # noqa: PLC0415

    conn = psycopg2.connect(dsn or _pg_dsn())
    try:
        with conn, conn.cursor() as cur:
            _ensure_schemas(cur)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS silver.pvpoke__leagues (
                    league_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    cup TEXT NOT NULL,
                    cp INTEGER NOT NULL,
                    rankings_url TEXT NOT NULL,
                    is_active BOOLEAN NOT NULL,
                    rules JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS gold.pvpoke__leagues (
                    league_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    cup TEXT NOT NULL,
                    cp INTEGER NOT NULL,
                    format_tier TEXT NOT NULL,
                    rankings_url TEXT NOT NULL,
                    rule_count INTEGER NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            ids = [r["league_id"] for r in records]
            for r in records:
                cur.execute(
                    """
                    INSERT INTO silver.pvpoke__leagues (
                        league_id, title, cup, cp, rankings_url, is_active, rules, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, NOW())
                    ON CONFLICT (league_id) DO UPDATE SET
                        title = EXCLUDED.title,
                        cup = EXCLUDED.cup,
                        cp = EXCLUDED.cp,
                        rankings_url = EXCLUDED.rankings_url,
                        is_active = EXCLUDED.is_active,
                        rules = EXCLUDED.rules,
                        updated_at = NOW();
                    """,
                    (
                        r["league_id"],
                        r["title"],
                        r["cup"],
                        r["cp"],
                        r["rankings_url"],
                        r["is_active"],
                        json.dumps(r.get("rules") or [], ensure_ascii=False),
                    ),
                )
                tier = (
                    "little"
                    if r["cp"] <= 500
                    else "great"
                    if r["cp"] <= 1500
                    else "ultra"
                    if r["cp"] <= 2500
                    else "master"
                )
                cur.execute(
                    """
                    INSERT INTO gold.pvpoke__leagues (
                        league_id, title, cup, cp, format_tier,
                        rankings_url, rule_count, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (league_id) DO UPDATE SET
                        title = EXCLUDED.title,
                        cup = EXCLUDED.cup,
                        cp = EXCLUDED.cp,
                        format_tier = EXCLUDED.format_tier,
                        rankings_url = EXCLUDED.rankings_url,
                        rule_count = EXCLUDED.rule_count,
                        updated_at = NOW();
                    """,
                    (
                        r["league_id"],
                        r["title"],
                        r["cup"],
                        r["cp"],
                        tier,
                        r["rankings_url"],
                        len(r.get("rules") or []),
                    ),
                )
            cur.execute(
                "DELETE FROM silver.pvpoke__leagues WHERE NOT (league_id = ANY(%s));",
                (ids,),
            )
            cur.execute("DELETE FROM gold.pvpoke__leagues WHERE NOT (league_id = ANY(%s));", (ids,))
            return {"silver_rows": len(records), "gold_rows": len(records)}
    finally:
        conn.close()


def _format_acquisition_hint(r: dict[str, Any]) -> str:
    base = str(r.get("base_species_id") or r["species_id"]).replace("_", " ")
    ivs = r.get("recommended_ivs") or "?"
    lv = r.get("recommended_level")
    lv_str = f"{lv:g}" if isinstance(lv, (int, float)) else "?"
    shadow_tag = " (Shadow)" if r.get("is_shadow") else ""
    return f"{base}{shadow_tag} {ivs} lv {lv_str}"


def sync_league_table(league_id: str, records: list[dict[str, Any]], dsn: str | None = None) -> int:
    """Atomically sync ``bronze``, ``silver``, and ``gold`` tables for one league."""
    import psycopg2  # noqa: PLC0415

    table = league_table_name(league_id)
    conn = psycopg2.connect(dsn or _pg_dsn())
    try:
        with conn, conn.cursor() as cur:
            _ensure_schemas(cur)
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS bronze.{table} (
                    id TEXT PRIMARY KEY,
                    dex INTEGER,
                    species_id TEXT NOT NULL,
                    rank INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    score DOUBLE PRECISION NOT NULL,
                    is_shadow BOOLEAN NOT NULL,
                    recommended_ivs TEXT,
                    recommended_level DOUBLE PRECISION,
                    base_species_id TEXT,
                    fast_move TEXT NOT NULL,
                    charged_moves JSONB NOT NULL,
                    legacy_moves JSONB,
                    alternative_moves JSONB,
                    types JSONB NOT NULL,
                    weaknesses JSONB,
                    resistances JSONB,
                    key_wins JSONB,
                    key_losses JSONB,
                    special_mechanics JSONB,
                    source_url TEXT NOT NULL,
                    payload JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS silver.{table} (
                    id TEXT PRIMARY KEY,
                    dex INTEGER,
                    species_id TEXT NOT NULL,
                    rank INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    score DOUBLE PRECISION NOT NULL,
                    is_shadow BOOLEAN NOT NULL,
                    recommended_ivs TEXT,
                    recommended_level DOUBLE PRECISION,
                    base_species_id TEXT,
                    fast_move TEXT NOT NULL,
                    charged_moves JSONB NOT NULL,
                    legacy_moves JSONB NOT NULL,
                    alternative_moves JSONB NOT NULL,
                    types JSONB NOT NULL,
                    weaknesses JSONB NOT NULL,
                    resistances JSONB NOT NULL,
                    key_wins JSONB NOT NULL,
                    key_losses JSONB NOT NULL,
                    special_mechanics JSONB,
                    source_url TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS gold.{table} (
                    id TEXT PRIMARY KEY,
                    dex INTEGER,
                    species_id TEXT NOT NULL,
                    rank INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    score DOUBLE PRECISION NOT NULL,
                    is_shadow BOOLEAN NOT NULL,
                    recommended_ivs TEXT,
                    recommended_level DOUBLE PRECISION,
                    acquisition_hint TEXT NOT NULL,
                    fast_move TEXT NOT NULL,
                    charged_moves JSONB NOT NULL,
                    has_legacy_move BOOLEAN NOT NULL,
                    legacy_moves JSONB NOT NULL,
                    alternative_moves JSONB NOT NULL,
                    types JSONB NOT NULL,
                    weaknesses JSONB NOT NULL,
                    weakness_count INTEGER NOT NULL,
                    resistances JSONB NOT NULL,
                    resistance_count INTEGER NOT NULL,
                    has_special_mechanic BOOLEAN NOT NULL,
                    special_mechanics JSONB,
                    top_win TEXT,
                    top_counter TEXT,
                    key_wins JSONB NOT NULL,
                    key_losses JSONB NOT NULL,
                    source_url TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            current_ids = [r["id"] for r in records]
            bronze_sql = f"""
                INSERT INTO bronze.{table} (
                    id, dex, species_id, rank, name, score, is_shadow,
                    recommended_ivs, recommended_level, base_species_id,
                    fast_move, charged_moves, legacy_moves, alternative_moves,
                    types, weaknesses, resistances, key_wins, key_losses,
                    special_mechanics, source_url, payload, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s::jsonb, %s::jsonb, %s::jsonb,
                    %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb,
                    %s::jsonb, %s, %s::jsonb, NOW()
                )
                ON CONFLICT (id) DO UPDATE SET
                    dex = EXCLUDED.dex,
                    species_id = EXCLUDED.species_id,
                    rank = EXCLUDED.rank,
                    name = EXCLUDED.name,
                    score = EXCLUDED.score,
                    is_shadow = EXCLUDED.is_shadow,
                    recommended_ivs = EXCLUDED.recommended_ivs,
                    recommended_level = EXCLUDED.recommended_level,
                    base_species_id = EXCLUDED.base_species_id,
                    fast_move = EXCLUDED.fast_move,
                    charged_moves = EXCLUDED.charged_moves,
                    legacy_moves = EXCLUDED.legacy_moves,
                    alternative_moves = EXCLUDED.alternative_moves,
                    types = EXCLUDED.types,
                    weaknesses = EXCLUDED.weaknesses,
                    resistances = EXCLUDED.resistances,
                    key_wins = EXCLUDED.key_wins,
                    key_losses = EXCLUDED.key_losses,
                    special_mechanics = EXCLUDED.special_mechanics,
                    source_url = EXCLUDED.source_url,
                    payload = EXCLUDED.payload,
                    updated_at = NOW();
            """
            silver_sql = f"""
                INSERT INTO silver.{table} (
                    id, dex, species_id, rank, name, score, is_shadow,
                    recommended_ivs, recommended_level, base_species_id,
                    fast_move, charged_moves, legacy_moves, alternative_moves,
                    types, weaknesses, resistances, key_wins, key_losses,
                    special_mechanics, source_url, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s::jsonb, %s::jsonb, %s::jsonb,
                    %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb,
                    %s::jsonb, %s, NOW()
                )
                ON CONFLICT (id) DO UPDATE SET
                    dex = EXCLUDED.dex,
                    species_id = EXCLUDED.species_id,
                    rank = EXCLUDED.rank,
                    name = EXCLUDED.name,
                    score = EXCLUDED.score,
                    is_shadow = EXCLUDED.is_shadow,
                    recommended_ivs = EXCLUDED.recommended_ivs,
                    recommended_level = EXCLUDED.recommended_level,
                    base_species_id = EXCLUDED.base_species_id,
                    fast_move = EXCLUDED.fast_move,
                    charged_moves = EXCLUDED.charged_moves,
                    legacy_moves = EXCLUDED.legacy_moves,
                    alternative_moves = EXCLUDED.alternative_moves,
                    types = EXCLUDED.types,
                    weaknesses = EXCLUDED.weaknesses,
                    resistances = EXCLUDED.resistances,
                    key_wins = EXCLUDED.key_wins,
                    key_losses = EXCLUDED.key_losses,
                    special_mechanics = EXCLUDED.special_mechanics,
                    source_url = EXCLUDED.source_url,
                    updated_at = NOW();
            """
            gold_sql = f"""
                INSERT INTO gold.{table} (
                    id, dex, species_id, rank, name, score, is_shadow,
                    recommended_ivs, recommended_level, acquisition_hint,
                    fast_move, charged_moves, has_legacy_move, legacy_moves, alternative_moves,
                    types, weaknesses, weakness_count, resistances, resistance_count,
                    has_special_mechanic, special_mechanics, top_win, top_counter,
                    key_wins, key_losses, source_url, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s::jsonb, %s, %s::jsonb, %s::jsonb,
                    %s::jsonb, %s::jsonb, %s, %s::jsonb, %s,
                    %s, %s::jsonb, %s, %s,
                    %s::jsonb, %s::jsonb, %s, NOW()
                )
                ON CONFLICT (id) DO UPDATE SET
                    dex = EXCLUDED.dex,
                    species_id = EXCLUDED.species_id,
                    rank = EXCLUDED.rank,
                    name = EXCLUDED.name,
                    score = EXCLUDED.score,
                    is_shadow = EXCLUDED.is_shadow,
                    recommended_ivs = EXCLUDED.recommended_ivs,
                    recommended_level = EXCLUDED.recommended_level,
                    acquisition_hint = EXCLUDED.acquisition_hint,
                    fast_move = EXCLUDED.fast_move,
                    charged_moves = EXCLUDED.charged_moves,
                    has_legacy_move = EXCLUDED.has_legacy_move,
                    legacy_moves = EXCLUDED.legacy_moves,
                    alternative_moves = EXCLUDED.alternative_moves,
                    types = EXCLUDED.types,
                    weaknesses = EXCLUDED.weaknesses,
                    weakness_count = EXCLUDED.weakness_count,
                    resistances = EXCLUDED.resistances,
                    resistance_count = EXCLUDED.resistance_count,
                    has_special_mechanic = EXCLUDED.has_special_mechanic,
                    special_mechanics = EXCLUDED.special_mechanics,
                    top_win = EXCLUDED.top_win,
                    top_counter = EXCLUDED.top_counter,
                    key_wins = EXCLUDED.key_wins,
                    key_losses = EXCLUDED.key_losses,
                    source_url = EXCLUDED.source_url,
                    updated_at = NOW();
            """
            for r in records:
                charged_j = json.dumps(r["charged_moves"], ensure_ascii=False)
                legacy_j = json.dumps(r["legacy_moves"], ensure_ascii=False)
                alt_j = json.dumps(r["alternative_moves"], ensure_ascii=False)
                types_j = json.dumps(r["types"], ensure_ascii=False)
                weak_j = json.dumps(r["weaknesses"], ensure_ascii=False)
                res_j = json.dumps(r["resistances"], ensure_ascii=False)
                wins_j = json.dumps(r["key_wins"], ensure_ascii=False)
                losses_j = json.dumps(r["key_losses"], ensure_ascii=False)
                mech_j = json.dumps(r["special_mechanics"], ensure_ascii=False)
                top_win = (
                    str(r["key_wins"][0].get("opponent"))
                    if r["key_wins"] and isinstance(r["key_wins"][0], dict)
                    else None
                )
                top_counter = (
                    str(r["key_losses"][0].get("opponent"))
                    if r["key_losses"] and isinstance(r["key_losses"][0], dict)
                    else None
                )
                cur.execute(
                    bronze_sql,
                    (
                        r["id"],
                        r["dex"],
                        r["species_id"],
                        r["rank"],
                        r["name"],
                        r["score"],
                        r["is_shadow"],
                        r["recommended_ivs"],
                        r["recommended_level"],
                        r["base_species_id"],
                        r["fast_move"],
                        charged_j,
                        legacy_j,
                        alt_j,
                        types_j,
                        weak_j,
                        res_j,
                        wins_j,
                        losses_j,
                        mech_j,
                        r["source_url"],
                        json.dumps(r, ensure_ascii=False),
                    ),
                )
                cur.execute(
                    silver_sql,
                    (
                        r["id"],
                        r["dex"],
                        r["species_id"],
                        r["rank"],
                        r["name"],
                        r["score"],
                        r["is_shadow"],
                        r["recommended_ivs"],
                        r["recommended_level"],
                        r["base_species_id"],
                        r["fast_move"],
                        charged_j,
                        legacy_j,
                        alt_j,
                        types_j,
                        weak_j,
                        res_j,
                        wins_j,
                        losses_j,
                        mech_j,
                        r["source_url"],
                    ),
                )
                cur.execute(
                    gold_sql,
                    (
                        r["id"],
                        r["dex"],
                        r["species_id"],
                        r["rank"],
                        r["name"],
                        r["score"],
                        r["is_shadow"],
                        r["recommended_ivs"],
                        r["recommended_level"],
                        _format_acquisition_hint(r),
                        r["fast_move"],
                        charged_j,
                        bool(r["legacy_moves"]),
                        legacy_j,
                        alt_j,
                        types_j,
                        weak_j,
                        len(r["weaknesses"]),
                        res_j,
                        len(r["resistances"]),
                        r["special_mechanics"] is not None,
                        mech_j,
                        top_win,
                        top_counter,
                        wins_j,
                        losses_j,
                        r["source_url"],
                    ),
                )
            cur.execute(f"DELETE FROM bronze.{table} WHERE NOT (id = ANY(%s));", (current_ids,))
            deleted = cur.rowcount
            cur.execute(f"DELETE FROM silver.{table} WHERE NOT (id = ANY(%s));", (current_ids,))
            cur.execute(f"DELETE FROM gold.{table} WHERE NOT (id = ANY(%s));", (current_ids,))
            return deleted
    finally:
        conn.close()


def run(
    *,
    dataset: str,
    ingest_date: str,
    league: str = DEFAULT_LEAGUE,
    limit: int = DEFAULT_LIMIT,
    runtime_url: str,
) -> dict[str, Any]:
    gamemaster = _fetch_json(GAMEMASTER_URL)
    deleted_rows = 0
    synced_table: str | None = None
    if dataset == "leagues":
        records = extract_leagues(gamemaster)
        filename = "leagues.json"
    elif dataset == "rankings":
        cup, cp = parse_league_id(league)
        raw_rankings = _fetch_json(rankings_url(cup, cp))
        records = extract_rankings(raw_rankings, gamemaster, league_id=league, limit=limit)
        filename = f"rankings_{cup}_{cp}.json"
        synced_table = f"bronze.{league_table_name(league)}"
    else:
        raise ValueError(f"unsupported dataset {dataset!r}; expected 'leagues' or 'rankings'")

    payload = json.dumps(records, ensure_ascii=False).encode("utf-8")
    client = HttpRuntimeClient(runtime_url)
    receipt = dataclasses.asdict(
        client.ingest(
            SOURCE_ID,
            dataset,
            [payload],
            ingest_date=ingest_date,
            content_type="application/json",
            filename=filename,
        )
    )
    if synced_table:
        deleted_rows = sync_league_table(league, records)
        receipt["league_table"] = synced_table
        receipt["silver_table"] = synced_table.replace("bronze.", "silver.", 1)
        receipt["gold_table"] = synced_table.replace("bronze.", "gold.", 1)
        receipt["league_deleted_rows"] = deleted_rows
    elif dataset == "leagues":
        counts = sync_leagues_medallion(records)
        receipt["silver_table"] = "silver.pvpoke__leagues"
        receipt["gold_table"] = "gold.pvpoke__leagues"
        receipt.update(counts)
    return receipt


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
    print(json.dumps(receipt, ensure_ascii=False))
    return 0
