"""Unit tests for the Calcy IV / user Pokemon CSV importer."""

from __future__ import annotations

from scrapagents.extractors.mis_pokemon import (
    normalize_move_id,
    normalize_species_id,
    parse_csv_rows,
    resolve_evolution_chain,
)

SAMPLE_GAMEMASTER = {
    "pokemon": [
        {
            "dex": 4,
            "speciesId": "charmander",
            "speciesName": "Charmander",
            "family": {"id": "FAMILY_CHARMANDER", "evolutions": ["charmeleon"]},
        },
        {
            "dex": 5,
            "speciesId": "charmeleon",
            "speciesName": "Charmeleon",
            "family": {"id": "FAMILY_CHARMANDER", "evolutions": ["charizard"]},
        },
        {
            "dex": 6,
            "speciesId": "charizard",
            "speciesName": "Charizard",
            "eliteMoves": ["WING_ATTACK", "BLAST_BURN"],
            "family": {"id": "FAMILY_CHARMANDER"},
        },
        {
            "dex": 195,
            "speciesId": "quagsire_shadow",
            "speciesName": "Quagsire (Shadow)",
            "eliteMoves": ["AQUA_TAIL"],
            "family": {"id": "FAMILY_WOOPER"},
        },
        {
            "dex": 38,
            "speciesId": "ninetales_alolan",
            "speciesName": "Ninetales (Alolan)",
            "eliteMoves": ["EMBER"],
            "family": {"id": "FAMILY_VULPIX"},
        },
    ]
}


def test_normalize_species_and_moves():
    by_id = {p["speciesId"]: p for p in SAMPLE_GAMEMASTER["pokemon"]}
    assert normalize_species_id("Quagsire", is_shadow=True, by_id=by_id) == "quagsire_shadow"
    assert normalize_species_id("Ninetales", form="Alola", by_id=by_id) == "ninetales_alolan"
    assert normalize_move_id("Blast Burn") == "BLAST_BURN"
    assert resolve_evolution_chain("charmander", by_id) == [
        "charmander",
        "charmeleon",
        "charizard",
    ]


def test_parse_calcy_iv_csv_detects_legacy_shadow_and_evolutions():
    csv_text = (
        "Name,Nr,CP,Level,Atk IV,Def IV,Sta IV,Shadow,Form,Fast move,Special move,Special move 2\n"
        "Charmander,4,532,19.5,0,15,13,0,,Ember,Flamethrower,\n"
        "Quagsire,195,1498,29,0,15,14,1,,Mud Shot,Aqua Tail,Mud Bomb\n"
        "Ninetales,38,1495,24.5,0,14,12,0,Alola,Powder Snow,Weather Ball,Dazzling Gleam\n"
    )
    rows = parse_csv_rows(csv_text, SAMPLE_GAMEMASTER)
    assert len(rows) == 3

    charmander, quag, a9 = rows
    assert charmander["species_id"] == "charmander"
    assert charmander["evolution_chain"] == ["charmander", "charmeleon", "charizard"]
    assert charmander["ivs"] == "0/15/13"

    assert quag["species_id"] == "quagsire_shadow"
    assert quag["is_shadow"] is True
    assert quag["legacy_moves"] == ["AQUA_TAIL"]
    assert quag["has_legacy_move"] is True

    assert a9["species_id"] == "ninetales_alolan"
    assert a9["charged_moves"] == ["WEATHER_BALL", "DAZZLING_GLEAM"]
