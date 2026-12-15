"""Unit tests for the deterministic PvPoke extractor (source_001)."""

from __future__ import annotations

import pytest
from scrapagents.extractors.source_001.extractor import (
    compute_optimal_iv_level,
    compute_type_matchups,
    extract_leagues,
    extract_rankings,
    league_table_name,
    make_pokedex_id,
    parse_league_id,
    resolve_base_species,
)

SAMPLE_GAMEMASTER = {
    "formats": [
        {"title": "Holiday Cup", "cup": "holiday", "cp": 1500, "rules": ["1500 CP max"]},
        {"title": "Hidden Cup", "cup": "hidden", "cp": 1500, "hideRankings": True},
        {"title": "Custom Cup", "cup": "custom", "cp": 1500},
    ],
    "pokemon": [
        {
            "dex": 4,
            "speciesId": "charmander",
            "speciesName": "Charmander",
            "types": ["fire"],
            "family": {},
        },
        {
            "dex": 5,
            "speciesId": "charmeleon",
            "speciesName": "Charmeleon",
            "types": ["fire"],
            "family": {"parent": "charmander"},
        },
        {
            "dex": 6,
            "speciesId": "charizard",
            "speciesName": "Charizard",
            "types": ["fire", "flying"],
            "defaultIVs": {"cp1500": [19, 5, 14, 15]},
            "eliteMoves": ["BLAST_BURN", "WING_ATTACK"],
            "family": {"parent": "charmeleon"},
        },
        {
            "dex": 778,
            "speciesId": "mimikyu",
            "speciesName": "Mimikyu",
            "types": ["ghost", "fairy"],
            "defaultIVs": {"cp1500": [25, 4, 14, 15]},
            "formChange": {"trigger": "charged_move_damage", "effect": "protect"},
        },
    ],
}


def test_parse_league_id():
    assert parse_league_id("all__1500") == ("all", 1500)
    assert parse_league_id("holiday__1500") == ("holiday", 1500)
    with pytest.raises(ValueError):
        parse_league_id("invalid")


def test_extract_leagues_includes_open_and_active_cups():
    leagues = extract_leagues(SAMPLE_GAMEMASTER)
    ids = [r["league_id"] for r in leagues]
    assert ids[:3] == ["all__1500", "all__2500", "all__10000"]
    assert "holiday__1500" in ids
    assert "hidden__1500" not in ids
    assert "custom__1500" not in ids


def test_type_matchups_for_charizard_and_mimikyu():
    weak, res = compute_type_matchups(["fire", "flying"])
    assert "rock" in weak and "water" in weak and "electric" in weak
    assert "grass" in res and "ground" in res and "fire" in res

    m_weak, m_res = compute_type_matchups(["ghost", "fairy"])
    assert "ghost" in m_weak and "steel" in m_weak
    assert "normal" in m_res and "fighting" in m_res and "dragon" in m_res


def test_resolve_base_species_chain():
    by_id = {p["speciesId"]: p for p in SAMPLE_GAMEMASTER["pokemon"]}
    assert resolve_base_species("charizard", by_id) == "charmander"
    assert resolve_base_species("mimikyu", by_id) == "mimikyu"


def test_extract_rankings_enriches_legacy_alternatives_and_special_mechanics():
    rankings = [
        {
            "speciesId": "charizard",
            "speciesName": "Charizard",
            "score": 88.5,
            "moveset": ["WING_ATTACK", "BLAST_BURN", "DRAGON_CLAW"],
            "moves": {
                "fastMoves": [{"moveId": "FIRE_SPIN", "uses": 100}],
                "chargedMoves": [
                    {"moveId": "BLAST_BURN", "uses": 90},
                    {"moveId": "OVERHEAT", "uses": 40},
                ],
            },
            "matchups": [{"opponent": "venusaur", "rating": 700}],
            "counters": [{"opponent": "lanturn", "rating": 250}],
        },
        {
            "speciesId": "mimikyu",
            "speciesName": "Mimikyu",
            "score": 90.0,
            "moveset": ["SHADOW_CLAW", "PLAY_ROUGH", "SHADOW_SNEAK"],
            "moves": {"fastMoves": [], "chargedMoves": []},
        },
    ]
    rows = extract_rankings(rankings, SAMPLE_GAMEMASTER, league_id="all__1500", limit=10)
    assert len(rows) == 2
    zard = rows[0]
    assert zard["id"] == "0006"
    assert zard["dex"] == 6
    assert zard["species_id"] == "charizard"
    assert zard["rank"] == 1
    assert zard["base_species_id"] == "charmander"
    assert zard["recommended_ivs"] == "5/14/15"
    assert zard["recommended_level"] == 19.0
    assert zard["legacy_moves"] == ["WING_ATTACK", "BLAST_BURN"]
    assert "FIRE_SPIN" in zard["alternative_moves"]
    assert "OVERHEAT" in zard["alternative_moves"]

    mimi = rows[1]
    assert mimi["id"] == "0778"
    assert mimi["species_id"] == "mimikyu"
    assert mimi["special_mechanics"]["effect"] == "protect"


def test_pokedex_id_and_league_table_name():
    assert make_pokedex_id(660, "diggersby") == "0660"
    assert make_pokedex_id(195, "quagsire_shadow") == "0195_shadow"
    assert make_pokedex_id(38, "ninetales_alolan_shadow") == "0038_alolan_shadow"
    assert league_table_name("all__1500") == "pvpoke__all__1500"
    assert league_table_name("mountain__1500") == "pvpoke__mountain__1500"


def test_florges_optimal_great_league_level_is_17_5():
    ivs, level = compute_optimal_iv_level({"atk": 212, "def": 244, "hp": 186}, 1500)
    assert ivs is not None
    assert level == 17.5


def test_extract_rankings_caps_at_200():
    many = [{"speciesId": "mimikyu", "moveset": ["SHADOW_CLAW", "PLAY_ROUGH"]} for _ in range(250)]
    rows = extract_rankings(many, SAMPLE_GAMEMASTER, league_id="all__1500", limit=500)
    assert len(rows) == 200
