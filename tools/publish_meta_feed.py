#!/usr/bin/env python3
"""Build the fail-closed Pages feed from public provider snapshots."""

from __future__ import annotations

import argparse
import hashlib
import html.parser
import json
import pathlib
import re
import urllib.request
from datetime import datetime, timezone

POGO_RAIDS = "https://pokemon-go-api.github.io/pokemon-go-api/api/raidboss.json"
POKEBATTLER = "https://www2.pokebattler.com/raids/attackers/rankings"
PVP_REPO = "https://api.github.com/repos/pvpoke/pvpoke/commits/master"
PVP_RAW = "https://raw.githubusercontent.com/pvpoke/pvpoke/{commit}/src/data/rankings/all/overall/rankings-{cap}.json"
USER_AGENT = "pokemongo-companion-feed/1.0 (+https://github.com/Smiie-2/pokemongo-companion-feed)"
# Provider recommendations that the pinned bundled Game Master cannot represent at all. These
# variants remain explicitly unranked; any new unresolved move still aborts publication.
PINNED_GAME_DATA_MOVE_GAPS = {
    "DYNAMAX_CANNON",
    "GLAIVE_RUSH",
    "PLASMA_FISTS",
    "SNIPE_SHOT",
}


class PinnedSpeciesMovesetGap(RuntimeError):
    """A globally known provider move that is not legal for the mapped pinned form."""


def fetch(url: str, limit: int = 16 * 1024 * 1024) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/html"})
    with urllib.request.urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise RuntimeError(f"{url} returned HTTP {response.status}")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError(f"{url} exceeded {limit} bytes")
    return data


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower().replace("é", "e"))


class GameIndex:
    def __init__(self, path: pathlib.Path):
        root = json.loads(path.read_text())
        self.species = root["species"]
        self.moves = root["moves"]
        self.by_species_name: dict[str, list[dict]] = {}
        self.by_move_name: dict[str, dict] = {}
        self.by_move_id = {row["moveId"]: row for row in self.moves}
        for row in self.species:
            names = [row["name"], *row.get("aliases", [])]
            base_name = row["name"].split(" (", 1)[0]
            form = row.get("formId", "normal").lower()
            if form == "mega":
                names.append(f"Mega {base_name}")
            elif form.startswith("mega_"):
                names.append(f"Mega {base_name} {form.removeprefix('mega_').upper()}")
            elif form == "primal":
                names.append(f"Primal {base_name}")
            if row.get("formId") == "normal":
                names.append(row["speciesId"].replace("_", " "))
            for name in names:
                self.by_species_name.setdefault(normalized(name), []).append(row)
        for row in self.moves:
            self.by_move_name[normalized(row["name"].removesuffix(" Fast"))] = row
            self.by_move_name[normalized(row["name"])] = row

    def resolve_species(self, name: str) -> tuple[dict, str]:
        shadow = "shadow" in name.lower()
        cleaned = re.sub(r"\bshadow\b", "", name, flags=re.I).strip()
        candidates = list({
            (row["speciesId"], row["formId"]): row
            for row in self.by_species_name.get(normalized(cleaned), [])
        }.values())
        if not candidates:
            raise RuntimeError(f"Unresolved species: {name}")
        if len(candidates) > 1:
            exact = [row for row in candidates if normalized(row["name"]) == normalized(cleaned)]
            candidates = exact or [row for row in candidates if row["formId"] == "normal"]
        if len(candidates) != 1:
            raise RuntimeError(f"Ambiguous species: {name}")
        row = candidates[0]
        if shadow and not row.get("shadowAvailable", False):
            raise RuntimeError(f"Unsupported Shadow variant: {name}")
        return row, "SHADOW" if shadow else "STANDARD"

    def resolve_move(self, name_or_id: str) -> str:
        if name_or_id in self.by_move_id:
            return name_or_id
        provider_aliases = {
            # The pinned Game Master exposes Morpeko's two Aura Wheel states by numeric ids.
            "AURA_WHEEL_ELECTRIC": "406",
            "AURA_WHEEL_DARK": "407",
            "TECHNO_BLAST_DOUSE": "TECHNO_BLAST_WATER",
        }
        if name_or_id in provider_aliases and provider_aliases[name_or_id] in self.by_move_id:
            return provider_aliases[name_or_id]
        if name_or_id.startswith("HIDDEN_POWER_") and "HIDDEN_POWER_FAST" in self.by_move_id:
            return "HIDDEN_POWER_FAST"
        # PvPoke models Aegislash stance-change choices with a namespaced move id.
        # The suffix is the canonical move in the bundled Game Master.
        if name_or_id.startswith("AEGISLASH_CHARGE_"):
            canonical = name_or_id.removeprefix("AEGISLASH_CHARGE_")
            if canonical + "_FAST" in self.by_move_id:
                return canonical + "_FAST"
            if canonical in self.by_move_id:
                return canonical
        row = self.by_move_name.get(normalized(name_or_id))
        if not row:
            row = self.by_move_id.get(name_or_id.upper().replace(" ", "_"))
        if not row:
            raise RuntimeError(f"Unresolved move: {name_or_id}")
        return row["moveId"]


class TableParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_row = False
        self.in_cell = False
        self.cell: list[str] = []
        self.row: list[str] = []
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.in_row = True
            self.row = []
        elif self.in_row and tag in {"td", "th"}:
            self.in_cell = True
            self.cell = []
        elif self.in_cell and tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.cell.append(alt)

    def handle_data(self, data):
        if self.in_cell and data.strip():
            self.cell.append(data.strip())

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.in_cell:
            self.row.append(" ".join(self.cell))
            self.in_cell = False
        elif tag == "tr" and self.in_row:
            if self.row:
                self.rows.append(self.row)
            self.in_row = False


def pokebattler_rows(raw: bytes, game: GameIndex) -> list[dict]:
    parser = TableParser()
    parser.feed(raw.decode("utf-8"))
    output = []
    seen = set()
    for cells in parser.rows:
        if len(cells) < 6 or not cells[0].strip().isdigit():
            continue
        rank = int(cells[0])
        try:
            species, variant = game.resolve_species(cells[1])
        except RuntimeError:
            # Provider-only or unreleased forms cannot be represented by the bundled SpeciesKey.
            continue
        # The SSR table cell contains move names with type image alt text. Remove provider type labels.
        move_words = re.sub(r"POKEMON_TYPE_[A-Z_]+", " ", cells[2])
        known = sorted(
            ((name, row) for name, row in game.by_move_name.items() if name and name in normalized(move_words)),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        move_ids = []
        for _, move in known:
            if move["moveId"] not in move_ids:
                move_ids.append(move["moveId"])
            if len(move_ids) == 2:
                break
        if len(move_ids) != 2:
            if any(normalized(move_id) in normalized(move_words)
                   for move_id in PINNED_GAME_DATA_MOVE_GAPS):
                continue
            raise RuntimeError(f"Unresolved Pokebattler moves at rank {rank}: {cells[2]}")
        key = (species["speciesId"], species["formId"], variant)
        if key in seen:
            continue
        seen.add(key)
        charged = game.by_move_id[move_ids[1]]
        output.append({
            "speciesId": species["speciesId"], "formId": species["formId"], "variant": variant,
            "pve": {
                "rank": rank, "points": float(cells[-1].replace(",", "")),
                "estimator": float(cells[-2]), "fastMoveId": move_ids[0],
                "chargedMoveId": move_ids[1], "roleType": charged["type"],
            },
            "pvp": [],
        })
    # The server-rendered public table currently includes the first 25 movesets; after collapsing
    # duplicate movesets and provider-only unreleased forms, require at least ten mapped variants.
    if len(output) < 10:
        raise RuntimeError(f"Inadequate Pokebattler coverage: {len(output)} rows")
    return output


def recommended_moves(row: dict, game: GameIndex, species: dict) -> tuple[str, list[str]]:
    recommended = row.get("moveset")
    if not isinstance(recommended, list) or len(recommended) != 3:
        raise RuntimeError(f"Inadequate PvPoke moveset for {row.get('speciesName')}")
    fast_id = game.resolve_move(recommended[0])
    charged_ids = [game.resolve_move(move_id) for move_id in recommended[1:]]
    legal_fast = set(species.get("fastMoveIds", [])) | set(species.get("eliteFastMoveIds", []))
    legal_charged = set(species.get("chargedMoveIds", [])) | set(species.get("eliteChargedMoveIds", []))
    if fast_id not in legal_fast or any(move_id not in legal_charged for move_id in charged_ids):
        raise PinnedSpeciesMovesetGap(
            f"PvPoke moveset is not legal in pinned Game Master for {row.get('speciesName')}: "
            f"{fast_id}/{'/'.join(charged_ids)}"
        )
    return fast_id, charged_ids


def merge_pvp(variants: list[dict], raw_by_league: dict[str, bytes], game: GameIndex) -> None:
    indexed = {(row["speciesId"], row["formId"], row["variant"]): row for row in variants}
    for league, raw in raw_by_league.items():
        ranked = json.loads(raw)
        if len(ranked) < 100:
            raise RuntimeError(f"Inadequate PvPoke {league} coverage: {len(ranked)}")
        for rank, value in enumerate(ranked, 1):
            try:
                species, variant = game.resolve_species(value["speciesName"])
            except RuntimeError:
                continue
            if not species.get("fastMoveIds") or not species.get("chargedMoveIds"):
                continue
            key = (species["speciesId"], species["formId"], variant)
            target = indexed.get(key)
            if target is None:
                target = {
                    "speciesId": species["speciesId"], "formId": species["formId"],
                    "variant": variant, "pve": None, "pvp": [],
                }
                variants.append(target)
                indexed[key] = target
            try:
                fast, charged = recommended_moves(value, game, species)
            except PinnedSpeciesMovesetGap:
                # PvPoke can be newer than the pinned Game Master or recommend Return on a
                # purified build that the STANDARD/SHADOW feed key cannot represent.
                continue
            except RuntimeError as error:
                if any(f"Unresolved move: {move}" in str(error)
                       for move in PINNED_GAME_DATA_MOVE_GAPS):
                    continue
                raise
            existing = next((rating for rating in target["pvp"]
                             if rating["league"] == league), None)
            if existing is not None:
                # PvPoke can publish alternate moveset builds (for example speciesId suffix
                # "_b") under the same species/form. Its list is rank ordered, so retain the
                # highest-ranked build while still emitting exactly one league rating per key.
                if existing["rank"] >= rank:
                    raise RuntimeError(f"Non-monotonic duplicate {league} rating for {key}")
                continue
            target["pvp"].append({
                "league": league, "rank": rank, "score": float(value["score"]),
                "fastMoveId": fast, "chargedMoveIds": charged,
            })


def validate_variants(variants: list[dict]) -> None:
    keys: set[tuple[str, str, str]] = set()
    league_counts = {"GREAT": 0, "ULTRA": 0, "MASTER": 0}
    pve_count = 0
    for row in variants:
        key = (row["speciesId"], row["formId"], row["variant"])
        if key in keys:
            raise RuntimeError(f"Duplicate variant key: {'/'.join(key)}")
        keys.add(key)
        if row["pve"] is not None:
            pve_count += 1
        seen_leagues: set[str] = set()
        for rating in row["pvp"]:
            league = rating["league"]
            if league not in league_counts:
                raise RuntimeError(f"Unsupported PvP league: {league}")
            if league in seen_leagues:
                raise RuntimeError(f"Duplicate {league} rating for {'/'.join(key)}")
            seen_leagues.add(league)
            league_counts[league] += 1
    if pve_count < 10:
        raise RuntimeError(f"Inadequate mapped Pokebattler coverage: {pve_count} variants")
    for league, count in league_counts.items():
        if count < 100:
            raise RuntimeError(f"Inadequate mapped PvPoke {league} coverage: {count} variants")


def raid_rows(raw: bytes, game: GameIndex) -> list[dict]:
    root = json.loads(raw)
    source = root.get("currentList")
    if not isinstance(source, dict):
        raise RuntimeError("Current raid rotation is missing")
    tier_map = {
        "1": "ONE", "lvl1": "ONE", "3": "THREE", "lvl3": "THREE",
        "5": "FIVE", "lvl5": "FIVE", "ultra_beast": "FIVE",
        "mega": "MEGA", "mega_legendary": "MEGA_LEGENDARY", "mega legendary": "MEGA_LEGENDARY",
    }
    output, seen = [], set()

    def visit(value, inherited_tier=None):
        if isinstance(value, dict):
            tier = value.get("tier") or value.get("raid_level") or inherited_tier
            names = value.get("names") if isinstance(value.get("names"), dict) else {}
            name = value.get("name") or value.get("pokemon_name") or names.get("English") or value.get("id")
            if name and tier is not None:
                mapped = tier_map.get(str(tier).lower().replace("tier ", ""))
                if mapped:
                    try:
                        species, variant = game.resolve_species(str(name))
                    except RuntimeError:
                        return
                    if variant == "STANDARD" and not any(x in species["formId"].lower() for x in ("max", "gigantamax")):
                        key = (species["speciesId"], species["formId"], mapped)
                        if key not in seen:
                            seen.add(key)
                            output.append({
                                "speciesId": key[0], "formId": key[1], "tier": mapped,
                                "startsAt": value.get("startsAt"), "endsAt": value.get("endsAt"),
                            })
            for key, child in value.items():
                visit(child, tier if key not in {"tier", "raid_level"} else inherited_tier)
        elif isinstance(value, list):
            for child in value:
                visit(child, inherited_tier)

    for source_tier, entries in source.items():
        if source_tier.startswith("shadow") or source_tier.startswith("max"):
            continue
        visit(entries, source_tier)
    if not output:
        raise RuntimeError("No supported conventional raid bosses resolved")
    return output


def write_json(path: pathlib.Path, value: dict) -> bytes:
    data = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    path.write_bytes(data)
    return data


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--game-data", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    game = GameIndex(args.game_data)
    retrieved = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    raid_raw = fetch(POGO_RAIDS)
    pve_raw = fetch(POKEBATTLER)
    commit_raw = fetch(PVP_REPO)
    commit = json.loads(commit_raw)["sha"]
    pvp_raw = {
        "GREAT": fetch(PVP_RAW.format(commit=commit, cap=1500)),
        "ULTRA": fetch(PVP_RAW.format(commit=commit, cap=2500)),
        "MASTER": fetch(PVP_RAW.format(commit=commit, cap=10000)),
    }
    snapshot_id = f"{retrieved}-{commit[:12]}"
    variants = pokebattler_rows(pve_raw, game)
    merge_pvp(variants, pvp_raw, game)
    validate_variants(variants)
    raids = raid_rows(raid_raw, game)
    raid_doc = {
        "schemaVersion": 1, "snapshotId": snapshot_id, "generatedAt": retrieved,
        "source": {"sourceName": "Pokémon GO API", "sourceUrl": POGO_RAIDS,
                   "retrievedAt": retrieved, "sourceHash": digest(raid_raw)},
        "entries": raids,
    }
    meta_doc = {
        "schemaVersion": 1, "snapshotId": snapshot_id, "generatedAt": retrieved,
        "pveSource": {"sourceName": "Pokebattler", "sourceUrl": POKEBATTLER,
                      "retrievedAt": retrieved, "sourceHash": digest(pve_raw)},
        "pvpSource": {"sourceName": "PvPoke", "sourceUrl": f"https://github.com/pvpoke/pvpoke/tree/{commit}",
                      "retrievedAt": retrieved, "sourceHash": digest(b"".join(pvp_raw.values()))},
        "variants": sorted(variants, key=lambda row: (row["speciesId"], row["formId"], row["variant"])),
    }
    raid_bytes = write_json(args.output / "raid-bosses.json", raid_doc)
    meta_bytes = write_json(args.output / "meta-rankings.json", meta_doc)
    write_json(args.output / "manifest.json", {
        "schemaVersion": 1, "snapshotId": snapshot_id, "generatedAt": retrieved,
        "raidBosses": {"path": "raid-bosses.json", "sha256": digest(raid_bytes)},
        "metaRankings": {"path": "meta-rankings.json", "sha256": digest(meta_bytes)},
    })


if __name__ == "__main__":
    main()
