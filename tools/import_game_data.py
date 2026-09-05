#!/usr/bin/env python3
"""Refresh the pinned normalized Game Master from a commit-pinned PokeMiners input.

The public feed consumes a compact schema rather than PokeMiners' flat template
array. This tool deliberately preserves the schema's stable IDs while repairing
normalization details that provider feeds rely on: readable names for numeric
move IDs, provider-facing form aliases, and complete temporary mega forms.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import pathlib
import re
import urllib.request
from datetime import datetime, timezone

UPSTREAM_REPOSITORY = "https://github.com/PokeMiners/game_masters"
IMPORTER_VERSION = "3.0.0"
MAX_UPSTREAM_BYTES = 32 * 1024 * 1024


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def fetch_upstream(commit: str) -> tuple[bytes, str]:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("--upstream-commit must be a lowercase 40-character Git SHA")
    url = f"https://raw.githubusercontent.com/PokeMiners/game_masters/{commit}/latest/latest.json"
    request = urllib.request.Request(url, headers={"User-Agent": "pokemongo-companion-feed/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        if response.status != 200:
            raise RuntimeError(f"{url} returned HTTP {response.status}")
        raw = response.read(MAX_UPSTREAM_BYTES + 1)
    if len(raw) > MAX_UPSTREAM_BYTES:
        raise RuntimeError(f"{url} exceeded {MAX_UPSTREAM_BYTES} bytes")
    return raw, url


def title_from_identifier(value: str) -> str:
    return " ".join(piece.capitalize() for piece in value.split("_"))


def type_name(value: str | None) -> str | None:
    if not value:
        return None
    return value.removeprefix("POKEMON_TYPE_").lower()


def pokemon_form_id(settings: dict) -> str:
    species_id = settings["pokemonId"]
    form = settings.get("form")
    if not form:
        return "normal"
    return form.removeprefix(species_id + "_").lower()


def provider_alias(species_id: str, form_id: str) -> str | None:
    base = title_from_identifier(species_id)
    if form_id == "normal":
        return base
    if form_id == "mega":
        return f"Mega {base}"
    if form_id.startswith("mega_"):
        return f"Mega {base} {form_id.removeprefix('mega_').upper()}"
    return f"{form_id.replace('_', ' ').title()} {base}"


def move_name_from_template(template_id: str, settings: dict) -> str:
    marker = "_MOVE_"
    if marker not in template_id:
        raise RuntimeError(f"Cannot derive move name from template {template_id}")
    suffix = template_id.split(marker, 1)[1]
    if not suffix:
        raise RuntimeError(f"Cannot derive move name from template {template_id}")
    return title_from_identifier(suffix)


def upstream_indexes(records: list[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    pokemon: dict[str, dict] = {}
    moves: dict[str, dict] = {}
    combat: dict[str, dict] = {}
    for record in records:
        data = record.get("data", {})
        settings = data.get("pokemonSettings")
        if isinstance(settings, dict) and settings.get("pokemonId"):
            key = f"{settings['pokemonId']}/{pokemon_form_id(settings)}"
            # Explicit normal-form records are preferred over duplicate generic records.
            existing = pokemon.get(key)
            if existing is None or (settings.get("form") and not existing.get("form")):
                pokemon[key] = settings
        settings = data.get("moveSettings")
        if isinstance(settings, dict) and "movementId" in settings and "_MOVE_" in record["templateId"]:
            moves[str(settings["movementId"])] = {
                "settings": settings, "name": move_name_from_template(record["templateId"], settings),
            }
        settings = data.get("combatMove")
        if isinstance(settings, dict) and "uniqueId" in settings:
            combat[str(settings["uniqueId"])] = settings
    for move_id, row in moves.items():
        row["combat"] = combat.get(move_id, {})
    return pokemon, moves


def normalized_move(move_id: str, source: dict) -> dict:
    settings = source["settings"]
    combat = source["combat"]
    return {
        "moveId": move_id,
        "name": source["name"],
        "type": type_name(settings.get("pokemonType") or combat.get("type")),
        "availability": [],
        "pve": {
            "power": settings.get("power", 0), "energyDelta": settings.get("energyDelta", 0),
            "durationMs": settings.get("durationMs", 0),
            "damageWindowStartMs": settings.get("damageWindowStartMs", 0),
            "damageWindowEndMs": settings.get("damageWindowEndMs", 0),
        },
        "pvp": {"power": combat.get("power", 0), "energyDelta": combat.get("energyDelta", 0), "durationMs": 0},
    }


def normalized_content_hash(data: dict) -> str:
    payload = copy.deepcopy(data)
    payload["manifest"].pop("contentHash", None)
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode())


def add_aliases(data: dict) -> None:
    for row in data["species"]:
        alias = provider_alias(row["speciesId"], row["formId"])
        if alias and alias not in row["aliases"]:
            row["aliases"].append(alias)


def materialize_temp_megas(data: dict, pokemon: dict[str, dict]) -> None:
    existing = {(row["speciesId"], row["formId"]) for row in data["species"]}
    for key, settings in pokemon.items():
        if pokemon_form_id(settings) != "normal":
            continue
        base_key = (settings["pokemonId"], "normal")
        base = next((row for row in data["species"]
                     if (row["speciesId"], row["formId"]) == base_key), None)
        if base is None:
            continue
        for override in settings.get("tempEvoOverrides", []):
            temp_id = override.get("tempEvoId", "")
            if not temp_id.startswith("TEMP_EVOLUTION_MEGA_") or "stats" not in override:
                continue
            suffix = temp_id.removeprefix("TEMP_EVOLUTION_").lower()
            form_id = suffix
            key = (settings["pokemonId"], form_id)
            if key in existing:
                continue
            stats = override["stats"]
            if not all(name in stats for name in ("baseAttack", "baseDefense", "baseStamina")):
                raise RuntimeError(f"Incomplete temporary evolution stats: {temp_id}")
            row = copy.deepcopy(base)
            row["formId"] = form_id
            row["name"] = f"{title_from_identifier(settings['pokemonId'])} ({title_from_identifier(suffix)})"
            row["aliases"] = [f"{settings['pokemonId']}_{suffix}", provider_alias(*key)]
            row["baseStats"] = {
                "attack": stats["baseAttack"], "defense": stats["baseDefense"],
                "stamina": stats["baseStamina"],
            }
            row["types"] = [item for item in (
                type_name(override.get("typeOverride1", settings.get("type"))),
                type_name(override.get("typeOverride2", settings.get("type2"))),
            ) if item]
            row["shadowAvailable"] = False
            row["megaAvailable"] = True
            data["species"].append(row)
            existing.add(key)


def refresh_data(baseline: dict, records: list[dict], commit: str, source_url: str, source_hash: str) -> dict:
    data = copy.deepcopy(baseline)
    pokemon, move_names = upstream_indexes(records)
    known_move_ids = {row["moveId"] for row in data["moves"]}
    for row in data["moves"]:
        source = move_names.get(row["moveId"])
        if source:
            row["name"] = source["name"]
    data["moves"].extend(
        normalized_move(move_id, source)
        for move_id, source in move_names.items() if move_id not in known_move_ids
    )
    add_aliases(data)
    materialize_temp_megas(data, pokemon)
    data["species"].sort(key=lambda row: (row["speciesId"], row["formId"]))
    data["moves"].sort(key=lambda row: row["moveId"])
    manifest = data["manifest"]
    manifest.update({
        "upstreamRepository": UPSTREAM_REPOSITORY,
        "upstreamCommit": commit,
        "retrievalDate": datetime.now(timezone.utc).date().isoformat(),
        "importerVersion": IMPORTER_VERSION,
        "sourceUrl": source_url,
        "sourceHash": source_hash,
    })
    manifest["contentHash"] = normalized_content_hash(data)
    return data


def validate_data(data: dict) -> None:
    species_keys = [(row["speciesId"], row["formId"]) for row in data["species"]]
    if len(species_keys) != len(set(species_keys)):
        raise RuntimeError("Duplicate species/form key")
    move_ids = {row["moveId"] for row in data["moves"]}
    if len(move_ids) != len(data["moves"]):
        raise RuntimeError("Duplicate move ID")
    for row in data["species"]:
        for move_id in (*row.get("fastMoveIds", []), *row.get("chargedMoveIds", []),
                        *row.get("eliteFastMoveIds", []), *row.get("eliteChargedMoveIds", [])):
            if move_id not in move_ids:
                raise RuntimeError(f"Missing move {move_id} for {row['speciesId']}/{row['formId']}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--upstream-commit", required=True)
    parser.add_argument("--baseline", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    parser.add_argument("--provenance", type=pathlib.Path, required=True)
    parser.add_argument("--input", type=pathlib.Path, help="Local commit-pinned upstream JSON; avoids a network fetch")
    args = parser.parse_args()
    source_url = f"https://raw.githubusercontent.com/PokeMiners/game_masters/{args.upstream_commit}/latest/latest.json"
    if args.input:
        raw = args.input.read_bytes()
    else:
        raw, source_url = fetch_upstream(args.upstream_commit)
    records = json.loads(raw)
    if not isinstance(records, list):
        raise RuntimeError("Upstream Game Master must be a JSON array")
    data = refresh_data(json.loads(args.baseline.read_text()), records, args.upstream_commit,
                        source_url, sha256(raw))
    validate_data(data)
    serialized = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    args.output.write_text(serialized)
    args.provenance.write_text(json.dumps({
        "upstreamRepository": UPSTREAM_REPOSITORY,
        "upstreamCommit": args.upstream_commit,
        "retrievalDate": data["manifest"]["retrievalDate"],
        "sourceUrl": source_url,
        "sourceHash": sha256(raw),
        "importer": "tools/import_game_data.py",
        "importerVersion": IMPORTER_VERSION,
        "normalizedDataHash": data["manifest"]["contentHash"],
        "bundledFileHash": sha256(serialized.encode()),
        "attribution": data["manifest"].get("attribution"),
    }, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
