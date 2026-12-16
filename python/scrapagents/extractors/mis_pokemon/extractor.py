"""Deterministic user-collection CSV importer (Calcy IV or generic CSV).

Reads ``data/usuario/mis_pokemon.csv``, enriches each Pokemon against PvPoke
``gamemaster.json`` (species_id, shadow flag, legacy_moves, evolution chain),
archives raw bytes in RustFS S3 Landing, atomically syncs ``bronze.mis_pokemon``
-> ``silver.mis_pokemon`` -> ``gold.mis_pokemon``, and refreshes cross-league
matching views in schema ``productos``.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import hashlib
import io
import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Any

from scrapagents.extractors.source_001.extractor import GAMEMASTER_URL, USER_AGENT
from scrapagents.runtime_client import HttpRuntimeClient

SOURCE_ID = "mis_pokemon"
DATASET = "inventory"
DEFAULT_CSV_PATH = "/opt/scrapagents/data/usuario/mis_pokemon.csv"
DEFAULT_CSV_DIR = "/opt/scrapagents/data/usuario"

_FORM_ALIASES = {
    "alola": "alolan",
    "alolan": "alolan",
    "galar": "galarian",
    "galarian": "galarian",
    "hisui": "hisuian",
    "hisuian": "hisuian",
    "paldea": "paldean",
    "paldean": "paldean",
}
_STRIP_NAME_SUFFIXES = ("_encubierta", "_disguised", "_forma_normal", "_normal")
_SAFE_TABLE_RE = re.compile(r"^pvpoke__[a-z0-9_]+__[0-9]+$")

# Official numeric move IDs from Calcy IV ("Fast move (ID)" / "Special move (ID)") -> PvPoke moveId.
CALCY_MOVE_ID_MAP: dict[str, str] = {
    "0": "WRAP",
    "1": "HYPER_BEAM",
    "3": "SLUDGE",
    "7": "FLAMETHROWER",
    "11": "EARTHQUAKE",
    "12": "STONE_EDGE",
    "13": "ICE_PUNCH",
    "15": "DISCHARGE",
    "17": "DRILL_PECK",
    "18": "ICE_BEAM",
    "19": "BLIZZARD",
    "22": "DRILL_RUN",
    "25": "BUG_BUZZ",
    "27": "NIGHT_SLASH",
    "28": "BUBBLE_BEAM",
    "31": "AQUA_JET",
    "32": "AQUA_TAIL",
    "33": "SEED_BOMB",
    "34": "PSYSHOCK",
    "36": "ROCK_TOMB",
    "37": "ROCK_SLIDE",
    "39": "SHADOW_SNEAK",
    "41": "OMINOUS_WIND",
    "42": "SHADOW_BALL",
    "46": "THUNDER_PUNCH",
    "47": "THUNDER",
    "48": "THUNDERBOLT",
    "49": "TWISTER",
    "50": "DRAGON_PULSE",
    "51": "DRAGON_CLAW",
    "52": "DISARMING_VOICE",
    "55": "MOONBLAST",
    "56": "PLAY_ROUGH",
    "59": "SLUDGE_WAVE",
    "62": "BULLDOZE",
    "63": "MUD_BOMB",
    "65": "X_SCISSOR",
    "66": "FLAME_CHARGE",
    "69": "BRINE",
    "70": "WATER_PULSE",
    "71": "SCALD",
    "75": "ICY_WIND",
    "77": "FIRE_PUNCH",
    "80": "POWER_WHIP",
    "84": "SWIFT",
    "87": "HYPER_FANG",
    "88": "BODY_SLAM",
    "95": "FURY_CUTTER",
    "96": "BUG_BITE",
    "98": "SUCKER_PUNCH",
    "99": "DRAGON_BREATH",
    "100": "THUNDER_SHOCK",
    "101": "SPARK",
    "102": "LOW_KICK",
    "104": "EMBER",
    "105": "WING_ATTACK",
    "106": "PECK",
    "108": "SHADOW_CLAW",
    "111": "MUD_SHOT",
    "114": "QUICK_ATTACK",
    "119": "POISON_JAB",
    "120": "ACID",
    "125": "WATER_GUN",
    "130": "CONFUSION",
    "131": "POISON_STING",
    "132": "BUBBLE",
    "138": "COUNTER",
    "139": "POWDER_SNOW",
    "140": "CLOSE_COMBAT",
    "141": "DYNAMIC_PUNCH",
    "145": "VOLT_SWITCH",
    "150": "AIR_SLASH",
    "151": "BRAVE_BIRD",
    "152": "SKY_ATTACK",
    "153": "SAND_TOMB",
    "158": "ASTONISH",
    "159": "HEX",
    "161": "IRON_TAIL",
    "165": "OVERHEAT",
    "166": "BULLET_SEED",
    "167": "GRASS_KNOT",
    "168": "ENERGY_BALL",
    "174": "CRUNCH",
    "175": "FOUL_PLAY",
    "178": "WATERFALL",
    "179": "SURF",
    "187": "WEATHER_BALL_WATER",
    "188": "WEATHER_BALL_ICE",
    "190": "WEATHER_BALL_ROCK",
    "191": "FRENZY_PLANT",
    "193": "BLAST_BURN",
    "194": "HYDRO_CANNON",
    "196": "METEOR_MASH",
    "197": "SKULL_BASH",
    "198": "ACID_SPRAY",
    "199": "EARTH_POWER",
    "205": "SUPER_POWER",
    "233": "CHARM",
    "240": "ICE_FANG",
    "244": "AURA_SPHERE",
    "254": "FLY",
    "259": "INCINERATE",
    "263": "FAIRY_WIND",
    "267": "ICICLE_SPEAR",
    "277": "ROLLOUT",
    "279": "BRUTAL_SWING",
    "292": "MYSTICAL_FIRE",
    "293": "LIQUIDATION",
    "294": "LEAFAGE",
    "297": "WATER_SHURIKEN",
    "301": "TRAILBLAZE",
    "312": "PSYWAVE",
    "313": "METAL_SOUND",
    "319": "SPARKLING_ARIA",
    "322": "RAGE_FIST",
    "326": "TORCH_SONG",
    "342": "GIGATON_HAMMER",
    "345": "SWIFT",
}


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", value.strip().lower())
    return cleaned.strip("_")


def normalize_move_id(raw: str) -> str:
    """Normalize a human move name (e.g. ``Blast Burn``) to PvPoke ID (``BLAST_BURN``)."""
    return _slug(raw).upper()


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw or "").strip().lower()
    return text in {"1", "true", "yes", "si", "sí", "shadow", "oscuro", "x"}


def _parse_int(raw: Any, default: int = 0) -> int:
    text = str(raw or "").strip()
    if not text or text == "-":
        return default
    return int(round(float(text.replace(",", "."))))


def _parse_float(raw: Any, default: float | None = None) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return default
    return float(text.replace(",", "."))


def normalize_species_id(
    name: str,
    *,
    form: str = "",
    is_shadow: bool = False,
    by_id: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Resolve human species + form + shadow into PvPoke ``speciesId``."""
    base = _slug(name)
    for prefix in ("shadow_", "oscuro_"):
        if base.startswith(prefix):
            base = base.removeprefix(prefix)
            is_shadow = True
    for suffix in ("_shadow", "_oscuro"):
        if base.endswith(suffix):
            base = base.removesuffix(suffix)
            is_shadow = True
    for strip_suf in _STRIP_NAME_SUFFIXES:
        if base.endswith(strip_suf):
            base = base.removesuffix(strip_suf)

    form_slug = _slug(form)
    if form_slug.isdigit():
        form_slug = ""
    form_slug = _FORM_ALIASES.get(form_slug, form_slug)

    candidates: list[str] = []
    if form_slug and form_slug not in {"normal", "standard", "none"}:
        if is_shadow:
            candidates.append(f"{base}_{form_slug}_shadow")
        candidates.append(f"{base}_{form_slug}")
    for region_raw, region_norm in _FORM_ALIASES.items():
        if base.endswith(f"_{region_raw}"):
            stem = base.removesuffix(f"_{region_raw}")
            if is_shadow:
                candidates.append(f"{stem}_{region_norm}_shadow")
            candidates.append(f"{stem}_{region_norm}")
    if is_shadow:
        candidates.append(f"{base}_shadow")
    candidates.append(base)

    if by_id:
        for cand in candidates:
            if cand in by_id:
                return cand
    return candidates[0]


def resolve_evolution_chain(
    species_id: str,
    by_id: dict[str, dict[str, Any]],
) -> list[str]:
    """Return ``[species_id, ...future_evolutions]`` from ``gamemaster.json``."""
    chain: list[str] = []
    queue = [species_id]
    seen: set[str] = set()
    while queue:
        cur = queue.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        chain.append(cur)
        entry = by_id.get(cur) or {}
        for evo in (entry.get("family") or {}).get("evolutions") or []:
            evo_id = str(evo)
            if cur.endswith("_shadow") and f"{evo_id}_shadow" in by_id:
                evo_id = f"{evo_id}_shadow"
            if evo_id not in seen:
                queue.append(evo_id)
    return chain


def _pick(row: dict[str, str], *keys: str) -> str:
    lower_map = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for key in keys:
        if key.lower() in lower_map and lower_map[key.lower()]:
            return lower_map[key.lower()]
    return ""


def parse_csv_rows(
    csv_text: str,
    gamemaster: dict[str, Any],
) -> list[dict[str, Any]]:
    """Parse Calcy IV or generic CSV rows and enrich with ``gamemaster.json``."""
    by_id: dict[str, dict[str, Any]] = {
        str(p["speciesId"]): p for p in gamemaster.get("pokemon") or [] if p.get("speciesId")
    }
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    records: list[dict[str, Any]] = []
    seen_ids: dict[str, int] = {}

    for row in reader:
        name = _pick(row, "Name", "Pokemon", "species", "species_id", "Nombre")
        if not name:
            continue
        form = _pick(row, "Form", "Forma")
        shadow_form = _pick(row, "ShadowForm")
        shadow_raw = _pick(row, "Shadow", "is_shadow", "Oscuro")
        # In Calcy IV exports: ShadowForm == "2" is Shadow, "1" is Normal.
        is_shadow = (
            shadow_form == "2"
            or _parse_bool(shadow_raw)
            or "(shadow)" in name.lower()
            or " oscuro" in name.lower()
        )
        species_id = normalize_species_id(name, form=form, is_shadow=is_shadow, by_id=by_id)
        if species_id.endswith("_shadow"):
            is_shadow = True

        meta = by_id.get(species_id) or {}
        dex_str = _pick(row, "Nr", "Dex", "Pokedex", "dex_number")
        dex = int(meta["dex"]) if meta.get("dex") is not None else (_parse_int(dex_str) or None)

        iv_atk = _parse_int(_pick(row, "Atk IV", "ØATT IV", "iv_atk", "atk", "Attack"))
        iv_def = _parse_int(_pick(row, "Def IV", "ØDEF IV", "iv_def", "def", "Defense"))
        iv_sta = _parse_int(_pick(row, "Sta IV", "ØHP IV", "iv_sta", "sta", "HP", "Stamina"))
        level = _parse_float(_pick(row, "Level", "level", "lv", "Nivel"))
        cp = _parse_int(_pick(row, "CP", "cp"))

        fast_id = _pick(row, "Fast move (ID)")
        fast_raw = _pick(row, "Fast move", "fast_move", "Quick move", "Ataque rapido")
        if fast_id in CALCY_MOVE_ID_MAP:
            fast_move = CALCY_MOVE_ID_MAP[fast_id]
        else:
            fast_move = normalize_move_id(fast_raw) if fast_raw and fast_raw != "-" else ""

        charged_raw = _pick(row, "charged_moves", "Ataques cargados")
        if charged_raw and ("|" in charged_raw or ";" in charged_raw or "," in charged_raw):
            parts = [p.strip() for p in re.split(r"[|;,]", charged_raw) if p.strip()]
            charged_moves = [normalize_move_id(p) for p in parts]
        else:
            charged_moves = []
            for m_col, id_col in (
                (
                    ("Special move", "charged_move_1", "Charge move 1", "Cargado 1"),
                    "Special move (ID)",
                ),
                (
                    ("Special move 2", "charged_move_2", "Charge move 2", "Cargado 2"),
                    "Special move 2 (ID)",
                ),
            ):
                mid = _pick(row, id_col)
                mname = _pick(row, *m_col)
                if mid in CALCY_MOVE_ID_MAP:
                    charged_moves.append(CALCY_MOVE_ID_MAP[mid])
                elif mname and mname != "-":
                    charged_moves.append(normalize_move_id(mname))

        elite = set(meta.get("eliteMoves") or [])
        all_moves = ([fast_move] if fast_move else []) + charged_moves
        legacy_moves = [m for m in all_moves if m in elite]
        evolutions = resolve_evolution_chain(species_id, by_id)

        explicit_id = _pick(row, "user_pokemon_id", "id")
        if explicit_id:
            uid = explicit_id
        else:
            sig = (
                f"{species_id}|{int(is_shadow)}|{iv_atk}/{iv_def}/{iv_sta}|"
                f"{level}|{cp}|{fast_move}|{'+'.join(charged_moves)}"
            )
            uid = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
            count = seen_ids.get(uid, 0) + 1
            seen_ids[uid] = count
            if count > 1:
                uid = f"{uid}_{count}"

        records.append(
            {
                "user_pokemon_id": uid,
                "dex": dex,
                "species_id": species_id,
                "name": str(meta.get("speciesName") or name),
                "is_shadow": is_shadow,
                "iv_atk": iv_atk,
                "iv_def": iv_def,
                "iv_sta": iv_sta,
                "ivs": f"{iv_atk}/{iv_def}/{iv_sta}",
                "level": level,
                "cp": cp,
                "fast_move": fast_move,
                "charged_moves": charged_moves,
                "legacy_moves": legacy_moves,
                "has_legacy_move": bool(legacy_moves),
                "family_id": str((meta.get("family") or {}).get("id") or ""),
                "evolution_chain": evolutions,
            }
        )
    return records


def _pg_dsn() -> str:
    if url := os.environ.get("DATABASE_URL"):
        return url
    host = os.environ.get("POSTGRES_HOST", "postgres")
    port = os.environ.get("POSTGRES_PORT", "5432")
    db = os.environ.get("POSTGRES_DB", "scrapagents")
    user = os.environ.get("POSTGRES_USER", "scrapagents")
    password = os.environ.get("POSTGRES_PASSWORD", "change-me-local-only")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


def sync_inventory_and_products(
    records: list[dict[str, Any]],
    dsn: str | None = None,
) -> dict[str, Any]:
    """Sync ``bronze/silver/gold.mis_pokemon`` and refresh ``productos`` matching views."""
    import psycopg2  # noqa: PLC0415

    conn = psycopg2.connect(dsn or _pg_dsn())
    try:
        with conn, conn.cursor() as cur:
            for schema in ("bronze", "silver", "gold", "productos"):
                cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema};")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bronze.mis_pokemon (
                    user_pokemon_id TEXT PRIMARY KEY,
                    dex INTEGER,
                    species_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    is_shadow BOOLEAN NOT NULL,
                    iv_atk INTEGER NOT NULL,
                    iv_def INTEGER NOT NULL,
                    iv_sta INTEGER NOT NULL,
                    level DOUBLE PRECISION,
                    cp INTEGER NOT NULL,
                    fast_move TEXT NOT NULL,
                    charged_moves JSONB NOT NULL,
                    legacy_moves JSONB NOT NULL,
                    family_id TEXT,
                    evolution_chain JSONB NOT NULL,
                    payload JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS silver.mis_pokemon (
                    user_pokemon_id TEXT PRIMARY KEY,
                    dex INTEGER,
                    species_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    is_shadow BOOLEAN NOT NULL,
                    iv_atk INTEGER NOT NULL,
                    iv_def INTEGER NOT NULL,
                    iv_sta INTEGER NOT NULL,
                    ivs TEXT NOT NULL,
                    level DOUBLE PRECISION,
                    cp INTEGER NOT NULL,
                    fast_move TEXT NOT NULL,
                    charged_moves JSONB NOT NULL,
                    legacy_moves JSONB NOT NULL,
                    family_id TEXT,
                    evolution_chain JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS gold.mis_pokemon (
                    user_pokemon_id TEXT PRIMARY KEY,
                    dex INTEGER,
                    species_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    is_shadow BOOLEAN NOT NULL,
                    ivs TEXT NOT NULL,
                    level DOUBLE PRECISION,
                    cp INTEGER NOT NULL,
                    fast_move TEXT NOT NULL,
                    charged_moves JSONB NOT NULL,
                    has_legacy_move BOOLEAN NOT NULL,
                    legacy_moves JSONB NOT NULL,
                    family_id TEXT,
                    evolution_chain JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )

            ids = [r["user_pokemon_id"] for r in records]
            for r in records:
                charged_j = json.dumps(r["charged_moves"], ensure_ascii=False)
                legacy_j = json.dumps(r["legacy_moves"], ensure_ascii=False)
                evo_j = json.dumps(r["evolution_chain"], ensure_ascii=False)
                payload_j = json.dumps(r, ensure_ascii=False)

                cur.execute(
                    """
                    INSERT INTO bronze.mis_pokemon (
                        user_pokemon_id, dex, species_id, name, is_shadow,
                        iv_atk, iv_def, iv_sta, level, cp,
                        fast_move, charged_moves, legacy_moves, family_id,
                        evolution_chain, payload, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s::jsonb, %s::jsonb, %s,
                        %s::jsonb, %s::jsonb, NOW()
                    )
                    ON CONFLICT (user_pokemon_id) DO UPDATE SET
                        dex = EXCLUDED.dex, species_id = EXCLUDED.species_id,
                        name = EXCLUDED.name, is_shadow = EXCLUDED.is_shadow,
                        iv_atk = EXCLUDED.iv_atk, iv_def = EXCLUDED.iv_def,
                        iv_sta = EXCLUDED.iv_sta, level = EXCLUDED.level,
                        cp = EXCLUDED.cp, fast_move = EXCLUDED.fast_move,
                        charged_moves = EXCLUDED.charged_moves,
                        legacy_moves = EXCLUDED.legacy_moves,
                        family_id = EXCLUDED.family_id,
                        evolution_chain = EXCLUDED.evolution_chain,
                        payload = EXCLUDED.payload, updated_at = NOW();
                    """,
                    (
                        r["user_pokemon_id"],
                        r["dex"],
                        r["species_id"],
                        r["name"],
                        r["is_shadow"],
                        r["iv_atk"],
                        r["iv_def"],
                        r["iv_sta"],
                        r["level"],
                        r["cp"],
                        r["fast_move"],
                        charged_j,
                        legacy_j,
                        r["family_id"],
                        evo_j,
                        payload_j,
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO silver.mis_pokemon (
                        user_pokemon_id, dex, species_id, name, is_shadow,
                        iv_atk, iv_def, iv_sta, ivs, level, cp,
                        fast_move, charged_moves, legacy_moves, family_id,
                        evolution_chain, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s,
                        %s, %s::jsonb, %s::jsonb, %s,
                        %s::jsonb, NOW()
                    )
                    ON CONFLICT (user_pokemon_id) DO UPDATE SET
                        dex = EXCLUDED.dex, species_id = EXCLUDED.species_id,
                        name = EXCLUDED.name, is_shadow = EXCLUDED.is_shadow,
                        iv_atk = EXCLUDED.iv_atk, iv_def = EXCLUDED.iv_def,
                        iv_sta = EXCLUDED.iv_sta, ivs = EXCLUDED.ivs,
                        level = EXCLUDED.level, cp = EXCLUDED.cp,
                        fast_move = EXCLUDED.fast_move,
                        charged_moves = EXCLUDED.charged_moves,
                        legacy_moves = EXCLUDED.legacy_moves,
                        family_id = EXCLUDED.family_id,
                        evolution_chain = EXCLUDED.evolution_chain, updated_at = NOW();
                    """,
                    (
                        r["user_pokemon_id"],
                        r["dex"],
                        r["species_id"],
                        r["name"],
                        r["is_shadow"],
                        r["iv_atk"],
                        r["iv_def"],
                        r["iv_sta"],
                        r["ivs"],
                        r["level"],
                        r["cp"],
                        r["fast_move"],
                        charged_j,
                        legacy_j,
                        r["family_id"],
                        evo_j,
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO gold.mis_pokemon (
                        user_pokemon_id, dex, species_id, name, is_shadow,
                        ivs, level, cp, fast_move, charged_moves,
                        has_legacy_move, legacy_moves, family_id,
                        evolution_chain, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s::jsonb,
                        %s, %s::jsonb, %s, %s::jsonb, NOW()
                    )
                    ON CONFLICT (user_pokemon_id) DO UPDATE SET
                        dex = EXCLUDED.dex, species_id = EXCLUDED.species_id,
                        name = EXCLUDED.name, is_shadow = EXCLUDED.is_shadow,
                        ivs = EXCLUDED.ivs, level = EXCLUDED.level,
                        cp = EXCLUDED.cp, fast_move = EXCLUDED.fast_move,
                        charged_moves = EXCLUDED.charged_moves,
                        has_legacy_move = EXCLUDED.has_legacy_move,
                        legacy_moves = EXCLUDED.legacy_moves,
                        family_id = EXCLUDED.family_id,
                        evolution_chain = EXCLUDED.evolution_chain, updated_at = NOW();
                    """,
                    (
                        r["user_pokemon_id"],
                        r["dex"],
                        r["species_id"],
                        r["name"],
                        r["is_shadow"],
                        r["ivs"],
                        r["level"],
                        r["cp"],
                        r["fast_move"],
                        charged_j,
                        r["has_legacy_move"],
                        legacy_j,
                        r["family_id"],
                        evo_j,
                    ),
                )

            deleted = 0
            for layer in ("bronze", "silver", "gold"):
                if ids:
                    cur.execute(
                        f"DELETE FROM {layer}.mis_pokemon WHERE NOT (user_pokemon_id = ANY(%s));",
                        (ids,),
                    )
                else:
                    cur.execute(f"DELETE FROM {layer}.mis_pokemon;")
                if layer == "bronze":
                    deleted = cur.rowcount

            # Refresh cross-league views in `productos` for every synced gold.pvpoke__* table.
            cur.execute(
                """
                SELECT tablename FROM pg_tables
                WHERE schemaname = 'gold' AND tablename LIKE 'pvpoke\\_\\_%\\_\\_%'
                ORDER BY tablename;
                """
            )
            league_tables = [row[0] for row in cur.fetchall() if _SAFE_TABLE_RE.match(row[0])]
            product_views: list[str] = []
            for tbl in league_tables:
                view_name = f"cruce_{tbl.removeprefix('pvpoke__')}"
                cur.execute(
                    f"""
                    CREATE OR REPLACE VIEW productos.{view_name} AS
                    SELECT
                        g.rank,
                        g.id,
                        g.species_id,
                        g.name,
                        g.score,
                        g.is_shadow,
                        g.types,
                        g.recommended_ivs,
                        g.recommended_level,
                        g.acquisition_hint,
                        g.fast_move AS meta_fast_move,
                        g.charged_moves AS meta_charged_moves,
                        g.legacy_moves AS meta_legacy_moves,
                        g.alternative_moves,
                        g.weaknesses,
                        g.resistances,
                        g.special_mechanics,
                        m.user_pokemon_id,
                        m.species_id AS owned_species_id,
                        m.ivs AS owned_ivs,
                        m.level AS owned_level,
                        m.cp AS owned_cp,
                        m.fast_move AS owned_fast_move,
                        m.charged_moves AS owned_charged_moves,
                        m.legacy_moves AS owned_legacy_moves,
                        CASE
                            WHEN m.user_pokemon_id IS NULL THEN 'FALTA_CONSEGUIR'
                            WHEN m.species_id <> g.species_id THEN 'EVOLUCIONAR'
                            WHEN g.has_legacy_move AND NOT (m.legacy_moves @> g.legacy_moves)
                                THEN 'CAMBIAR_ATAQUES'
                            ELSE 'LISTO_PARA_USAR'
                        END AS estado
                    FROM gold.{tbl} g
                    LEFT JOIN LATERAL (
                        SELECT *
                        FROM gold.mis_pokemon mp
                        WHERE mp.evolution_chain ? g.species_id
                        ORDER BY
                            (mp.species_id = g.species_id) DESC,
                            (NOT g.has_legacy_move OR mp.legacy_moves @> g.legacy_moves) DESC,
                            mp.cp DESC
                        LIMIT 1
                    ) m ON TRUE
                    ORDER BY g.rank;
                    """
                )
                product_views.append(f"productos.{view_name}")

            return {
                "rows_synced": len(records),
                "deleted_rows": deleted,
                "product_views": product_views,
            }
    finally:
        conn.close()


def _fetch_gamemaster(timeout: float = 30.0) -> dict[str, Any]:
    req = urllib.request.Request(GAMEMASTER_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _resolve_csv_files(csv_path: str) -> list[Path]:
    """Return CSV files oldest -> newest (latest defines box, older backfill moves)."""
    folder = Path(DEFAULT_CSV_DIR)
    explicit = Path(csv_path)
    if csv_path != DEFAULT_CSV_PATH and explicit.is_file():
        return [explicit]
    if folder.is_dir():
        csvs = sorted(folder.glob("*.csv"), key=lambda p: p.stat().st_mtime)
        if csvs:
            return csvs
    if explicit.is_file():
        return [explicit]
    raise FileNotFoundError(
        f"CSV not found at {csv_path}. Export your Calcy IV CSV into data/usuario/"
    )


def merge_missing_moves(
    latest_rows: list[dict[str, Any]],
    older_batches: list[list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Backfill empty fast/charged moves in ``latest_rows`` from older CSV exports."""
    index: dict[tuple[str, bool, int], dict[str, Any]] = {}
    for batch in older_batches:
        for row in batch:
            key = (row["species_id"], bool(row["is_shadow"]), int(row["cp"]))
            prev = index.get(key)
            if prev is None or (row["fast_move"] and row["charged_moves"]):
                index[key] = row

    for row in latest_rows:
        if row["fast_move"] and row["charged_moves"]:
            continue
        key = (row["species_id"], bool(row["is_shadow"]), int(row["cp"]))
        donor = index.get(key)
        if not donor:
            continue
        if not row["fast_move"] and donor["fast_move"]:
            row["fast_move"] = donor["fast_move"]
        if not row["charged_moves"] and donor["charged_moves"]:
            row["charged_moves"] = list(donor["charged_moves"])
        if donor.get("legacy_moves"):
            merged_legacy = list(dict.fromkeys([*row["legacy_moves"], *donor["legacy_moves"]]))
            row["legacy_moves"] = merged_legacy
            row["has_legacy_move"] = bool(merged_legacy)
    return latest_rows


def run(*, csv_path: str, ingest_date: str, runtime_url: str) -> dict[str, Any]:
    files = _resolve_csv_files(csv_path)
    gamemaster = _fetch_gamemaster()
    parsed_batches = [parse_csv_rows(p.read_text(encoding="utf-8-sig"), gamemaster) for p in files]
    records = merge_missing_moves(parsed_batches[-1], parsed_batches[:-1])
    path = files[-1]

    payload = json.dumps(records, ensure_ascii=False).encode("utf-8")
    client = HttpRuntimeClient(runtime_url)
    receipt = dataclasses.asdict(
        client.ingest(
            SOURCE_ID,
            DATASET,
            [payload],
            ingest_date=ingest_date,
            content_type="application/json",
            filename=path.name,
        )
    )
    receipt.update(sync_inventory_and_products(records))
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="User-owned Pokemon CSV importer")
    parser.add_argument("--csv-path", default=os.environ.get("USER_POKEMON_CSV", DEFAULT_CSV_PATH))
    parser.add_argument("--ingest-date", required=True)
    parser.add_argument(
        "--runtime-url", default=os.environ.get("RUNTIME_URL", "http://127.0.0.1:8088")
    )
    args = parser.parse_args(argv)
    receipt = run(
        csv_path=args.csv_path,
        ingest_date=args.ingest_date,
        runtime_url=args.runtime_url,
    )
    print(json.dumps(receipt, ensure_ascii=False))
    return 0
