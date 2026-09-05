import copy
import sys
import unittest

sys.path.insert(0, "/home/smiie/workspace/pokemongo-companion-feed/tools")
import import_game_data as importer


BASELINE = {
    "manifest": {"attribution": "test"},
    "types": [],
    "species": [{
        "speciesId": "MEWTWO", "formId": "normal", "name": "Mewtwo",
        "aliases": ["MEWTWO_NORMAL"], "types": ["psychic"],
        "baseStats": {"attack": 300, "defense": 182, "stamina": 214},
        "buddyDistanceKm": 20, "familyId": "FAMILY_MEWTWO",
        "fastMoveIds": ["PSYCHO_CUT_FAST"], "chargedMoveIds": ["PSYSTRIKE"],
        "eliteFastMoveIds": ["COUNTER_FAST"], "eliteChargedMoveIds": ["482"],
        "evolutions": [], "shadowAvailable": True, "megaAvailable": True,
    }],
    "moves": [
        {"moveId": "PSYCHO_CUT_FAST", "name": "Psycho Cut Fast"},
        {"moveId": "PSYSTRIKE", "name": "Psystrike"},
        {"moveId": "COUNTER_FAST", "name": "Counter Fast"},
        {"moveId": "482", "name": "482"},
    ],
}


def record(template_id, key, value):
    return {"templateId": template_id, "data": {key: value}}


MEWTWO = {
    "pokemonId": "MEWTWO", "form": "MEWTWO_NORMAL", "type": "POKEMON_TYPE_PSYCHIC",
    "quickMoves": ["PSYCHO_CUT_FAST"], "cinematicMoves": ["PSYSTRIKE"],
    "eliteQuickMove": ["COUNTER_FAST"], "eliteCinematicMove": [482],
    "tempEvoOverrides": [
        {"tempEvoId": "TEMP_EVOLUTION_MEGA_X", "stats": {
            "baseAttack": 399, "baseDefense": 215, "baseStamina": 228,
        }, "typeOverride1": "POKEMON_TYPE_PSYCHIC", "typeOverride2": "POKEMON_TYPE_FIGHTING"},
        {"tempEvoId": "TEMP_EVOLUTION_MEGA_Y", "stats": {
            "baseAttack": 413, "baseDefense": 223, "baseStamina": 228,
        }, "typeOverride1": "POKEMON_TYPE_PSYCHIC"},
        {"camera": {"cylinderHeightM": 2.0}},
    ],
}


class ImportGameDataTest(unittest.TestCase):
    def test_refresh_names_numeric_moves_and_materializes_megas(self):
        records = [
            record("V0150_POKEMON_MEWTWO_NORMAL", "pokemonSettings", MEWTWO),
            record("V0482_MOVE_DYNAMAX_CANNON", "moveSettings", {"movementId": 482}),
            record("V0593_MOVE_DIVE", "moveSettings", {
                "movementId": 593, "pokemonType": "POKEMON_TYPE_WATER", "power": 70,
                "energyDelta": -33, "durationMs": 3300,
            }),
            record("COMBAT_V0593_MOVE_DIVE", "combatMove", {
                "uniqueId": 593, "type": "POKEMON_TYPE_WATER", "power": 50, "energyDelta": -40,
            }),
        ]

        result = importer.refresh_data(copy.deepcopy(BASELINE), records, "a" * 40,
                                       "https://example.invalid/latest.json", "hash")

        moves = {row["moveId"]: row for row in result["moves"]}
        self.assertEqual("Dynamax Cannon", moves["482"]["name"])
        self.assertEqual("Dive", moves["593"]["name"])
        self.assertEqual(50, moves["593"]["pvp"]["power"])
        forms = {(row["speciesId"], row["formId"]): row for row in result["species"]}
        self.assertIn(("MEWTWO", "mega_x"), forms)
        self.assertIn(("MEWTWO", "mega_y"), forms)
        self.assertEqual(["psychic", "fighting"], forms[("MEWTWO", "mega_x")]["types"])
        self.assertEqual(399, forms[("MEWTWO", "mega_x")]["baseStats"]["attack"])
        self.assertIn("Mega Mewtwo X", forms[("MEWTWO", "mega_x")]["aliases"])
        self.assertFalse(forms[("MEWTWO", "mega_x")]["shadowAvailable"])

    def test_provider_aliases_cover_explicit_forms(self):
        data = copy.deepcopy(BASELINE)
        data["species"].append({
            **copy.deepcopy(data["species"][0]), "speciesId": "KYUREM", "formId": "white",
            "aliases": ["KYUREM_WHITE"],
        })
        importer.add_aliases(data)
        white = next(row for row in data["species"] if row["speciesId"] == "KYUREM")
        self.assertIn("White Kyurem", white["aliases"])

    def test_validation_rejects_missing_species_move(self):
        data = copy.deepcopy(BASELINE)
        data["species"][0]["fastMoveIds"] = ["MISSING"]
        with self.assertRaisesRegex(RuntimeError, "Missing move"):
            importer.validate_data(data)


if __name__ == "__main__":
    unittest.main()
