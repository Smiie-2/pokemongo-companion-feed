import json
import unittest

import publish_meta_feed as feed


class FakeGame:
    def resolve_species(self, name):
        species_id = "TEST" if name in {"test", "test_b"} else name.upper()
        return {
            "speciesId": species_id,
            "formId": "normal",
            "fastMoveIds": ["FAST"],
            "chargedMoveIds": ["CHARGED_ONE", "CHARGED_TWO"],
        }, "STANDARD"

    def resolve_move(self, move_id):
        if move_id == "UNKNOWN":
            raise RuntimeError("Unresolved move: UNKNOWN")
        if move_id in feed.PINNED_GAME_DATA_MOVE_GAPS:
            raise RuntimeError(f"Unresolved move: {move_id}")
        return move_id


def pvp_row(species_id, charged="CHARGED_ONE"):
    return {
        "speciesId": species_id,
        "speciesName": species_id,
        "score": 90,
        "moveset": ["FAST", charged, "CHARGED_TWO"],
        "moves": {
            "fastMoves": [{"moveId": "FAST", "uses": 2}],
            "chargedMoves": [
                {"moveId": charged, "uses": 2},
                {"moveId": "CHARGED_TWO", "uses": 1},
            ],
        },
    }


def rankings(*first_rows):
    rows = list(first_rows)
    rows.extend(pvp_row(f"filler_{index}") for index in range(100 - len(rows)))
    return json.dumps(rows).encode()


class PublishMetaFeedTest(unittest.TestCase):
    def test_pvpoke_alternate_build_keeps_highest_ranked_variant(self):
        variants = []
        raw = rankings(pvp_row("test"), pvp_row("test_b"))

        feed.merge_pvp(variants, {"GREAT": raw}, FakeGame())

        test_variants = [row for row in variants if row["speciesId"] == "TEST"]
        self.assertEqual(1, len(test_variants))
        self.assertEqual(1, test_variants[0]["pvp"][0]["rank"])

    def test_explicit_provider_moveset_wins_over_aggregate_usage_counts(self):
        variants = []
        row = pvp_row("test")
        row["moves"]["chargedMoves"].insert(0, {"moveId": "UNKNOWN", "uses": 999999})

        feed.merge_pvp(variants, {"GREAT": rankings(row)}, FakeGame())

        self.assertEqual(
            ["CHARGED_ONE", "CHARGED_TWO"],
            variants[0]["pvp"][0]["chargedMoveIds"],
        )

    def test_known_pinned_game_data_gap_is_explicitly_unranked(self):
        variants = []
        gap = next(iter(feed.PINNED_GAME_DATA_MOVE_GAPS))
        raw = rankings(pvp_row("test", gap))

        feed.merge_pvp(variants, {"GREAT": raw}, FakeGame())

        self.assertEqual([], variants[0]["pvp"])

    def test_unknown_move_aborts_normalization(self):
        with self.assertRaisesRegex(RuntimeError, "Unresolved move: UNKNOWN"):
            feed.merge_pvp([], {"GREAT": rankings(pvp_row("test", "UNKNOWN"))},
                           FakeGame())

    def test_moveset_not_legal_for_pinned_form_is_explicitly_unranked(self):
        variants = []
        raw = rankings(pvp_row("test", "LEGAL_GLOBAL_BUT_NOT_SPECIES"))

        feed.merge_pvp(variants, {"GREAT": raw}, FakeGame())

        self.assertEqual([], variants[0]["pvp"])

    def test_final_validation_rejects_duplicate_variant_key(self):
        row = {
            "speciesId": "TEST",
            "formId": "normal",
            "variant": "STANDARD",
            "pve": None,
            "pvp": [],
        }
        with self.assertRaisesRegex(RuntimeError, "Duplicate variant key"):
            feed.validate_variants([row, dict(row)])

    def test_final_validation_accepts_required_mapped_coverage(self):
        variants = []
        for index in range(100):
            variants.append({
                "speciesId": f"TEST_{index}",
                "formId": "normal",
                "variant": "STANDARD",
                "pve": {} if index < 10 else None,
                "pvp": [
                    {"league": league}
                    for league in ("GREAT", "ULTRA", "MASTER")
                ],
            })

        feed.validate_variants(variants)


if __name__ == "__main__":
    unittest.main()
