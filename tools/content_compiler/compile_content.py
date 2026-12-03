#!/usr/bin/env python3
"""Validate editable JSONC/Tiled inputs and emit deterministic C metadata."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path


GENERATED_RESOURCE_PREFIX = "@generated/"
WORLD_PIXEL_SCALE_NUMERATOR = 3
WORLD_PIXEL_SCALE_DENOMINATOR = 2
BACKGROUND_CHUNK_TILES_X = 8
BACKGROUND_CHUNK_TILES_Y = 6
CHARACTER_SHEET_WIDTHS = (256, 512, 1024)
SCENERY_REPEAT_CHUNK_TILES = 8
RUNTIME_ATLAS_SIZE = 1024
RUNTIME_ATLAS_PADDING = 1
RUNTIME_ATLAS_WIDTH_STEP = 16
RUNTIME_ATLAS_PAGE_PENALTY = 16 * 1024

# Platform menus use stable semantic roles, but their English source strings
# remain editable game data in the manifest.
UI_TEXT_ROLES = (
    "NEW_GAME", "LOAD_GAME", "LANGUAGE", "SELECT_LANGUAGE", "GAME_PAUSED",
    "CONTINUE", "SAVE_GAME", "BACK_TO_TITLE", "NO_MEMORY_CARD",
    "FOREIGN_CARD", "EMPTY_SLOT", "CORRUPT_SAVE", "INCOMPATIBLE_SAVE",
    "SAVE_FAILED", "GAME_SAVED", "ERROR", "EMPTY", "INCOMPATIBLE", "DAY",
    "SLOT", "ENTER_NAME", "KEYBOARD_SPACE", "KEYBOARD_DELETE", "KEYBOARD_BEGIN", "ACHIEVEMENTS",
)

UI_ICON_ROLES = (
    "BUTTON_A", "BUTTON_B", "BUTTON_X", "BUTTON_Y", "BUTTON_L", "BUTTON_R", "BUTTON_START",
    "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT", "DPAD_UP_LEFT", "DPAD_UP_RIGHT",
    "DPAD_DOWN_LEFT", "DPAD_DOWN_RIGHT",
)


class ContentError(Exception):
    pass


def strip_jsonc(source: str) -> str:
    """Remove line/block comments without touching comment-like string content."""
    output: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(source):
        char = source[index]
        next_char = source[index + 1] if index + 1 < len(source) else ""
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
        elif char == '"':
            output.append(char)
            in_string = True
            index += 1
        elif char == "/" and next_char == "/":
            index += 2
            while index < len(source) and source[index] not in "\r\n":
                index += 1
        elif char == "/" and next_char == "*":
            index += 2
            closed = False
            while index < len(source):
                if source[index] == "*" and index + 1 < len(source) and source[index + 1] == "/":
                    index += 2
                    closed = True
                    break
                if source[index] in "\r\n":
                    output.append(source[index])
                index += 1
            if not closed:
                raise ContentError("unterminated block comment")
        else:
            output.append(char)
            index += 1
    return "".join(output)


def load_jsonc(path: Path) -> object:
    try:
        return json.loads(strip_jsonc(path.read_text(encoding="utf-8")))
    except OSError as error:
        raise ContentError(f"{path}: cannot read file: {error}") from error
    except json.JSONDecodeError as error:
        raise ContentError(f"{path}:{error.lineno}:{error.colno}: {error.msg}") from error


def load_po(path: Path) -> dict[str, str]:
    """Read singular, non-fuzzy translations from one gettext catalog."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ContentError(f"{path}: cannot read catalog: {error}") from error

    translations: dict[str, str] = {}
    msgid: list[str] = []
    msgstr: list[str] = []
    field: list[str] | None = None
    fuzzy = False
    plural = False

    def quoted(value: str, line_number: int) -> str:
        """Decode one PO quoted fragment with JSON-compatible escapes."""
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as error:
            raise ContentError(
                f"{path}:{line_number}: malformed PO string: {error.msg}") from error
        if not isinstance(decoded, str):
            raise ContentError(f"{path}:{line_number}: PO fragment must be a string")
        return decoded

    def finish() -> None:
        """Commit the current entry unless gettext marks it unusable."""
        nonlocal msgid, msgstr, field, fuzzy, plural
        source = "".join(msgid)
        translated = "".join(msgstr)
        if source and translated and not fuzzy and not plural:
            previous = translations.get(source)
            if previous is not None and previous != translated:
                raise ContentError(f"{path}: conflicting translations for {source!r}")
            translations[source] = translated
        msgid = []
        msgstr = []
        field = None
        fuzzy = False
        plural = False

    for line_number, line in enumerate(lines, 1):
        if not line:
            finish()
        elif line.startswith("#~"):
            continue
        elif line.startswith("#"):
            if line.startswith("#,") and "fuzzy" in {
                    flag.strip() for flag in line[2:].split(",")}:
                fuzzy = True
        elif line.startswith("msgid "):
            if msgid or msgstr:
                finish()
            msgid = [quoted(line[6:].strip(), line_number)]
            field = msgid
        elif line.startswith("msgid_plural "):
            plural = True
            field = None
        elif line.startswith("msgstr "):
            msgstr = [quoted(line[7:].strip(), line_number)]
            field = msgstr
        elif line.startswith("msgstr["):
            plural = True
            field = None
        elif line.startswith("msgctxt "):
            # The imported catalogs have no contexts. Refuse them explicitly
            # rather than silently merging distinct gettext entries.
            context = quoted(line[8:].strip(), line_number)
            if context:
                raise ContentError(f"{path}:{line_number}: msgctxt is not supported")
            field = None
        elif line.startswith('"'):
            if field is None:
                if not plural:
                    raise ContentError(
                        f"{path}:{line_number}: PO continuation has no field")
            else:
                field.append(quoted(line, line_number))
        else:
            raise ContentError(f"{path}:{line_number}: unsupported PO syntax")
    finish()
    return translations


def normalize_gettext_whitespace(text: str) -> str:
    """Collapse legacy source wrapping for a fallback gettext lookup key."""
    return " ".join(text.split())


def collect_languages(manifest: dict[str, object], game_root: Path
                      ) -> list[dict[str, object]]:
    """Validate language metadata and load optional gettext catalogs."""
    definitions = expect(manifest.get("languages"), list, "manifest languages")
    if not definitions:
        raise ContentError("manifest languages must contain English")
    languages: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, raw in enumerate(definitions):
        raw = expect(raw, dict, f"manifest languages[{index}]")
        language_id = identifier(raw.get("id"), f"manifest languages[{index}] id")
        if language_id in seen:
            raise ContentError(f"manifest languages contains duplicate {language_id!r}")
        seen.add(language_id)
        name = expect(raw.get("name"), str, f"manifest language {language_id} name")
        if not name:
            raise ContentError(f"manifest language {language_id} name cannot be empty")
        catalog_name = raw.get("catalog")
        if index == 0:
            if language_id != "en" or catalog_name is not None:
                raise ContentError(
                    "the first manifest language must be builtin English without a catalog")
            catalog: dict[str, str] = {}
        else:
            catalog_path = relative_input(
                game_root, catalog_name, f"manifest language {language_id} catalog")
            if catalog_path.suffix != ".po":
                raise ContentError(
                    f"manifest language {language_id} catalog must be a .po file")
            catalog = load_po(catalog_path)
        languages.append({
            "id": language_id,
            "name": name,
            "catalog": catalog,
            "matched": 0,
            "fallback": 0,
        })
    return languages


def collect_translation_substitutions(
    manifest: dict[str, object]
) -> tuple[dict[str, str], dict[str, int]]:
    """Validate generic gettext variables and slash-separated variants."""
    raw_variables = expect(manifest.get("translation_variables", {}), dict,
                           "manifest translation_variables")
    variables: dict[str, str] = {}
    for token, value in raw_variables.items():
        if not isinstance(token, str) or not re.fullmatch(r"\$[A-Za-z][A-Za-z0-9_]*", token):
            raise ContentError(
                f"manifest translation variable {token!r} must look like '$name'")
        value = expect(value, str, f"manifest translation variable {token}")
        if not value:
            raise ContentError(f"manifest translation variable {token} cannot be empty")
        variables[token] = value

    raw_variants = expect(manifest.get("translation_variants", {}), dict,
                          "manifest translation_variants")
    variants: dict[str, int] = {}
    for token, value in raw_variants.items():
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", token):
            raise ContentError(
                f"manifest translation variant {token!r} must be an identifier")
        variants[token] = integer(value, f"manifest translation variant {token}")
        if variants[token] < 0:
            raise ContentError(
                f"manifest translation variant {token} cannot be negative")
    return variables, variants


def collect_ui_texts(manifest: dict[str, object]) -> dict[str, str]:
    """Validate the game-authored source text for every platform UI role."""
    raw = expect(manifest.get("ui_text"), dict, "manifest ui_text")
    expected = {role.lower() for role in UI_TEXT_ROLES}
    unknown = set(raw) - expected
    missing = expected - set(raw)
    if unknown:
        raise ContentError(
            "manifest ui_text has unsupported roles: " + ", ".join(sorted(unknown)))
    if missing:
        raise ContentError(
            "manifest ui_text is missing roles: " + ", ".join(sorted(missing)))
    result: dict[str, str] = {}
    for role in UI_TEXT_ROLES:
        key = role.lower()
        value = expect(raw[key], str, f"manifest ui_text {key}")
        if not value:
            raise ContentError(f"manifest ui_text {key} cannot be empty")
        result[role] = value
    return result


def expect(value: object, expected: type, description: str) -> object:
    if not isinstance(value, expected):
        raise ContentError(f"{description} must be a {expected.__name__}")
    return value


def identifier(value: object, description: str) -> str:
    value = expect(value, str, description)
    if not re.fullmatch(r"[a-z][a-z0-9_]*", value):
        raise ContentError(f"{description} must be lower-case snake case, got {value!r}")
    return value


def rgb_color(value: object, description: str) -> int:
    """Parse author-facing #RRGGBB into Vircon32's opaque ABGR word order."""
    value = expect(value, str, description)
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        raise ContentError(f"{description} must use #RRGGBB notation, got {value!r}")
    red = int(value[1:3], 16)
    green = int(value[3:5], 16)
    blue = int(value[5:7], 16)
    return 0xFF000000 | (blue << 16) | (green << 8) | red


def relative_input(root: Path, raw_path: object, category: str) -> Path:
    relative = expect(raw_path, str, f"manifest {category} entry")
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise ContentError(f"manifest {category} entry leaves gamedata: {relative!r}") from error
    if not candidate.is_file():
        raise ContentError(f"manifest {category} input is missing: {relative}")
    return candidate


def image_scale(raw_value: object, description: str) -> tuple[float, float]:
    """Validate an optional two-axis image scale, which defaults to native size."""
    if raw_value is None:
        return 1.0, 1.0
    values = expect(raw_value, list, f"{description} scale")
    if len(values) != 2:
        raise ContentError(f"{description} scale must be [x, y]")
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
               for value in values):
        raise ContentError(f"{description} scale factors must be numbers")
    scale_x, scale_y = float(values[0]), float(values[1])
    if scale_x <= 0.0 or scale_y <= 0.0:
        raise ContentError(f"{description} scale factors must be positive")
    return scale_x, scale_y


def manifest_frame(game_root: Path, raw_frame: object,
                   description: str, optional: bool = False) -> dict[str, object] | None:
    """Load one manifest image or atlas rectangle into runtime frame metadata."""
    if raw_frame is None and optional:
        return None
    if isinstance(raw_frame, str):
        source = raw_frame
        source_rect = None
        offset_x = offset_y = 0
        scale_x = scale_y = 1.0
    else:
        frame = expect(raw_frame, dict, f"manifest {description}")
        source = frame.get("source")
        source_rect = frame.get("rect")
        offset_x = integer(frame.get("x", 0), f"manifest {description} x")
        offset_y = integer(frame.get("y", 0), f"manifest {description} y")
        scale_x, scale_y = image_scale(frame.get("scale"), f"manifest {description}")
    image_path = relative_input(game_root, source, description)
    try:
        from PIL import Image
        with Image.open(image_path) as source_image:
            image_width, image_height = source_image.size
    except (ImportError, OSError) as error:
        raise ContentError(f"cannot load {description} {image_path}: {error}") from error
    if source_rect is None:
        source_x = source_y = 0
        frame_width, frame_height = image_width, image_height
    else:
        source_rect = expect(source_rect, list, f"manifest {description} rect")
        if len(source_rect) != 4 or not all(isinstance(value, int) for value in source_rect):
            raise ContentError(
                f"manifest {description} rect must be [x, y, width, height]")
        source_x, source_y, frame_width, frame_height = source_rect
        if (source_x < 0 or source_y < 0 or frame_width <= 0 or frame_height <= 0 or
                source_x + frame_width > image_width or
                source_y + frame_height > image_height):
            raise ContentError(f"manifest {description} rect lies outside {image_path}")
    return {
        "image": image_path.relative_to(game_root).as_posix(),
        "source_x": source_x,
        "source_y": source_y,
        "width": frame_width,
        "height": frame_height,
        "offset_x": offset_x,
        "offset_y": offset_y,
        "scale_x": scale_x,
        "scale_y": scale_y,
    }


def manifest_nine_patches(game_root: Path, raw_patches: object) -> dict[str, dict]:
    """Load named UI frames with pixel insets in left, top, right, bottom order."""
    patches = {}
    for name, raw_patch in sorted(expect(raw_patches, dict, "manifest ui_nine_patches").items()):
        description = f"ui_nine_patches.{identifier(name, 'UI nine-patch name')}"
        patch = expect(raw_patch, dict, f"manifest {description}")
        frame = manifest_frame(game_root, patch, description)
        insets = patch.get("insets")
        if (not isinstance(insets, list) or len(insets) != 4 or
                any(type(inset) is not int or inset < 0 for inset in insets)):
            raise ContentError(f"manifest {description} insets must be four non-negative integers")
        left, top, right, bottom = insets
        if left + right >= frame["width"] or top + bottom >= frame["height"]:
            raise ContentError(f"manifest {description} insets must leave a positive center")
        patches[name] = dict(frame, insets=insets)
    return patches


def properties(raw_properties: object, description: str) -> dict[str, object]:
    if raw_properties is None:
        return {}
    raw_properties = expect(raw_properties, list, f"{description}.properties")
    result: dict[str, object] = {}
    for raw_property in raw_properties:
        raw_property = expect(raw_property, dict, f"{description}.properties entry")
        name = expect(raw_property.get("name"), str, f"{description}.properties name")
        if name in result:
            raise ContentError(f"{description} has duplicate property {name!r}")
        result[name] = raw_property.get("value")
    return result


def collect_entities(paths: list[Path]) -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for path in paths:
        document = expect(load_jsonc(path), dict, str(path))
        entries = expect(document.get("entities"), list, f"{path}.entities")
        for entry in entries:
            entry = expect(entry, dict, f"{path}.entities entry")
            entry_id = identifier(entry.get("id"), f"{path} entity id")
            if entry_id in result:
                raise ContentError(f"duplicate entity id: {entry_id}")
            kind = identifier(entry.get("kind"), f"{path} entity {entry_id} kind")
            if kind not in {"actor", "object"}:
                raise ContentError(f"{path} entity {entry_id} has unsupported kind {kind!r}")
            player_controlled = entry.get("player_controlled", False)
            if not isinstance(player_controlled, bool):
                raise ContentError(f"{path} entity {entry_id} player_controlled must be a bool")
            blocks_movement = entry.get("blocks_movement", entry.get("kind") == "actor")
            if not isinstance(blocks_movement, bool):
                raise ContentError(f"{path} entity {entry_id} blocks_movement must be a bool")
            raw_states = expect(entry.get("states", ["default"]), list,
                                f"{path} entity {entry_id} states")
            states: list[str] = []
            for raw_state in raw_states:
                state = identifier(raw_state, f"{path} entity {entry_id} state")
                if state in states:
                    raise ContentError(f"{path} entity {entry_id} duplicates state {state!r}")
                states.append(state)
            if not states:
                raise ContentError(f"{path} entity {entry_id} must define at least one state")
            visuals: dict[str, str] = {}
            for raw_visual in expect(entry.get("visuals", []), list,
                                     f"{path} entity {entry_id} visuals"):
                visual = expect(raw_visual, dict,
                                f"{path} entity {entry_id} visual")
                visual_id = identifier(visual.get("id"),
                                       f"{path} entity {entry_id} visual id")
                if visual_id == "default" or visual_id in visuals:
                    raise ContentError(
                        f"{path}: entity {entry_id!r} has invalid or duplicate visual "
                        f"{visual_id!r}")
                visuals[visual_id] = expect(
                    visual.get("tileset"), str,
                    f"{path} entity {entry_id} visual {visual_id} tileset")
            if visuals and kind != "actor":
                raise ContentError(f"{path}: only actor entities may define visual variants")
            speech_color = rgb_color(
                entry.get("speech_color", "#FFFFFF"),
                f"{path} entity {entry_id} speech_color")
            result[entry_id] = {
                "kind": kind,
                "player_controlled": player_controlled,
                "blocks_movement": blocks_movement,
                "speech_color": speech_color,
                "states": states,
                "visuals": visuals,
            }
    if sum(1 for entry in result.values() if entry["player_controlled"]) > 1:
        raise ContentError("only one entity definition may set player_controlled")
    return result


def collect_schedules(paths: list[Path], entities: dict[str, dict[str, object]]) -> dict[str, dict[str, object]]:
    """Validate reusable NPC routes before scene IDs are resolved."""
    result: dict[str, dict[str, object]] = {}
    facing_names = {"north", "south", "west", "east"}
    for path in paths:
        document = expect(load_jsonc(path), dict, str(path))
        for raw_schedule in expect(document.get("schedules"), list, f"{path}.schedules"):
            schedule = expect(raw_schedule, dict, f"{path}.schedules entry")
            schedule_id = identifier(schedule.get("id"), f"{path} schedule id")
            if schedule_id in result:
                raise ContentError(f"duplicate schedule id: {schedule_id}")
            entity_id = identifier(schedule.get("entity"), f"{path} schedule {schedule_id} entity")
            if entity_id not in entities or entities[entity_id]["kind"] != "actor":
                raise ContentError(f"{path}: schedule {schedule_id!r} needs a known actor entity")
            loop = schedule.get("loop", True)
            if not isinstance(loop, bool):
                raise ContentError(f"{path}: schedule {schedule_id!r} loop must be a bool")
            speech = None
            raw_speech = schedule.get("speech")
            if raw_speech is not None:
                raw_speech = expect(raw_speech, dict, f"{path} schedule {schedule_id} speech")
                speech_lines: list[str] = []
                for line_number, raw_line in enumerate(expect(
                        raw_speech.get("lines"), list,
                        f"{path} schedule {schedule_id} speech lines")):
                    line = expect(raw_line, str,
                                  f"{path} schedule {schedule_id} speech line {line_number}")
                    if not line:
                        raise ContentError(
                            f"{path}: schedule {schedule_id!r} has an empty speech line")
                    speech_lines.append(line)
                if not speech_lines:
                    raise ContentError(
                        f"{path}: schedule {schedule_id!r} speech needs at least one line")
                speech_delay_min = integer(raw_speech.get("delay_min_frames"),
                                           f"{path} schedule {schedule_id} speech minimum delay")
                speech_delay_max = integer(raw_speech.get("delay_max_frames"),
                                           f"{path} schedule {schedule_id} speech maximum delay")
                speech_duration = integer(raw_speech.get("duration_frames", 180),
                                          f"{path} schedule {schedule_id} speech duration")
                if (speech_delay_min < 1 or speech_delay_max < speech_delay_min or
                        speech_duration < 1):
                    raise ContentError(
                        f"{path}: schedule {schedule_id!r} has invalid speech timing")
                speech = {"lines": speech_lines, "delay_min": speech_delay_min,
                          "delay_max": speech_delay_max, "duration": speech_duration}
            steps: list[dict[str, object]] = []
            step_labels: set[str] = set()
            for index, raw_step in enumerate(expect(schedule.get("steps"), list,
                                                     f"{path} schedule {schedule_id} steps")):
                step = expect(raw_step, dict, f"{path} schedule {schedule_id} step {index}")
                operation = identifier(step.get("op"), f"{path} schedule {schedule_id} step {index} op")
                if operation not in {"move", "place", "place_random", "face", "wait", "speak",
                                     "set_object_state", "toggle_object_state",
                                     "jump", "random_jump", "restore_actor_state"}:
                    raise ContentError(f"{path}: unsupported schedule operation {operation!r}")
                delay_min = integer(step.get("delay_min_frames", step.get("delay_frames", 0)),
                                    f"{path} schedule {schedule_id} step {index} minimum delay")
                delay_max = integer(step.get("delay_max_frames", delay_min),
                                    f"{path} schedule {schedule_id} step {index} maximum delay")
                if delay_min < 0 or delay_max < delay_min:
                    raise ContentError(
                        f"{path}: schedule {schedule_id!r} step {index} has an invalid delay range")
                compiled_step: dict[str, object] = {
                    "op": operation, "delay_min": delay_min, "delay_max": delay_max,
                }
                if "label" in step:
                    label = identifier(step.get("label"),
                                       f"{path} schedule {schedule_id} step {index} label")
                    if label in step_labels:
                        raise ContentError(
                            f"{path}: schedule {schedule_id!r} duplicates label {label!r}")
                    step_labels.add(label)
                    compiled_step["label"] = label
                if operation in {"move", "place"}:
                    scene = identifier(step.get("scene"),
                                       f"{path} schedule {schedule_id} step {index} scene")
                    x = integer(step.get("x"), f"{path} schedule {schedule_id} step {index} x")
                    y = integer(step.get("y"), f"{path} schedule {schedule_id} step {index} y")
                    facing = identifier(step.get("facing"),
                                        f"{path} schedule {schedule_id} step {index} facing")
                    if facing not in facing_names:
                        raise ContentError(f"{path}: unsupported schedule facing {facing!r}")
                    compiled_step.update({"scene": scene, "x": x, "y": y,
                                          "facing": facing})
                elif operation == "place_random":
                    scene = identifier(step.get("scene"),
                                       f"{path} schedule {schedule_id} step {index} scene")
                    positions: list[dict[str, object]] = []
                    for position_number, raw_position in enumerate(expect(
                            step.get("positions"), list,
                            f"{path} schedule {schedule_id} step {index} positions")):
                        position = expect(
                            raw_position, dict,
                            f"{path} schedule {schedule_id} step {index} position {position_number}")
                        x = integer(position.get("x"),
                                    f"{path} schedule {schedule_id} step {index} position {position_number} x")
                        y = integer(position.get("y"),
                                    f"{path} schedule {schedule_id} step {index} position {position_number} y")
                        facing = identifier(
                            position.get("facing"),
                            f"{path} schedule {schedule_id} step {index} position {position_number} facing")
                        if facing not in facing_names:
                            raise ContentError(f"{path}: unsupported schedule facing {facing!r}")
                        positions.append({"x": x, "y": y, "facing": facing})
                    if not positions:
                        raise ContentError(
                            f"{path}: schedule {schedule_id!r} random placement step {index} "
                            "needs at least one position")
                    compiled_step.update({"scene": scene, "positions": positions})
                elif operation == "face":
                    facing = identifier(step.get("facing"),
                                        f"{path} schedule {schedule_id} step {index} facing")
                    if facing not in facing_names:
                        raise ContentError(f"{path}: unsupported schedule facing {facing!r}")
                    compiled_step["facing"] = facing
                elif operation == "speak":
                    text = expect(step.get("text"), str,
                                  f"{path} schedule {schedule_id} step {index} text")
                    if not text:
                        raise ContentError(
                            f"{path}: schedule {schedule_id!r} speak step {index} needs text")
                    duration = integer(step.get("duration_frames", 180),
                                       f"{path} schedule {schedule_id} step {index} duration")
                    if duration < 1:
                        raise ContentError(
                            f"{path}: schedule {schedule_id!r} speak step {index} "
                            "needs a positive duration")
                    compiled_step.update({"text": text, "duration": duration})
                elif operation in {"set_object_state", "toggle_object_state"}:
                    compiled_step["scene"] = identifier(
                        step.get("scene"), f"{path} schedule {schedule_id} step {index} scene")
                    compiled_step["object"] = identifier(
                        step.get("object"), f"{path} schedule {schedule_id} step {index} object")
                    if operation == "set_object_state":
                        compiled_step["state"] = identifier(
                            step.get("state"), f"{path} schedule {schedule_id} step {index} state")
                elif operation == "jump":
                    compiled_step["target"] = identifier(
                        step.get("target"), f"{path} schedule {schedule_id} step {index} target")
                elif operation == "random_jump":
                    targets: list[str] = []
                    for target_number, raw_target in enumerate(expect(
                            step.get("targets"), list,
                            f"{path} schedule {schedule_id} step {index} targets")):
                        target = identifier(
                            raw_target,
                            f"{path} schedule {schedule_id} step {index} target {target_number}")
                        if target in targets:
                            raise ContentError(
                                f"{path}: schedule {schedule_id!r} random jump step {index} "
                                f"duplicates target {target!r}")
                        targets.append(target)
                    if not targets:
                        raise ContentError(
                            f"{path}: schedule {schedule_id!r} random jump step {index} "
                            "needs at least one target")
                    compiled_step["targets"] = targets
                elif operation == "restore_actor_state":
                    pass
                elif delay_min == 0:
                    raise ContentError(
                        f"{path}: schedule {schedule_id!r} wait step {index} needs a positive delay")
                steps.append(compiled_step)
            if not steps:
                raise ContentError(f"{path}: schedule {schedule_id!r} must contain at least one step")
            for index, step in enumerate(steps):
                targets = ([step["target"]] if step["op"] == "jump" else
                           step.get("targets", []))
                for target in targets:
                    if target not in step_labels:
                        raise ContentError(
                            f"{path}: schedule {schedule_id!r} step {index} refers to "
                            f"unknown label {target!r}")
            next_schedule = schedule.get("next")
            if next_schedule is not None:
                next_schedule = identifier(next_schedule, f"{path} schedule {schedule_id} next")
            result[schedule_id] = {"id": schedule_id, "entity": entity_id,
                                   "loop": loop, "next": next_schedule,
                                   "steps": steps, "speech": speech}
    for schedule_id, schedule in result.items():
        next_schedule = schedule["next"]
        if next_schedule is None:
            continue
        if next_schedule not in result:
            raise ContentError(
                f"schedule {schedule_id!r} refers to unknown next schedule {next_schedule!r}")
        if result[str(next_schedule)]["entity"] != schedule["entity"]:
            raise ContentError(
                f"schedule {schedule_id!r} cannot chain to {next_schedule!r} for another entity")
    return result


def dialogue_speakers(document: dict[str, object], path: Path,
                      entities: dict[str, dict[str, object]],
                      game_root: Path) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    speaker_ids: set[str] = set()
    player_count = 0
    for raw_speaker in expect(document.get("speakers"), list, f"{path}.speakers"):
        speaker = expect(raw_speaker, dict, f"{path}.speakers entry")
        speaker_id = identifier(speaker.get("id"), f"{path} speaker id")
        if speaker_id in speaker_ids:
            raise ContentError(f"{path}: duplicate speaker id {speaker_id!r}")
        speaker_ids.add(speaker_id)
        name = expect(speaker.get("name"), str, f"{path} speaker {speaker_id} name")
        if not name:
            raise ContentError(f"{path}: speaker {speaker_id!r} name cannot be empty")
        role = identifier(speaker.get("role"), f"{path} speaker {speaker_id} role")
        if role not in {"npc", "player", "narrator"}:
            raise ContentError(f"{path}: speaker {speaker_id!r} has unsupported role {role!r}")
        if role == "player":
            player_count += 1
        entity = speaker.get("entity")
        if entity is not None and identifier(entity, f"{path} speaker {speaker_id} entity") not in entities:
            raise ContentError(f"{path}: speaker {speaker_id!r} refers to unknown entity {entity!r}")
        speaker_entity = str(entity) if entity is not None else None
        if speaker_entity is None and role == "npc" and speaker_id in entities:
            speaker_entity = speaker_id
        if speaker_entity is None and role == "player":
            speaker_entity = next(
                (entity_id for entity_id, definition in entities.items()
                 if definition["player_controlled"]), None)
        speech_color = (int(entities[speaker_entity]["speech_color"])
                        if speaker_entity is not None else 0xFFFFFFFF)
        portrait = speaker.get("portrait")
        portrait_width = 0
        portrait_height = 0
        if portrait is not None:
            portrait = expect(portrait, str, f"{path} speaker {speaker_id} portrait")
            portrait_path = path_inside(game_root, (game_root / portrait).resolve(),
                                        f"{path} speaker portrait")
            if not portrait_path.is_file():
                raise ContentError(f"{path}: missing speaker portrait {portrait!r}")
            portrait_data = portrait_path.read_bytes()
            if portrait_path.suffix.lower() != ".png" or portrait_data[:8] != b"\x89PNG\r\n\x1a\n":
                raise ContentError(f"{path}: speaker portrait must be a PNG: {portrait!r}")
            portrait_width = int.from_bytes(portrait_data[16:20], "big")
            portrait_height = int.from_bytes(portrait_data[20:24], "big")
        result.append({
            "id": speaker_id,
            "name": name,
            "role": role,
            "entity": speaker_entity,
            "speech_color": speech_color,
            "portrait": portrait,
            "portrait_width": portrait_width,
            "portrait_height": portrait_height,
        })
    if player_count > 1:
        raise ContentError(f"{path}: dialogue may define only one player speaker")
    return result


def dialogue_start_cases(document: dict[str, object], path: Path,
                         node_ids: set[str]) -> list[dict[str, object]]:
    """Validate an ordered dialogue entry selection.

    A string remains the compact form for an unconditional start. A list may
    place flag comparisons before one required final fallback.
    """
    raw_start = document.get("start")
    if isinstance(raw_start, str):
        cases = [{"node": identifier(raw_start, f"{path} start"),
                  "flag": None, "value": 0, "conditions": []}]
    else:
        cases = []
        for index, raw_case in enumerate(expect(raw_start, list, f"{path} start")):
            case = expect(raw_case, dict, f"{path} start case {index}")
            node = identifier(case.get("node"), f"{path} start case {index} node")
            conditions = dialogue_conditions(case.get("when"), f"{path} start case {index} when")
            first = conditions.pop(0) if conditions and conditions[0]["comparison"] == "equals" else None
            cases.append({"node": node, "flag": first["flag"] if first else None,
                          "value": first["value"] if first else 0, "conditions": conditions})
    if not cases:
        raise ContentError(f"{path}: dialogue start must not be empty")
    for index, case in enumerate(cases):
        if case["node"] not in node_ids:
            raise ContentError(f"{path}: start node {case['node']!r} does not exist")
        if case["flag"] is None and not case["conditions"] and index != len(cases) - 1:
            raise ContentError(f"{path}: only the final dialogue start case may be unconditional")
    if cases[-1]["flag"] is not None or cases[-1]["conditions"]:
        raise ContentError(f"{path}: final dialogue start case must be an unconditional fallback")
    return cases


def dialogue_conditions(raw_when: object, description: str) -> list[dict[str, object]]:
    """Return the simple comparisons in a dialogue `when` clause.

    A condition compares a flag through exactly one of `equals`, `not_equals`,
    `less_than`, `has_bits`, or `lacks_bits`. Several facts at once use
    `{ "all": [condition, ...] }`. Keeping this deliberately conjunctive
    matches Waste's Edge's concrete needs without introducing an expression
    evaluator.
    """
    if raw_when is None:
        return []
    condition = expect(raw_when, dict, description)
    if "all" in condition:
        if set(condition) != {"all"}:
            raise ContentError(f"{description}: 'all' cannot be combined with other keys")
        raw_conditions = expect(condition["all"], list, f"{description} all")
        if not raw_conditions:
            raise ContentError(f"{description}: 'all' must contain at least one condition")
    else:
        raw_conditions = [condition]
    result: list[dict[str, object]] = []
    for index, raw_condition in enumerate(raw_conditions):
        item_description = (description if len(raw_conditions) == 1 else
                            f"{description} all entry {index}")
        item = expect(raw_condition, dict, item_description)
        comparison_keys = set(item) - {"flag"}
        if len(comparison_keys) != 1 or not comparison_keys <= {
                "equals", "not_equals", "less_than", "has_bits", "lacks_bits"} or "flag" not in item:
            raise ContentError(
                f"{item_description}: condition must contain 'flag' and exactly one of "
                "'equals', 'not_equals', 'less_than', 'has_bits', or 'lacks_bits'")
        comparison = comparison_keys.pop()
        value = integer(item.get(comparison), f"{item_description} {comparison}")
        if comparison in {"has_bits", "lacks_bits"} and value <= 0:
            raise ContentError(f"{item_description}: bit mask must be positive")
        result.append({
            "flag": identifier(item.get("flag"), f"{item_description} flag"),
            "value": value,
            "comparison": comparison,
        })
    return result


def dialogue_actions(raw_actions: object, description: str) -> list[dict[str, object]]:
    """Validate flag writes shared by node-entry and player-choice actions."""
    result = []
    for raw in expect(raw_actions, list, description):
        action = expect(raw, dict, description)
        op = identifier(action.get("op"), f"{description} op")
        if op not in {"set", "set_bits"}:
            raise ContentError(f"{description}: expected 'set' or 'set_bits'")
        value = integer(action.get("value"), f"{description} value")
        if op == "set_bits" and value <= 0:
            raise ContentError(f"{description}: set_bits mask must be positive")
        result.append({"flag": identifier(action.get("flag"), f"{description} flag"),
                       "value": value, "op": int(op == "set_bits")})
    return result


def dialogue_choice_text(choice: dict[str, object], nodes: dict[str, dict[str, object]],
                         roles: dict[str, str], description: str) -> tuple[str, object]:
    """Resolve choice wording from an explicit label or its player-node target."""
    target_id = identifier(choice.get("next"), f"{description} next")
    if target_id not in nodes:
        raise ContentError(f"{description}: unknown next node {target_id!r}")
    target = nodes[target_id]
    if "text" in choice:
        return expect(choice["text"], str, f"{description} text"), choice.get("translation_parts")
    if roles.get(str(target.get("speaker"))) != "player":
        raise ContentError(
            f"{description}: omitting text requires a player-node target; {target_id!r} is not one")
    return (expect(target.get("text"), str, f"{description} target text"),
            choice.get("translation_parts", target.get("translation_parts")))


def collect_dialogue(paths: list[Path], entities: set[str], game_root: Path) -> set[str]:
    result: set[str] = set()
    for path in paths:
        document = expect(load_jsonc(path), dict, str(path))
        dialogue_id = identifier(document.get("id"), f"{path} dialogue id")
        if dialogue_id in result:
            raise ContentError(f"duplicate dialogue id: {dialogue_id}")
        speakers = dialogue_speakers(document, path, entities, game_root)
        speaker_ids = {str(speaker["id"]) for speaker in speakers}
        speaker_roles = {str(speaker["id"]): str(speaker["role"]) for speaker in speakers}
        nodes = expect(document.get("nodes"), list, f"{path}.nodes")
        node_ids: set[str] = set()
        for node in nodes:
            node = expect(node, dict, f"{path}.nodes entry")
            node_id = identifier(node.get("id"), f"{path} node id")
            if node_id in node_ids:
                raise ContentError(f"{path}: duplicate node id {node_id}")
            node_ids.add(node_id)
            speaker = identifier(node.get("speaker"), f"{path} node {node_id} speaker")
            if speaker not in speaker_ids:
                raise ContentError(f"{path}: node {node_id} refers to unknown speaker {speaker!r}")
        dialogue_start_cases(document, path, node_ids)
        start_actions = dialogue_actions(document.get("start_actions", []), f"{path} start_actions")
        if isinstance(document.get("presentation"), dict) and start_actions:
            raise ContentError(f"{path}: cinematic dialogue cannot use start_actions; use a surrounding script")
        nodes_by_id = {
            identifier(node.get("id"), f"{path} node id"): node
            for node in nodes
        }
        for node in nodes:
            node_id = identifier(node.get("id"), f"{path} node id")
            speaker_id = identifier(node.get("speaker"), f"{path} node {node_id} speaker")
            if "on_end" in node:
                identifier(node["on_end"], f"{path} node {node_id} on_end")
            if "next" in node and identifier(node["next"], f"{path} node next") not in node_ids:
                raise ContentError(f"{path}: node {node_id!r} refers to an unknown next node")
            if "translation_parts" in node:
                parts = expect(node["translation_parts"], list,
                               f"{path} node {node_id} translation_parts")
                if not parts:
                    raise ContentError(
                        f"{path}: node {node_id!r} translation_parts cannot be empty")
                for part in parts:
                    expect(part, str, f"{path} node {node_id} translation part")
            dialogue_actions(node.get("actions", []), f"{path} node {node_id} actions")
            responses = expect(node.get("responses", []), list, f"{path} node responses")
            if isinstance(document.get("presentation"), dict) and (node.get("actions") or responses):
                raise ContentError(f"{path}: cinematic nodes cannot use flag actions or responses; use a surrounding script")
            if responses and any(key in node for key in ("next", "choices", "end")):
                raise ContentError(f"{path}: responses cannot be combined with next, choices, or end")
            for response in responses:
                response = expect(response, dict, f"{path} response")
                if identifier(response.get("node"), f"{path} response node") not in node_ids:
                    raise ContentError(f"{path}: response refers to unknown node")
                dialogue_conditions(response.get("when"), f"{path} response when")
                if not isinstance(response.get("repeatable", False), bool):
                    raise ContentError(f"{path}: response repeatable must be a bool")
            raw_choices = node.get("choices", [])
            if isinstance(raw_choices, str):
                choice_source = identifier(
                    raw_choices, f"{path} node {node_id} choices reference")
                if choice_source == node_id:
                    raise ContentError(
                        f"{path}: node {node_id!r} cannot reference its own choices")
                if choice_source not in nodes_by_id:
                    raise ContentError(
                        f"{path}: node {node_id!r} refers to unknown choices node "
                        f"{choice_source!r}")
                if "choices" not in nodes_by_id[choice_source]:
                    raise ContentError(
                        f"{path}: choices node {choice_source!r} must contain a literal array")
                raw_choices = nodes_by_id[choice_source]["choices"]
                if isinstance(raw_choices, str):
                    raise ContentError(
                        f"{path}: choices reference {node_id!r} -> {choice_source!r} "
                        "must target a literal choices array")
                if not isinstance(raw_choices, list):
                    raise ContentError(
                        f"{path}: choices node {choice_source!r} must contain an array")
            else:
                raw_choices = expect(raw_choices, list, f"{path} node {node_id} choices")
            if speaker_roles[speaker_id] == "player" and raw_choices:
                raise ContentError(f"{path}: player response node {node_id!r} cannot contain choices")
            for choice in raw_choices:
                choice = expect(choice, dict, f"{path} choice")
                dialogue_choice_text(choice, nodes_by_id, speaker_roles,
                                     f"{path} node {node_id} choice")
                if "translation_parts" in choice:
                    parts = expect(choice["translation_parts"], list,
                                   f"{path} choice translation_parts")
                    if not parts:
                        raise ContentError(
                            f"{path}: choice translation_parts cannot be empty")
                    for part in parts:
                        expect(part, str, f"{path} choice translation part")
                if not isinstance(choice.get("repeatable", False), bool):
                    raise ContentError(f"{path}: choice repeatable must be a bool")
                when = choice.get("when")
                dialogue_conditions(when, f"{path} choice condition")
                dialogue_actions(choice.get("actions", []), f"{path} choice actions")
        result.add(dialogue_id)
    return result


def collect_audio_entries(paths: list[Path], game_root: Path, section: str,
                          kind: str, default_loop: bool) -> list[dict[str, object]]:
    """Validate one authored music/effect list and resolve its source files."""
    entries: list[dict[str, object]] = []
    seen: set[str] = set()
    for path in paths:
        document = expect(load_jsonc(path), dict, str(path))
        for raw_entry in expect(document.get(section, []), list, f"{path}.{section}"):
            entry = expect(raw_entry, dict, f"{path} {kind}")
            entry_id = identifier(entry.get("id"), f"{path} {kind} id")
            if entry_id in seen:
                raise ContentError(f"duplicate {kind} id: {entry_id}")
            seen.add(entry_id)
            source_name = expect(entry.get("source"), str,
                                 f"{path} {kind} {entry_id} source")
            source = path_inside(game_root, (game_root / source_name).resolve(),
                                 f"{path} {kind} {entry_id} source")
            if not source.is_file():
                raise ContentError(f"{path}: missing {kind} source {source_name!r}")
            if source.suffix.lower() not in {".ogg", ".wav"}:
                raise ContentError(
                    f"{path}: unsupported {kind} source format {source.suffix!r}")
            sample_rate = integer(entry.get("sample_rate", 11025),
                                  f"{path} {kind} {entry_id} sample_rate")
            if sample_rate < 8000 or sample_rate > 44100:
                raise ContentError(
                    f"{path}: {kind} {entry_id!r} sample_rate must be between 8000 and 44100")
            volume = entry.get("volume", 0.5)
            if isinstance(volume, bool) or not isinstance(volume, (int, float)):
                raise ContentError(f"{path} {kind} {entry_id} volume must be a number")
            volume = float(volume)
            if volume < 0.0 or volume > 1.0:
                raise ContentError(
                    f"{path}: {kind} {entry_id!r} volume must be between 0 and 1")
            loop = entry.get("loop", default_loop)
            if not isinstance(loop, bool):
                raise ContentError(f"{path} {kind} {entry_id} loop must be a bool")
            entries.append({
                "id": entry_id,
                "source": source.relative_to(game_root).as_posix(),
                "sample_rate": sample_rate,
                "speed": sample_rate / 44100.0,
                "volume": volume,
                "loop": int(loop),
                "generated": f"generated/audio/{entry_id}.wav",
            })
    entries.sort(key=lambda item: str(item["id"]))
    return entries


def collect_audio(paths: list[Path], game_root: Path) -> list[dict[str, object]]:
    """Collect authored background music tracks."""
    return collect_audio_entries(paths, game_root, "tracks", "music track", True)


def gameplay_music_settings(raw_settings: object, music: list[dict[str, object]],
                            scene_ids: list[str]) -> tuple[int, int, int, int]:
    """Resolve the two normal tracks and a scene-specific completion override."""
    if raw_settings is None:
        return -1, -1, -1, -1
    settings = expect(raw_settings, dict, "manifest gameplay_music")
    rotation = expect(settings.get("rotation"), list, "manifest gameplay_music rotation")
    if len(rotation) != 2:
        raise ContentError("manifest gameplay_music rotation must contain two tracks")
    track_ids = [identifier(track, "gameplay music track")
                 for track in [*rotation, settings.get("override_track")]]
    track_indices = {track["id"]: index for index, track in enumerate(music)}
    if len(set(track_ids)) != 3 or any(track not in track_indices for track in track_ids):
        raise ContentError("manifest gameplay_music requires three distinct, known tracks")
    first, second, override = (track_indices[track] for track in track_ids)
    if any(music[index]["loop"] for index in (first, second, override)):
        raise ContentError("manifest gameplay_music tracks must not loop")
    scene = identifier(settings.get("override_scene"), "gameplay music override scene")
    if scene not in scene_ids:
        raise ContentError(f"manifest gameplay_music refers to unknown scene {scene!r}")
    return first, second, scene_ids.index(scene), override


def content_digest(content_ids: dict) -> str:
    """Fingerprint the ordered IDs used in save payloads."""
    canonical = json.dumps(content_ids, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def collect_effects(paths: list[Path], game_root: Path) -> list[dict[str, object]]:
    """Collect authored short sound effects from the same audio documents."""
    return collect_audio_entries(paths, game_root, "effects", "sound effect", False)


def collect_scripts(paths: list[Path], entities: dict[str, dict[str, object]],
                    dialogue: set[str], music: set[str],
                    schedules: dict[str, dict[str, object]]) -> dict[str, list[dict[str, object]]]:
    scripts: dict[str, list[dict[str, object]]] = {}
    allowed = {"set", "set_control", "set_entity_state", "set_walkability", "show_dialogue", "speak",
               "change_scene", "wait", "play_music",
               "start_schedule", "stop_schedule", "set_entity_dialogue",
               "set_actor_visual", "save_actor_state", "wait_schedule", "face",
               "place_actor", "place_actor_random", "walk_actor",
               "walk_actor_random", "wait_actor"}
    for path in paths:
        document = expect(load_jsonc(path), dict, str(path))
        script_id = identifier(document.get("id"), f"{path} script id")
        if script_id in scripts:
            raise ContentError(f"duplicate script id: {script_id}")
        actions = expect(document.get("actions"), list, f"{path}.actions")
        checked: list[dict[str, object]] = []
        for action in actions:
            action = expect(action, dict, f"{path} action")
            operation = identifier(action.get("op"), f"{path} action op")
            if operation not in allowed:
                raise ContentError(f"{path}: unsupported action {operation!r}")
            if operation == "show_dialogue" and identifier(action.get("dialogue"), f"{path} dialogue") not in dialogue:
                raise ContentError(f"{path}: unknown dialogue {action.get('dialogue')!r}")
            if operation == "set_entity_dialogue" and identifier(
                    action.get("dialogue"), f"{path} dialogue") not in dialogue:
                raise ContentError(f"{path}: unknown dialogue {action.get('dialogue')!r}")
            if operation == "play_music" and identifier(action.get("track"), f"{path} music track") not in music:
                raise ContentError(f"{path}: unknown music track {action.get('track')!r}")
            if operation in {"set_entity_state", "start_schedule",
                             "stop_schedule", "set_entity_dialogue", "set_actor_visual",
                             "save_actor_state", "wait_schedule", "face",
                             "place_actor", "place_actor_random", "walk_actor",
                             "walk_actor_random", "wait_actor"}:
                entity_id = identifier(action.get("entity"), f"{path} entity")
                if entity_id not in entities:
                    raise ContentError(f"{path}: unknown entity {entity_id!r}")
                if operation in {"set_entity_dialogue", "set_actor_visual",
                                 "save_actor_state", "wait_schedule", "face",
                                 "place_actor", "place_actor_random", "walk_actor",
                                 "walk_actor_random", "wait_actor"} and \
                        entities[entity_id]["kind"] != "actor":
                    raise ContentError(f"{path}: {operation} requires an actor entity")
                if operation == "set_entity_state":
                    state = identifier(action.get("state"), f"{path} entity state")
                    if state not in entities[entity_id]["states"]:
                        raise ContentError(f"{path}: entity {entity_id!r} has no state {state!r}")
                elif operation == "face":
                    facing = identifier(action.get("facing"), f"{path} face facing")
                    if facing not in {"north", "south", "west", "east"}:
                        raise ContentError(f"{path}: unsupported face direction {facing!r}")
                elif operation in {"place_actor", "walk_actor"}:
                    identifier(action.get("scene"), f"{path} {operation} scene")
                    integer(action.get("x"), f"{path} {operation} x")
                    integer(action.get("y"), f"{path} {operation} y")
                    facing = identifier(action.get("facing"), f"{path} {operation} facing")
                    if facing not in {"north", "south", "west", "east"}:
                        raise ContentError(f"{path}: unsupported {operation} facing {facing!r}")
                elif operation in {"place_actor_random", "walk_actor_random"}:
                    identifier(action.get("scene"), f"{path} {operation} scene")
                    positions = expect(
                        action.get("positions"), list,
                        f"{path} {operation} positions")
                    if not positions:
                        raise ContentError(
                            f"{path}: {operation} needs at least one position")
                    for position_number, raw_position in enumerate(positions):
                        position = expect(
                            raw_position, dict,
                            f"{path} {operation} position {position_number}")
                        integer(
                            position.get("x"),
                            f"{path} {operation} position {position_number} x")
                        integer(
                            position.get("y"),
                            f"{path} {operation} position {position_number} y")
                        facing = identifier(
                            position.get("facing"),
                            f"{path} {operation} position {position_number} facing")
                        if facing not in {"north", "south", "west", "east"}:
                            raise ContentError(
                                f"{path}: unsupported {operation} facing {facing!r}")
                elif operation == "start_schedule":
                    schedule_id = identifier(action.get("schedule"), f"{path} schedule")
                    if schedule_id not in schedules:
                        raise ContentError(f"{path}: unknown schedule {schedule_id!r}")
                    if schedules[schedule_id]["entity"] != entity_id:
                        raise ContentError(
                            f"{path}: schedule {schedule_id!r} belongs to entity "
                            f"{schedules[schedule_id]['entity']!r}, not {entity_id!r}")
                    if integer(action.get("delay_frames", 0),
                               f"{path} start_schedule delay_frames") < 0:
                        raise ContentError(f"{path}: start_schedule delay_frames cannot be negative")
                elif operation == "set_actor_visual":
                    visual = identifier(action.get("visual"), f"{path} actor visual")
                    if visual != "default" and visual not in entities[entity_id]["visuals"]:
                        raise ContentError(
                            f"{path}: actor {entity_id!r} has no visual {visual!r}")
            if operation == "set_control" and not isinstance(action.get("enabled"), bool):
                raise ContentError(f"{path}: set_control enabled must be a bool")
            if operation == "change_scene" and \
                    not isinstance(action.get("player_hidden", False), bool):
                raise ContentError(f"{path}: change_scene player_hidden must be a bool")
            if operation == "set":
                identifier(action.get("flag"), f"{path} flag")
                integer(action.get("value"), f"{path} flag value")
            if operation == "speak":
                entity_id = identifier(action.get("entity"), f"{path} speaking entity")
                if entity_id not in entities or entities[entity_id]["kind"] != "actor":
                    raise ContentError(f"{path}: speak requires a known actor entity")
                text = expect(action.get("text"), str, f"{path} speech text")
                if not text:
                    raise ContentError(f"{path}: speak text cannot be empty")
                if integer(action.get("duration_frames", 180),
                           f"{path} speech duration") < 1:
                    raise ContentError(f"{path}: speak duration must be positive")
            if operation == "set_walkability":
                identifier(action.get("scene"), f"{path} walkability scene")
                integer(action.get("x"), f"{path} walkability x")
                integer(action.get("y"), f"{path} walkability y")
                mask = integer(action.get("mask"), f"{path} walkability mask")
                if mask < 0 or mask > 15:
                    raise ContentError(f"{path}: walkability mask must be between 0 and 15")
            if operation == "wait" and integer(action.get("frames"), f"{path} wait frames") < 1:
                raise ContentError(f"{path}: wait frames must be positive")
            checked.append(action)
        scripts[script_id] = checked
    return scripts


def path_inside(root: Path, path: Path, description: str) -> Path:
    try:
        path.relative_to(root.resolve())
    except ValueError as error:
        raise ContentError(f"{description} leaves gamedata: {path}") from error
    return path


def png_dimensions(path: Path, description: str) -> tuple[int, int]:
    """Return PNG dimensions without decoding the image pixels."""
    image_data = path.read_bytes()
    if image_data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ContentError(f"{description}: expected a PNG image: {path}")
    return (int.from_bytes(image_data[16:20], "big"),
            int.from_bytes(image_data[20:24], "big"))


def world_pixel_dimension(logical_dimension: int) -> int:
    """Convert one logical world dimension to its native display-pixel size."""
    return ((logical_dimension * WORLD_PIXEL_SCALE_NUMERATOR) + 1) // \
        WORLD_PIXEL_SCALE_DENOMINATOR


def world_pixel_coordinate(logical_coordinate: int) -> int:
    """Convert a signed logical world coordinate using the renderer's rounding."""
    numerator = logical_coordinate * WORLD_PIXEL_SCALE_NUMERATOR
    if numerator < 0:
        return -((-numerator) // WORLD_PIXEL_SCALE_DENOMINATOR)
    return numerator // WORLD_PIXEL_SCALE_DENOMINATOR


def world_tile_pixel_dimensions(tile: dict[str, object], image_path: Path,
                                description: str) -> tuple[int, int]:
    """Validate and return a display-resolution world tile's PNG dimensions."""
    logical_width = expect(tile.get("imagewidth"), int, f"{description} imagewidth")
    logical_height = expect(tile.get("imageheight"), int, f"{description} imageheight")
    actual_width, actual_height = png_dimensions(image_path, description)
    expected_width = world_pixel_dimension(logical_width)
    expected_height = world_pixel_dimension(logical_height)
    if actual_width != expected_width or actual_height != expected_height:
        raise ContentError(
            f"{description}: PNG is {actual_width}x{actual_height}, expected native "
            f"{expected_width}x{expected_height} for its {logical_width}x{logical_height} "
            "logical Tiled dimensions")
    return actual_width, actual_height


def validate_tilesets(map_path: Path, document: dict[str, object], game_root: Path) -> tuple[set[str], set[int]]:
    result: set[str] = set()
    valid_gids: set[int] = set()
    for entry in expect(document.get("tilesets", []), list, f"{map_path}.tilesets"):
        entry = expect(entry, dict, f"{map_path}.tilesets entry")
        first_gid = expect(entry.get("firstgid"), int, f"{map_path} tileset firstgid")
        source = expect(entry.get("source"), str, f"{map_path} tileset source")
        tileset_path = path_inside(game_root, (map_path.parent / source).resolve(), f"{map_path} tileset source")
        if not tileset_path.is_file():
            raise ContentError(f"{map_path}: missing tileset {source!r}")
        tileset = expect(load_jsonc(tileset_path), dict, str(tileset_path))
        if tileset.get("type") != "tileset":
            raise ContentError(f"{tileset_path}: expected a Tiled tileset")
        tile_entries = list(expect(tileset.get("tiles", []), list, f"{tileset_path}.tiles"))
        image_entries = list(tile_entries)
        if "image" in tileset:
            image_entries.append(tileset)
        for tile in image_entries:
            tile = expect(tile, dict, f"{tileset_path} tile")
            if "image" not in tile:
                continue
            image_source = expect(tile["image"], str, f"{tileset_path} tile image")
            image_path = path_inside(game_root, (tileset_path.parent / image_source).resolve(), f"{tileset_path} tile image")
            if not image_path.is_file():
                raise ContentError(f"{tileset_path}: missing tile image {image_source!r}")
            if image_path.suffix.lower() != ".png":
                raise ContentError(f"{tileset_path}: unsupported tile image format {image_path.suffix!r}")
            world_tile_pixel_dimensions(tile, image_path,
                                        f"{tileset_path}: tile image {image_source!r}")
        if tile_entries:
            for tile in tile_entries:
                tile = expect(tile, dict, f"{tileset_path} tile")
                valid_gids.add(first_gid + expect(tile.get("id"), int, f"{tileset_path} tile id"))
        elif "tilecount" in tileset:
            tile_count = expect(tileset["tilecount"], int, f"{tileset_path} tilecount")
            valid_gids.update(range(first_gid, first_gid + tile_count))
        result.add(tileset_path.relative_to(game_root).as_posix())
    return result, valid_gids


def collect_scenes(paths: list[Path], entities: set[str], scripts: dict[str, list[dict[str, object]]], game_root: Path) -> tuple[dict[str, set[str]], set[str]]:
    scenes: dict[str, set[str]] = {}
    tilesets: set[str] = set()
    for path in paths:
        document = expect(load_jsonc(path), dict, str(path))
        scene_properties = properties(document.get("properties"), str(path))
        scene_id = identifier(scene_properties.get("id"), f"{path} scene id")
        if scene_id in scenes:
            raise ContentError(f"duplicate scene id: {scene_id}")
        if "on_enter" in scene_properties:
            entry_script = identifier(scene_properties["on_enter"], f"{path} scene on_enter")
            if entry_script not in scripts:
                raise ContentError(f"{path}: unknown on_enter script {entry_script!r}")
        scene_tilesets, valid_gids = validate_tilesets(path, document, game_root)
        tilesets.update(scene_tilesets)
        spawns: set[str] = set()
        object_ids: set[str] = set()
        for layer in expect(document.get("layers"), list, f"{path}.layers"):
            if isinstance(layer, dict) and layer.get("type") == "tilelayer":
                for gid in expect(layer.get("data"), list, f"{path} tile layer data"):
                    gid = expect(gid, int, f"{path} tile layer gid")
                    if gid != 0 and gid not in valid_gids:
                        raise ContentError(f"{path}: tile layer uses unknown tile gid {gid}")
            if not isinstance(layer, dict) or layer.get("type") != "objectgroup":
                continue
            for obj in expect(layer.get("objects", []), list, f"{path} object layer"):
                obj = expect(obj, dict, f"{path} map object")
                if "gid" in obj and expect(obj["gid"], int, f"{path} object gid") not in valid_gids:
                    raise ContentError(f"{path}: object uses unknown tile gid {obj['gid']}")
                values = properties(obj.get("properties"), f"{path} object {obj.get('name', '?')}")
                kind = values.get("kind")
                if kind is None:
                    continue
                kind = identifier(kind, f"{path} object kind")
                if kind == "spawn":
                    object_id = identifier(values.get("id"), f"{path} object id")
                    if object_id in object_ids:
                        raise ContentError(f"{path}: duplicate object id {object_id}")
                    object_ids.add(object_id)
                    spawns.add(object_id)
                elif kind == "entity":
                    object_id = identifier(values.get("id"), f"{path} object id")
                    if object_id in object_ids:
                        raise ContentError(f"{path}: duplicate object id {object_id}")
                    object_ids.add(object_id)
                    entity_def = identifier(values.get("entity_def"), f"{path} entity_def")
                    if entity_def not in entities:
                        raise ContentError(f"{path}: unknown entity definition {entity_def!r}")
                elif kind in {"hotspot", "exit", "trigger"}:
                    object_id = identifier(values.get("id"), f"{path} object id")
                    if object_id in object_ids:
                        raise ContentError(f"{path}: duplicate object id {object_id}")
                    object_ids.add(object_id)
                    has_condition_flag = "condition_flag" in values
                    has_condition_value = "condition_equals" in values
                    if has_condition_flag != has_condition_value:
                        raise ContentError(
                            f"{path}: trigger condition requires both condition_flag "
                            "and condition_equals")
                    if has_condition_flag:
                        identifier(values["condition_flag"],
                                   f"{path} trigger condition flag")
                        integer(values["condition_equals"],
                                f"{path} trigger condition equals")
                elif kind == "tiled_occluder":
                    object_id = identifier(values.get("id"), f"{path} object id")
                    if object_id in object_ids:
                        raise ContentError(f"{path}: duplicate object id {object_id}")
                    object_ids.add(object_id)
                    tile_gid = expect(values.get("tile_gid"), int, f"{path} tiled occluder tile_gid")
                    if tile_gid not in valid_gids:
                        raise ContentError(f"{path}: tiled occluder uses unknown tile gid {tile_gid}")
                elif kind not in {"collision", "navigation_blocker"}:
                    raise ContentError(f"{path}: unsupported object kind {kind!r}")
                for field in ("interaction", "script"):
                    if field in values and identifier(values[field], f"{path} object {field}") not in scripts:
                        raise ContentError(f"{path}: unknown script {values[field]!r}")
        scenes[scene_id] = spawns
    for script_id, actions in scripts.items():
        for action in actions:
            if action["op"] != "change_scene":
                continue
            scene_id = identifier(action.get("scene"), f"script {script_id} scene")
            spawn_id = identifier(action.get("spawn"), f"script {script_id} spawn")
            if scene_id not in scenes:
                raise ContentError(f"script {script_id}: unknown scene {scene_id!r}")
            if spawn_id not in scenes[scene_id]:
                raise ContentError(f"script {script_id}: scene {scene_id!r} has no spawn {spawn_id!r}")
    return scenes, tilesets


def enum_name(prefix: str, value: str) -> str:
    return f"{prefix}_{re.sub(r'[^A-Z0-9_]', '_', value.upper())}"


def write_output(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")


def materialize_audio(entries: list[dict[str, object]], game_root: Path,
                      output_root: Path) -> None:
    """Convert authored music or effects into deterministic cartridge WAVs."""
    if not entries:
        return
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ContentError("ffmpeg is required to convert authored Ogg/WAV music")
    audio_root = output_root / "audio"
    audio_root.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        source = game_root / str(entry["source"])
        output = output_root.parent / str(entry["generated"])
        temporary = output.with_suffix(".tmp.wav")
        command = [
            ffmpeg, "-v", "error", "-y", "-i", str(source), "-vn",
            "-map_metadata", "-1", "-fflags", "+bitexact", "-flags:a", "+bitexact",
            "-ac", "2", "-ar", str(entry["sample_rate"]), "-c:a", "pcm_s16le",
            str(temporary),
        ]
        try:
            completed = subprocess.run(command, check=False, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, text=True)
        except OSError as error:
            raise ContentError(f"cannot run ffmpeg for audio {entry['id']!r}: {error}") from error
        if completed.returncode != 0:
            raise ContentError(
                f"ffmpeg failed for audio {entry['id']!r}: {completed.stderr.strip()}")
        try:
            unchanged = output.is_file() and output.read_bytes() == temporary.read_bytes()
            if unchanged:
                temporary.unlink()
            else:
                temporary.replace(output)
        except OSError as error:
            raise ContentError(f"cannot materialize audio {entry['id']!r}: {error}") from error


def write_generated_png(path: Path, image: object) -> None:
    """Write a derived PNG only when its pixels changed."""
    try:
        from PIL import Image
        if path.exists():
            with Image.open(path) as existing:
                if existing.size == image.size and existing.convert("RGBA").tobytes() == image.tobytes():
                    return
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path)
    except OSError as error:
        raise ContentError(f"cannot write generated image {path}: {error}") from error


def runtime_image_path(image: str, game_root: Path, output_root: Path) -> Path:
    """Resolve one runtime image reference to its authored or generated PNG."""
    if image.startswith(GENERATED_RESOURCE_PREFIX):
        return output_root / image.removeprefix(GENERATED_RESOURCE_PREFIX)
    return game_root / image


def rectangles_intersect(first: tuple[int, int, int, int],
                         second: tuple[int, int, int, int]) -> bool:
    """Return whether two atlas rectangles overlap with positive area."""
    first_x, first_y, first_width, first_height = first
    second_x, second_y, second_width, second_height = second
    return not (first_x + first_width <= second_x or
                second_x + second_width <= first_x or
                first_y + first_height <= second_y or
                second_y + second_height <= first_y)


def split_free_rectangles(free_rectangles: list[tuple[int, int, int, int]],
                          placed: tuple[int, int, int, int]
                          ) -> list[tuple[int, int, int, int]]:
    """Subtract one placed image from a MaxRects free-rectangle collection."""
    placed_x, placed_y, placed_width, placed_height = placed
    split: list[tuple[int, int, int, int]] = []
    for free in free_rectangles:
        free_x, free_y, free_width, free_height = free
        if not rectangles_intersect(free, placed):
            split.append(free)
            continue
        free_right = free_x + free_width
        free_bottom = free_y + free_height
        placed_right = placed_x + placed_width
        placed_bottom = placed_y + placed_height
        if placed_x > free_x:
            split.append((free_x, free_y, placed_x - free_x, free_height))
        if placed_right < free_right:
            split.append((placed_right, free_y, free_right - placed_right, free_height))
        if placed_y > free_y:
            split.append((free_x, free_y, free_width, placed_y - free_y))
        if placed_bottom < free_bottom:
            split.append((free_x, placed_bottom, free_width, free_bottom - placed_bottom))

    # Overlapping free rectangles are valid, but fully contained rectangles
    # provide no extra placement options and substantially increase work.
    pruned: list[tuple[int, int, int, int]] = []
    for index, candidate in enumerate(split):
        candidate_x, candidate_y, candidate_width, candidate_height = candidate
        contained = False
        for other_index, other in enumerate(split):
            if index == other_index:
                continue
            other_x, other_y, other_width, other_height = other
            if (candidate_x >= other_x and candidate_y >= other_y and
                    candidate_x + candidate_width <= other_x + other_width and
                    candidate_y + candidate_height <= other_y + other_height):
                contained = True
                break
        if not contained and candidate_width > 0 and candidate_height > 0:
            pruned.append(candidate)
    return pruned


def maxrects_layout(items: list[tuple[tuple[int, int, bytes], tuple[str, object]]],
                    width_limit: int) -> tuple[list[dict[str, object]],
                                               dict[tuple[int, int, bytes],
                                                    tuple[int, int, int]]]:
    """Pack images into cropped pages while filling two-dimensional gaps."""
    pages: list[dict[str, object]] = []
    placements: dict[tuple[int, int, bytes], tuple[int, int, int]] = {}
    for item_key, (_, item_image) in items:
        padded_width = item_image.width + RUNTIME_ATLAS_PADDING * 2
        padded_height = item_image.height + RUNTIME_ATLAS_PADDING * 2
        best: tuple[int, int, int, int, int, int] | None = None
        for page_index, page in enumerate(pages):
            for free_x, free_y, free_width, free_height in page["free"]:
                if padded_width > free_width or padded_height > free_height:
                    continue
                new_width = max(int(page["used_width"]), free_x + padded_width)
                new_height = max(int(page["used_height"]), free_y + padded_height)
                area_growth = (new_width * new_height -
                               int(page["used_width"]) * int(page["used_height"]))
                leftover_x = free_width - padded_width
                leftover_y = free_height - padded_height
                score = (area_growth, free_width * free_height - padded_width * padded_height,
                         min(leftover_x, leftover_y), page_index, free_y, free_x)
                if best is None or score < best:
                    best = score
        if best is None:
            page_index = len(pages)
            pages.append({
                "free": [(0, 0, width_limit, RUNTIME_ATLAS_SIZE)],
                "used_width": 0,
                "used_height": 0,
            })
            placed_x = 0
            placed_y = 0
        else:
            _, _, _, page_index, placed_y, placed_x = best
        page = pages[page_index]
        placed = (placed_x, placed_y, padded_width, padded_height)
        page["free"] = split_free_rectangles(page["free"], placed)
        page["used_width"] = max(int(page["used_width"]), placed_x + padded_width)
        page["used_height"] = max(int(page["used_height"]), placed_y + padded_height)
        placements[item_key] = (
            page_index,
            placed_x + RUNTIME_ATLAS_PADDING,
            placed_y + RUNTIME_ATLAS_PADDING,
        )
    return pages, placements


def materialize_runtime_atlases(
        references: list[tuple[dict[str, object], str, str, str]],
        game_root: Path, output_root: Path, directory: str,
        stem: str, prefer_fewer_pages: bool = False) -> tuple[int, int, int]:
    """Pack referenced PNGs into deterministic atlases and intern equal pixels.

    Each reference names its image, source-X and source-Y dictionary fields.
    Existing source rectangles remain valid because their coordinates are
    translated by the packed image's atlas origin.
    """
    try:
        from PIL import Image
    except ImportError as error:
        raise ContentError("Pillow is required to build runtime atlases") from error

    original_references = [
        (owner, image_key, source_x_key, source_y_key,
         expect(owner.get(image_key), str, "runtime atlas image"))
        for owner, image_key, source_x_key, source_y_key in references
    ]
    image_paths = sorted({image for _, _, _, _, image in original_references})
    if not image_paths:
        return 0, 0, 0

    content_key_by_path: dict[str, tuple[int, int, bytes]] = {}
    image_size_by_path: dict[str, tuple[int, int]] = {}
    unique_images: dict[tuple[int, int, bytes], tuple[str, object]] = {}
    for image in image_paths:
        source_path = runtime_image_path(image, game_root, output_root)
        try:
            with Image.open(source_path) as source:
                rgba = source.convert("RGBA")
        except OSError as error:
            raise ContentError(f"cannot read runtime atlas image {source_path}: {error}") from error
        key = (rgba.width, rgba.height, hashlib.sha256(rgba.tobytes()).digest())
        content_key_by_path[image] = key
        image_size_by_path[image] = rgba.size
        unique_images.setdefault(key, (image, rgba))

    image_items = list(unique_images.items())
    for _, (_, image) in image_items:
        padded_width = image.width + RUNTIME_ATLAS_PADDING * 2
        padded_height = image.height + RUNTIME_ATLAS_PADDING * 2
        if padded_width > RUNTIME_ATLAS_SIZE or padded_height > RUNTIME_ATLAS_SIZE:
            raise ContentError(
                f"runtime atlas image is {image.width}x{image.height}, exceeding the "
                f"{RUNTIME_ATLAS_SIZE}x{RUNTIME_ATLAS_SIZE} atlas limit"
            )

    # Greedy MaxRects depends on input order, so try several stable orders and
    # width limits. Score the actual cropped atlas area rather than an assumed
    # full 1024-square page, with a small cost for each cartridge texture.
    orderings = [
        sorted(image_items,
               key=lambda item: (-(item[0][0] * item[0][1]),
                                 -max(item[0][0], item[0][1]), item[1][0])),
        sorted(image_items,
               key=lambda item: (-max(item[0][0], item[0][1]),
                                 -(item[0][0] * item[0][1]), item[1][0])),
        sorted(image_items,
               key=lambda item: (-item[0][1], -item[0][0], item[1][0])),
        sorted(image_items,
               key=lambda item: (-item[0][0], -item[0][1], item[1][0])),
    ]
    minimum_width = max(
        image.width + RUNTIME_ATLAS_PADDING * 2
        for _, (_, image) in image_items)
    trial_widths = list(range(
        minimum_width, RUNTIME_ATLAS_SIZE + 1, RUNTIME_ATLAS_WIDTH_STEP))
    if trial_widths[-1] != RUNTIME_ATLAS_SIZE:
        trial_widths.append(RUNTIME_ATLAS_SIZE)
    candidates = [maxrects_layout(ordering, width)
                  for ordering in orderings for width in trial_widths]
    def candidate_score(candidate: tuple[list[dict[str, object]],
                                         dict[tuple[int, int, bytes], tuple[int, int, int]]]
                        ) -> tuple[int, int]:
        """Score one layout by semantic page preference and stored pixels."""
        candidate_pages = candidate[0]
        stored_area = sum(
            int(page["used_width"]) * int(page["used_height"])
            for page in candidate_pages)
        if prefer_fewer_pages:
            return len(candidate_pages), stored_area
        return stored_area + len(candidate_pages) * RUNTIME_ATLAS_PAGE_PENALTY, \
            len(candidate_pages)

    pages, placement_by_key = min(candidates, key=candidate_score)
    ordered_images = sorted(image_items, key=lambda item: item[1][0])

    atlas_root = output_root / directory
    used_outputs: set[Path] = set()
    for page_index, page in enumerate(pages):
        atlas = Image.new(
            "RGBA", (int(page["used_width"]), int(page["used_height"])), (0, 0, 0, 0))
        for key, (_, image) in ordered_images:
            placed_page, origin_x, origin_y = placement_by_key[key]
            if placed_page == page_index:
                atlas.alpha_composite(image, (origin_x, origin_y))
        relative_output = Path(directory) / f"{stem}-{page_index:03d}.png"
        write_generated_png(output_root / relative_output, atlas)
        used_outputs.add(relative_output)

    if atlas_root.is_dir():
        for existing in atlas_root.glob(f"{stem}-*.png"):
            if existing.relative_to(output_root) not in used_outputs:
                existing.unlink()

    rewritten: set[tuple[int, str]] = set()
    for owner, image_key, source_x_key, source_y_key, image in original_references:
        reference_key = (id(owner), image_key)
        if reference_key in rewritten:
            continue
        rewritten.add(reference_key)
        source_x = integer(owner.get(source_x_key, 0), "runtime atlas source x")
        source_y = integer(owner.get(source_y_key, 0), "runtime atlas source y")
        if image_key == "portrait":
            width = integer(owner.get("portrait_width"), "runtime portrait width")
            height = integer(owner.get("portrait_height"), "runtime portrait height")
        else:
            width = integer(owner.get("width"), "runtime atlas frame width")
            height = integer(owner.get("height"), "runtime atlas frame height")
        image_width, image_height = image_size_by_path[image]
        if (source_x < 0 or source_y < 0 or width <= 0 or height <= 0 or
                source_x + width > image_width or source_y + height > image_height):
            raise ContentError(
                f"runtime frame {source_x},{source_y} {width}x{height} lies outside "
                f"atlas input {image!r} ({image_width}x{image_height})"
            )
        page_index, origin_x, origin_y = placement_by_key[content_key_by_path[image]]
        owner[image_key] = (
            GENERATED_RESOURCE_PREFIX +
            (Path(directory) / f"{stem}-{page_index:03d}.png").as_posix()
        )
        owner[source_x_key] = source_x + origin_x
        owner[source_y_key] = source_y + origin_y

    return len(image_paths), len(unique_images), len(pages)


def background_atlas_references(
        scenes: list[dict[str, object]]) -> list[tuple[dict[str, object], str, str, str]]:
    """Return mutable frame references for every baked scene background chunk."""
    return [
        (expect(item, dict, "runtime background"), "image", "source_x", "source_y")
        for scene in scenes
        for item in expect(scene["background"], list, "runtime background")
    ]


def actor_atlas_references(
        visuals: list[dict[str, object]],
        dialogues: list[dict[str, object]]
        ) -> list[tuple[dict[str, object], str, str, str]]:
    """Return mutable references for actor animation sheets and portraits."""
    references: list[tuple[dict[str, object], str, str, str]] = []
    for visual in visuals:
        for frame_group in expect(visual["frames"], list, "runtime actor frames"):
            for frame in expect(frame_group, list, "runtime actor frame group"):
                if frame is not None:
                    references.append((expect(frame, dict, "runtime actor frame"),
                                       "image", "source_x", "source_y"))
    for dialogue in dialogues:
        for speaker in expect(dialogue["speakers"], list, "runtime dialogue speakers"):
            speaker = expect(speaker, dict, "runtime dialogue speaker")
            if speaker.get("portrait") is not None:
                references.append((speaker, "portrait", "portrait_source_x",
                                   "portrait_source_y"))
    return references


def world_atlas_references(
        scenes: list[dict[str, object]], object_visuals: list[dict[str, object]],
        glyphs: list[dict[str, object]]
        ) -> list[tuple[dict[str, object], str, str, str]]:
    """Return mutable references for scenery, objects, and text glyphs."""
    references: list[tuple[dict[str, object], str, str, str]] = []
    for scene in scenes:
        references.extend(
            (expect(item, dict, "runtime scenery"), "image", "source_x", "source_y")
            for item in expect(scene["scenery"], list, "runtime scenery")
        )
    for visual in object_visuals:
        for frame in expect(visual["frames"], list, "runtime object frames"):
            if frame is not None:
                references.append((expect(frame, dict, "runtime object frame"),
                                   "image", "source_x", "source_y"))
    references.extend(
        (expect(glyph, dict, "runtime glyph"), "image", "x", "y")
        for glyph in glyphs
    )
    return references


def materialize_background_chunks(scenes: list[dict[str, object]], game_root: Path, output_root: Path) -> None:
    """Bake ordered authored tile layers into cullable Vircon background chunks."""
    try:
        from PIL import Image
    except ImportError as error:
        raise ContentError("Pillow is required to build background chunks") from error

    for scene in scenes:
        scene_id = expect(scene["id"], str, "runtime scene id")
        width = integer(scene["width"], "runtime scene width")
        height = integer(scene["height"], "runtime scene height")
        tile_size = integer(scene["tile_size"], "runtime scene tile size")
        terrain = expect(scene["terrain"], list, "runtime terrain")
        map_pixel_width = world_pixel_dimension(width * tile_size)
        map_pixel_height = world_pixel_dimension(height * tile_size)
        map_image = Image.new("RGBA", (map_pixel_width, map_pixel_height), (0, 0, 0, 0))
        image_cache: dict[str, object] = {}
        for placement in terrain:
            placement = expect(placement, dict, "runtime terrain placement")
            image = expect(placement["image"], str, "runtime terrain image")
            if image not in image_cache:
                source_path = game_root / image
                try:
                    with Image.open(source_path) as source:
                        image_cache[image] = source.convert("RGBA")
                except OSError as error:
                    raise ContentError(f"cannot read terrain tile {image}: {error}") from error
            map_image.alpha_composite(
                image_cache[image],
                (world_pixel_coordinate(integer(placement["x"], "runtime terrain x")),
                 world_pixel_coordinate(integer(placement["y"], "runtime terrain y"))),
            )
        background: list[dict[str, object]] = []
        for tile_y in range(0, height, BACKGROUND_CHUNK_TILES_Y):
            for tile_x in range(0, width, BACKGROUND_CHUNK_TILES_X):
                chunk_columns = min(BACKGROUND_CHUNK_TILES_X, width - tile_x)
                chunk_rows = min(BACKGROUND_CHUNK_TILES_Y, height - tile_y)
                logical_width = chunk_columns * tile_size
                logical_height = chunk_rows * tile_size
                logical_x = tile_x * tile_size
                logical_y = tile_y * tile_size
                pixel_x = world_pixel_coordinate(logical_x)
                pixel_y = world_pixel_coordinate(logical_y)
                pixel_right = world_pixel_coordinate(logical_x + logical_width)
                pixel_bottom = world_pixel_coordinate(logical_y + logical_height)
                canvas = map_image.crop((pixel_x, pixel_y, pixel_right, pixel_bottom))
                if canvas.getbbox() is None:
                    continue
                relative_output = Path("backgrounds") / f"{scene_id}-{tile_x:03d}-{tile_y:03d}.png"
                write_generated_png(output_root / relative_output, canvas)
                background.append({
                    "image": GENERATED_RESOURCE_PREFIX + relative_output.as_posix(),
                    "width": pixel_right - pixel_x,
                    "height": pixel_bottom - pixel_y,
                    "logical_width": logical_width,
                    "logical_height": logical_height,
                    "x": logical_x,
                    "y": logical_y,
                })
        scene["background"] = background


def materialize_scenery_strips(scenes: list[dict[str, object]], game_root: Path,
                               output_root: Path) -> None:
    """Split repeated tile runs into reusable bounded-width texture chunks."""
    try:
        from PIL import Image
    except ImportError as error:
        raise ContentError("Pillow is required to build scenery strips") from error

    maximum_repeats: dict[tuple[str, int], int] = {}
    for scene in scenes:
        tile_size = integer(scene["tile_size"], "runtime scene tile size")
        for item in expect(scene["scenery"], list, "runtime scenery"):
            if "repeat_count" not in item:
                continue
            source_image = expect(item["image"], str, "runtime scenery image")
            repeat_count = integer(item["repeat_count"], "runtime scenery repeat count")
            key = (source_image, tile_size)
            maximum_repeats[key] = max(maximum_repeats.get(key, 0), repeat_count)

    generated_strips: dict[tuple[str, int], tuple[Path, int, int]] = {}
    used_outputs: set[Path] = set()
    for scene in scenes:
        expanded_scenery: list[dict[str, object]] = []
        for item in expect(scene["scenery"], list, "runtime scenery"):
            repeat_count = item.pop("repeat_count", None)
            if repeat_count is None:
                expanded_scenery.append(item)
                continue
            repeat_count = integer(repeat_count, "runtime scenery repeat count")
            item.pop("repeat_key", None)
            source_image = expect(item["image"], str, "runtime scenery image")
            tile_size = integer(scene["tile_size"], "runtime scene tile size")
            strip_key = (source_image, tile_size)
            generated_strip = generated_strips.get(strip_key)
            if generated_strip is None:
                source_path = game_root / source_image
                try:
                    with Image.open(source_path) as source:
                        tile = source.convert("RGBA")
                except OSError as error:
                    raise ContentError(f"cannot read scenery tile {source_path}: {error}") from error
                expected_size = (world_pixel_dimension(tile_size),
                                 world_pixel_dimension(tile_size))
                if tile.size != expected_size:
                    raise ContentError(
                        f"tiled occluder image {source_path} is {tile.width}x{tile.height}, expected "
                        f"{expected_size[0]}x{expected_size[1]}"
                    )
                chunk_tiles = min(SCENERY_REPEAT_CHUNK_TILES, maximum_repeats[strip_key])
                strip = Image.new(
                    "RGBA", (chunk_tiles * tile.width, tile.height), (0, 0, 0, 0))
                for column in range(chunk_tiles):
                    strip.alpha_composite(tile, (column * tile.width, 0))
                source_stem = re.sub(r"[^a-zA-Z0-9_-]", "_", Path(source_image).stem)
                source_hash = hashlib.sha256(source_image.encode("utf-8")).hexdigest()[:8]
                relative_output = Path("scenery") / f"{source_stem}-{source_hash}-x{chunk_tiles}.png"
                write_generated_png(output_root / relative_output, strip)
                generated_strip = (relative_output, chunk_tiles, tile.width)
                generated_strips[strip_key] = generated_strip
            relative_output, chunk_tiles, tile_pixel_width = generated_strip
            used_outputs.add(relative_output)
            remaining = repeat_count
            column = 0
            while remaining > 0:
                current_tiles = min(chunk_tiles, remaining)
                chunk = dict(item)
                chunk["image"] = GENERATED_RESOURCE_PREFIX + relative_output.as_posix()
                chunk["source_x"] = 0
                chunk["source_y"] = 0
                chunk["width"] = current_tiles * tile_pixel_width
                chunk["height"] = world_pixel_dimension(tile_size)
                chunk["logical_width"] = current_tiles * tile_size
                chunk["logical_height"] = tile_size
                chunk["x"] = integer(item["x"], "runtime scenery x") + column * tile_size
                expanded_scenery.append(chunk)
                column += current_tiles
                remaining -= current_tiles
        scene["scenery"] = expanded_scenery
    scenery_root = output_root / "scenery"
    if scenery_root.is_dir():
        for existing in scenery_root.glob("*.png"):
            if existing.relative_to(output_root) not in used_outputs:
                existing.unlink()


def materialize_scenery_sheets(scenes: list[dict[str, object]], game_root: Path,
                               output_root: Path) -> None:
    """Pack scene-exclusive static scenery without changing authored objects."""
    try:
        from PIL import Image
    except ImportError as error:
        raise ContentError("Pillow is required to build scenery sheets") from error

    image_scenes: dict[str, set[str]] = {}
    for scene in scenes:
        scene_id = expect(scene["id"], str, "runtime scene id")
        for item in expect(scene["scenery"], list, "runtime scenery"):
            if integer(item.get("state_slot", -1), "runtime scenery state slot") >= 0:
                continue
            image = expect(item["image"], str, "runtime scenery image")
            image_scenes.setdefault(image, set()).add(scene_id)

    used_outputs: set[Path] = set()
    for scene in scenes:
        scene_id = expect(scene["id"], str, "runtime scene id")
        scenery = expect(scene["scenery"], list, "runtime scenery")
        images = sorted({
            expect(item["image"], str, "runtime scenery image")
            for item in scenery
            if integer(item.get("state_slot", -1), "runtime scenery state slot") < 0 and
            len(image_scenes[expect(item["image"], str, "runtime scenery image")]) == 1
        })
        if len(images) < 2:
            continue

        loaded: dict[str, object] = {}
        for image in images:
            if image.startswith(GENERATED_RESOURCE_PREFIX):
                source_path = output_root / image.removeprefix(GENERATED_RESOURCE_PREFIX)
            else:
                source_path = game_root / image
            try:
                with Image.open(source_path) as source:
                    loaded[image] = source.convert("RGBA")
            except OSError as error:
                raise ContentError(f"cannot read scenery image {source_path}: {error}") from error

        placements: dict[str, tuple[int, int]] | None = None
        sheet_width = 0
        sheet_height = 0
        for candidate_width in (256, 512, 1024):
            candidate: dict[str, tuple[int, int]] = {}
            cursor_x = 0
            cursor_y = 0
            row_height = 0
            used_width = 0
            fits = True
            for image in images:
                source = loaded[image]
                if source.width > candidate_width or source.height > 1024:
                    fits = False
                    break
                if cursor_x and cursor_x + source.width > candidate_width:
                    cursor_x = 0
                    cursor_y += row_height
                    row_height = 0
                if cursor_y + source.height > 1024:
                    fits = False
                    break
                candidate[image] = (cursor_x, cursor_y)
                cursor_x += source.width
                row_height = max(row_height, source.height)
                used_width = max(used_width, cursor_x)
            if fits:
                placements = candidate
                sheet_width = used_width
                sheet_height = cursor_y + row_height
                break
        if placements is None or sheet_width <= 0 or sheet_height <= 0:
            continue

        sheet = Image.new("RGBA", (sheet_width, sheet_height), (0, 0, 0, 0))
        for image in images:
            sheet.alpha_composite(loaded[image], placements[image])
        relative_output = Path("scenery-sheets") / f"{scene_id}.png"
        write_generated_png(output_root / relative_output, sheet)
        used_outputs.add(relative_output)
        runtime_image = GENERATED_RESOURCE_PREFIX + relative_output.as_posix()
        for item in scenery:
            authored_image = expect(item["image"], str, "runtime scenery image")
            if authored_image not in placements:
                continue
            item["image"] = runtime_image
            item["source_x"], item["source_y"] = placements[authored_image]

    sheet_root = output_root / "scenery-sheets"
    if sheet_root.is_dir():
        for existing in sheet_root.glob("*.png"):
            if existing.relative_to(output_root) not in used_outputs:
                existing.unlink()


def materialize_character_sheets(visuals: list[dict[str, object]], game_root: Path,
                                 output_root: Path) -> None:
    """Pack each actor's authored frame PNGs into one runtime texture."""
    try:
        from PIL import Image
    except ImportError as error:
        raise ContentError("Pillow is required to build character sheets") from error

    used_outputs: set[Path] = set()
    for visual in visuals:
        source_character = expect(visual["source_character"], str, "runtime actor source_character")
        frame_groups = expect(visual["frames"], list, "runtime actor frames")
        frames = [frame for group in frame_groups for frame in expect(group, list, "runtime actor frame group")
                  if frame is not None]
        unique_frames: dict[str, dict[str, object]] = {}
        for frame_value in frames:
            frame = expect(frame_value, dict, "runtime actor frame")
            image = expect(frame["image"], str, "runtime actor image")
            unique_frames.setdefault(image, frame)

        loaded: dict[str, object] = {}
        for image, frame in unique_frames.items():
            source_path = game_root / image
            try:
                with Image.open(source_path) as source:
                    loaded[image] = source.convert("RGBA")
            except OSError as error:
                raise ContentError(f"cannot read actor frame {source_path}: {error}") from error
            expected_size = (integer(frame["width"], "runtime actor frame width"),
                             integer(frame["height"], "runtime actor frame height"))
            if loaded[image].size != expected_size:
                raise ContentError(
                    f"actor frame {source_path} is {loaded[image].width}x{loaded[image].height}, "
                    f"expected {expected_size[0]}x{expected_size[1]}"
                )
            if loaded[image].width > 1024 or loaded[image].height > 1024:
                raise ContentError(f"actor frame {source_path} exceeds Vircon32's 1024x1024 texture limit")

        placements: dict[str, tuple[int, int]] | None = None
        sheet_width = 0
        sheet_height = 0
        for candidate_width in CHARACTER_SHEET_WIDTHS:
            candidate: dict[str, tuple[int, int]] = {}
            cursor_x = 0
            cursor_y = 0
            row_height = 0
            used_width = 0
            for image, source in loaded.items():
                if cursor_x and cursor_x + source.width > candidate_width:
                    cursor_x = 0
                    cursor_y += row_height
                    row_height = 0
                candidate[image] = (cursor_x, cursor_y)
                cursor_x += source.width
                row_height = max(row_height, source.height)
                used_width = max(used_width, cursor_x)
            candidate_height = cursor_y + row_height
            if candidate_height <= 1024:
                placements = candidate
                sheet_width = used_width
                sheet_height = candidate_height
                break
        if placements is None or sheet_width <= 0 or sheet_height <= 0:
            raise ContentError(
                f"actor tileset {source_character!r} cannot fit in one Vircon32 1024x1024 texture"
            )

        sheet = Image.new("RGBA", (sheet_width, sheet_height), (0, 0, 0, 0))
        for image, source in loaded.items():
            sheet.alpha_composite(source, placements[image])
        source_stem = re.sub(r"[^a-zA-Z0-9_-]", "_", Path(source_character).stem)
        source_hash = hashlib.sha256(source_character.encode("utf-8")).hexdigest()[:8]
        relative_output = Path("characters") / f"{source_stem}-{source_hash}.png"
        write_generated_png(output_root / relative_output, sheet)
        used_outputs.add(relative_output)
        runtime_image = GENERATED_RESOURCE_PREFIX + relative_output.as_posix()
        for frame_value in frames:
            frame = expect(frame_value, dict, "runtime actor frame")
            authored_image = expect(frame["image"], str, "runtime actor image")
            frame["image"] = runtime_image
            frame["source_x"], frame["source_y"] = placements[authored_image]

    character_root = output_root / "characters"
    if character_root.is_dir():
        for existing in character_root.glob("*.png"):
            if existing.relative_to(output_root) not in used_outputs:
                existing.unlink()


def materialize_dialogue_glyph_atlas(dialogues: list[dict[str, object]],
                                     schedules: list[dict[str, object]],
                                     scripts: list[dict[str, object]], game_root: Path,
                                     output_root: Path,
                                     definition_path: Path,
                                     languages: list[dict[str, object]],
                                     translation_variables: dict[str, str],
                                     translation_variants: dict[str, int],
                                     ui_texts: dict[str, str], achievements: list[dict[str, object]]
                                     ) -> tuple[list[dict[str, object]], int, int,
                                                dict[str, object]]:
    """Load a byte-indexed PNG font and encode authored Unicode as CP-1252."""
    try:
        from PIL import Image
    except ImportError as error:
        raise ContentError("Pillow is required to read the dialogue glyph atlas") from error

    definition = expect(load_jsonc(definition_path), dict, str(definition_path))
    if definition.get("format") != "wastesedge-font-v1":
        raise ContentError(
            f"{definition_path}: font format must be 'wastesedge-font-v1'")
    if definition.get("encoding") != "cp1252":
        raise ContentError(f"{definition_path}: font encoding must be 'cp1252'")
    source_name = expect(definition.get("source"), str,
                         f"{definition_path} font source")
    source_path = path_inside(
        game_root, (game_root / source_name).resolve(),
        f"{definition_path} font source")
    if not source_path.is_file():
        raise ContentError(f"{definition_path}: missing font atlas {source_name!r}")

    grid = expect(definition.get("grid"), list, f"{definition_path} grid")
    cell = expect(definition.get("cell"), list, f"{definition_path} cell")
    hotspot = expect(definition.get("hotspot"), list,
                     f"{definition_path} hotspot")
    marker = expect(definition.get("advance_marker"), list,
                    f"{definition_path} advance_marker")
    if len(grid) != 2 or any(isinstance(value, bool) or not isinstance(value, int)
                             for value in grid):
        raise ContentError(f"{definition_path}: grid must be [columns, rows]")
    if grid != [16, 16]:
        raise ContentError(
            f"{definition_path}: a CP-1252 font grid must be [16, 16]")
    if len(cell) != 2 or any(isinstance(value, bool) or not isinstance(value, int)
                             for value in cell):
        raise ContentError(f"{definition_path}: cell must be [width, height]")
    cell_width, cell_height = cell
    glyph_height = integer(definition.get("glyph_height"),
                           f"{definition_path} glyph_height")
    line_height = integer(definition.get("line_height"),
                          f"{definition_path} line_height")
    if (cell_width <= 0 or cell_height <= 1 or glyph_height <= 0 or
            glyph_height >= cell_height or line_height <= 0):
        raise ContentError(
            f"{definition_path}: invalid cell, glyph_height, or line_height")
    if len(hotspot) != 2 or any(isinstance(value, bool) or not isinstance(value, int)
                                for value in hotspot):
        raise ContentError(f"{definition_path}: hotspot must be [x, y]")
    hotspot_x, hotspot_y = hotspot
    if not 0 <= hotspot_x < cell_width or not 0 <= hotspot_y < glyph_height:
        raise ContentError(f"{definition_path}: hotspot lies outside the glyph cell")
    if len(marker) != 4 or any(isinstance(value, bool) or not isinstance(value, int) or
                               value < 0 or value > 255 for value in marker):
        raise ContentError(
            f"{definition_path}: advance_marker must contain four bytes")
    marker_color = tuple(marker)
    try:
        with Image.open(source_path) as source:
            atlas = source.convert("RGBA")
    except OSError as error:
        raise ContentError(f"cannot load dialogue font atlas: {error}") from error
    expected_size = (grid[0] * cell_width, grid[1] * cell_height)
    if atlas.size != expected_size:
        raise ContentError(
            f"{definition_path}: font atlas is {atlas.width}x{atlas.height}, "
            f"expected {expected_size[0]}x{expected_size[1]}")

    runtime_image = source_path.relative_to(game_root).as_posix()
    entries: list[dict[str, object]] = []
    advances: list[int] = []
    for byte in range(256):
        x = (byte % grid[0]) * cell_width
        y = (byte // grid[0]) * cell_height
        markers = [offset for offset in range(cell_width)
                   if atlas.getpixel((x + offset, y + glyph_height)) == marker_color]
        if len(markers) > 1:
            raise ContentError(
                f"{definition_path}: byte 0x{byte:02X} has multiple advance markers")
        advance = markers[0] + 1 if markers else 0
        advances.append(advance)
        entries.append({
            "character": byte,
            "image": runtime_image,
            "x": x,
            "y": y,
            "width": cell_width,
            "height": glyph_height,
            "origin_x": hotspot_x,
            "origin_y": hotspot_y,
            "advance": advance,
        })

    old_glyph_root = output_root / "dialogue"
    if old_glyph_root.is_dir():
        for obsolete in old_glyph_root.glob("glyphs-*.png"):
            obsolete.unlink()

    if advances[0x20] <= 0:
        raise ContentError(f"{definition_path}: the space cell needs an advance marker")

    def encode(text: str) -> list[int]:
        """Encode UTF-8 authoring text as byte-indexed CP-1252 glyph IDs."""
        # Legacy authored lines contain the fallback name literally. Preserve
        # those occurrences as the same runtime token used by gettext $name.
        default_name = translation_variables.get("$name", "")
        if default_name:
            text = re.sub(r"(?<!\w)" + re.escape(default_name) + r"(?!\w)", "\x01", text)
        encoded: list[int] = []
        for character in text:
            if character == "\x01":
                encoded.append(-3)
                continue
            if character in "\r\n":
                encoded.append(-2)
                continue
            if character.isspace():
                encoded.append(-1)
                continue
            try:
                byte = character.encode("cp1252")[0]
            except UnicodeEncodeError as error:
                raise ContentError(
                    f"dialogue font cannot encode {character!r} (U+{ord(character):04X}) "
                    "as CP-1252") from error
            if advances[byte] <= 0:
                raise ContentError(
                    f"dialogue font has no glyph in CP-1252 byte 0x{byte:02X} "
                    f"for {character!r}")
            encoded.append(byte)
        if -3 in encoded and len(encoded) + encoded.count(-3) * 19 > 2048:
            raise ContentError("player-name expansion exceeds 2048 glyphs")
        return encoded

    def resolve_variables(text: str) -> str:
        """Resolve manifest-defined variables and indexed text alternatives."""
        for token, value in translation_variables.items():
            text = text.replace(token, value)

        def select_variant(match: re.Match[str]) -> str:
            token = match.group(1)
            options = match.group(2).split("/")
            if token not in translation_variants:
                raise ContentError(
                    f"translated text uses undefined variant ${token}{{...}}")
            selected = translation_variants[token]
            if selected >= len(options):
                raise ContentError(
                    f"translation variant {token} selects {selected}, but text has "
                    f"only {len(options)} alternatives")
            return options[selected]

        text = re.sub(r"\$([A-Za-z][A-Za-z0-9_]*)\s*\{([^}]*)\}",
                      select_variant, text)
        unresolved = re.search(r"\$[A-Za-z][A-Za-z0-9_]*", text)
        if unresolved:
            raise ContentError(
                f"translated text contains unresolved variable {unresolved.group(0)!r}")
        return text

    messages: list[str] = []
    # The same rendered English text can require distinct lookup fragments in
    # legacy catalogs, so its translation recipe is part of the cache key.
    message_ids: dict[tuple[str, tuple[str, ...] | None], int] = {}
    localized_glyphs: list[list[list[int]]] = [[] for _ in languages]
    resolved_catalogs: list[dict[str, str]] = []
    normalized_catalogs: list[dict[str, str]] = []
    for language_index, language in enumerate(languages):
        resolved_catalog: dict[str, str] = {}
        normalized_catalog: dict[str, str] = {}
        if language_index > 0:
            catalog = expect(language["catalog"], dict, "language catalog")
            for source, translated in catalog.items():
                resolved_source = resolve_variables(str(source))
                previous = resolved_catalog.get(resolved_source)
                if previous is not None and previous != translated:
                    raise ContentError(
                        f"language {language['id']} has conflicting translations "
                        f"after resolving {resolved_source!r}")
                resolved_catalog[resolved_source] = str(translated)
                normalized_source = normalize_gettext_whitespace(resolved_source)
                normalized_translation = normalize_gettext_whitespace(
                    str(translated))
                previous = normalized_catalog.get(normalized_source)
                if previous is not None and previous != normalized_translation:
                    raise ContentError(
                        f"language {language['id']} has conflicting translations "
                        f"after normalizing whitespace in {resolved_source!r}")
                normalized_catalog[normalized_source] = normalized_translation
        resolved_catalogs.append(resolved_catalog)
        normalized_catalogs.append(normalized_catalog)

    def translated_piece(language_index: int, text: str) -> str | None:
        """Look up one legacy gettext fragment for a compiled display string."""
        language = languages[language_index]
        catalog = expect(language["catalog"], dict, "language catalog")
        catalog_text = catalog.get(text)
        if catalog_text is None:
            catalog_text = resolved_catalogs[language_index].get(
                resolve_variables(text))
        if catalog_text is None:
            catalog_text = normalized_catalogs[language_index].get(
                normalize_gettext_whitespace(resolve_variables(text)))
        if catalog_text is None:
            # A standalone variable is content supplied by the game, not a
            # translatable gettext fragment.  It can appear between two
            # translated fragments in legacy dialogue (for example, a player
            # name in the opening scene).
            variable = re.fullmatch(r"\$[A-Za-z][A-Za-z0-9_]*(?:\s*\{[^}]*\})?", text)
            if variable is not None:
                return resolve_variables(text)
            return None
        return resolve_variables(expect(catalog_text, str, "catalog translation"))

    def register(text: str, translation_parts: object = None) -> tuple[list[int], int]:
        """Register one English msgid and compile every available translation."""
        english = resolve_variables(text)
        parts: list[str] | None = None
        if translation_parts is not None:
            parts = [expect(part, str, "translation part")
                     for part in expect(translation_parts, list, "translation_parts")]
            if resolve_variables("".join(parts)) != english:
                raise ContentError(
                    f"translation_parts do not reconstruct text {text!r}")
        message_key = (english, tuple(parts) if parts is not None else None)
        existing = message_ids.get(message_key)
        if existing is not None:
            return encode(english), existing
        message = len(messages)
        message_ids[message_key] = message
        messages.append(english)
        for language_index, language in enumerate(languages):
            translated = english
            if language_index > 0:
                if parts is None:
                    catalog_text = translated_piece(language_index, text)
                else:
                    translated_parts = [translated_piece(language_index, part)
                                        for part in parts]
                    catalog_text = (None if any(part is None for part in translated_parts)
                                    else "".join(translated_parts))
                if catalog_text is None:
                    language["fallback"] = int(language["fallback"]) + 1
                else:
                    translated = catalog_text
                    language["matched"] = int(language["matched"]) + 1
            localized_glyphs[language_index].append(
                encode(resolve_variables(translated)))
        return encode(english), message

    for dialogue in dialogues:
        for speaker in dialogue["speakers"]:
            speaker["name_glyphs"], speaker["name_message"] = register(
                str(speaker["name"]))
        for node in dialogue["nodes"]:
            node["text_glyphs"], node["text_message"] = register(
                str(node["text"]), node.get("translation_parts"))
            for choice in node["choices"]:
                choice["text_glyphs"], choice["text_message"] = register(
                    str(choice["text"]), choice.get("translation_parts"))
    for schedule in schedules:
        speech = schedule.get("speech")
        if speech is not None:
            registered = [register(str(line)) for line in speech["lines"]]
            speech["line_glyphs"] = [item[0] for item in registered]
            speech["line_messages"] = [item[1] for item in registered]
    for script in scripts:
        speech = script.get("speech")
        if speech is not None:
            registered = [register(str(line)) for line in speech["lines"]]
            speech["line_glyphs"] = [item[0] for item in registered]
            speech["line_messages"] = [item[1] for item in registered]
    for achievement in achievements:
        for field in ("title", "description"):
            achievement[field + "_glyphs"], achievement[field + "_message"] = register(achievement[field])
    ui_messages = [register(ui_texts[role])[1] for role in UI_TEXT_ROLES]
    for language in languages:
        language["name_glyphs"] = encode(str(language["name"]))
    localization = {
        "languages": languages,
        "messages": messages,
        "glyphs": localized_glyphs,
        "ui_messages": ui_messages,
        "default_player_name": translation_variables.get("$name", "Player"),
    }
    return entries, advances[0x20], line_height, localization


def collect_runtime_resources(scenes: list[dict[str, object]], visuals: list[dict[str, object]],
                              object_visuals: list[dict[str, object]],
                              dialogues: list[dict[str, object]], glyphs: list[dict[str, object]],
                              extra_images: list[str] | None = None) -> list[str]:
    """Return image references in exactly the order supplied to the ROM builder."""
    resources: set[str] = set()
    for scene in scenes:
        for item in expect(scene["background"], list, "runtime background"):
            resources.add(expect(item["image"], str, "runtime background image"))
        for item in expect(scene["scenery"], list, "runtime scenery"):
            resources.add(expect(item["image"], str, "runtime scenery image"))
    for visual in visuals:
        frames = expect(visual["frames"], list, "runtime actor frames")
        for frame in frames[0] + frames[1]:
            if frame is not None:
                resources.add(expect(frame["image"], str, "runtime actor image"))
    for visual in object_visuals:
        for frame in expect(visual["frames"], list, "runtime object frames"):
            if frame is not None:
                resources.add(expect(frame["image"], str, "runtime object image"))
    for dialogue in dialogues:
        for speaker in expect(dialogue["speakers"], list, "runtime dialogue speakers"):
            portrait = speaker.get("portrait")
            if portrait is not None:
                resources.add(expect(portrait, str, "runtime dialogue portrait"))
    for glyph in glyphs:
        resources.add(expect(glyph["image"], str, "runtime dialogue glyph atlas"))
    if extra_images is not None:
        resources.update(extra_images)
    return (sorted(path for path in resources if not path.startswith(GENERATED_RESOURCE_PREFIX)) +
            sorted(path for path in resources if path.startswith(GENERATED_RESOURCE_PREFIX)))


def scene_tiles(map_path: Path, document: dict[str, object], game_root: Path) -> dict[int, dict[str, object]]:
    """Resolve collection-tile GIDs into compiler-friendly metadata."""
    result: dict[int, dict[str, object]] = {}
    for entry in expect(document.get("tilesets", []), list, f"{map_path}.tilesets"):
        entry = expect(entry, dict, f"{map_path}.tilesets entry")
        first_gid = expect(entry.get("firstgid"), int, f"{map_path} tileset firstgid")
        source = expect(entry.get("source"), str, f"{map_path} tileset source")
        tileset_path = path_inside(game_root, (map_path.parent / source).resolve(), f"{map_path} tileset source")
        tileset = expect(load_jsonc(tileset_path), dict, str(tileset_path))
        for tile in expect(tileset.get("tiles", []), list, f"{tileset_path}.tiles"):
            tile = expect(tile, dict, f"{tileset_path} tile")
            image = tile.get("image")
            if image is None:
                continue
            image = expect(image, str, f"{tileset_path} tile image")
            image_path = path_inside(game_root, (tileset_path.parent / image).resolve(), f"{tileset_path} tile image")
            pixel_width, pixel_height = world_tile_pixel_dimensions(
                tile, image_path, f"{tileset_path}: tile image {image!r}")
            result[first_gid + expect(tile.get("id"), int, f"{tileset_path} tile id")] = {
                "image": image_path.relative_to(game_root).as_posix(),
                "imagewidth": expect(tile.get("imagewidth"), int, f"{tileset_path} tile imagewidth"),
                "imageheight": expect(tile.get("imageheight"), int, f"{tileset_path} tile imageheight"),
                "pixel_width": pixel_width,
                "pixel_height": pixel_height,
                "properties": properties(tile.get("properties"), f"{tileset_path} tile"),
            }
    return result


def character_tileset_tiles(tileset_path: Path, game_root: Path) -> list[dict[str, object]]:
    """Resolve a standalone character collection tileset without map GIDs."""
    tileset_path = path_inside(game_root, tileset_path.resolve(), "actor visual tileset")
    if not tileset_path.is_file():
        raise ContentError(f"missing actor visual tileset: {tileset_path}")
    document = expect(load_jsonc(tileset_path), dict, str(tileset_path))
    if document.get("type") != "tileset":
        raise ContentError(f"{tileset_path}: expected a Tiled tileset")
    result: list[dict[str, object]] = []
    for raw_tile in expect(document.get("tiles", []), list, f"{tileset_path}.tiles"):
        tile = expect(raw_tile, dict, f"{tileset_path} tile")
        image = expect(tile.get("image"), str, f"{tileset_path} tile image")
        image_path = path_inside(
            game_root, (tileset_path.parent / image).resolve(),
            f"{tileset_path} tile image")
        if not image_path.is_file():
            raise ContentError(f"{tileset_path}: missing tile image {image!r}")
        pixel_width, pixel_height = world_tile_pixel_dimensions(
            tile, image_path, f"{tileset_path}: tile image {image!r}")
        result.append({
            "image": image_path.relative_to(game_root).as_posix(),
            "imagewidth": expect(tile.get("imagewidth"), int,
                                 f"{tileset_path} tile imagewidth"),
            "imageheight": expect(tile.get("imageheight"), int,
                                  f"{tileset_path} tile imageheight"),
            "pixel_width": pixel_width,
            "pixel_height": pixel_height,
            "properties": properties(tile.get("properties"), f"{tileset_path} tile"),
        })
    if not result:
        raise ContentError(f"{tileset_path}: actor visual tileset has no images")
    return result


def integer(value: object, description: str) -> int:
    return expect(value, int, description)


def runtime_dialogues(dialogue_paths: list[Path], script_paths: list[Path], entities: set[str],
                      game_root: Path, script_index: dict[str, int],
                      music_index: dict[str, int],
                      cutscene_image_index: dict[str, int]) -> tuple[list[dict[str, object]], dict[str, str], list[str]]:
    """Compile dialogue nodes, choices, and their deliberately small effects."""
    dialogues: list[dict[str, object]] = []
    flags: set[str] = set()
    for path in dialogue_paths:
        document = expect(load_jsonc(path), dict, str(path))
        dialogue_id = identifier(document.get("id"), f"{path} dialogue id")
        raw_speakers = dialogue_speakers(document, path, entities, game_root)
        entity_index = {entity_id: index
                        for index, entity_id in enumerate(sorted(entities))}
        for speaker in raw_speakers:
            speaker["entity_index"] = (-1 if speaker["entity"] is None else
                                       entity_index[str(speaker["entity"])])
        speaker_index = {str(speaker["id"]): index for index, speaker in enumerate(raw_speakers)}
        speaker_roles = {str(speaker["id"]): str(speaker["role"]) for speaker in raw_speakers}
        raw_nodes = expect(document.get("nodes"), list, f"{path}.nodes")
        if not raw_nodes:
            raise ContentError(f"{path}: dialogue must contain at least one node")
        node_index = {identifier(expect(node, dict, f"{path}.node").get("id"), f"{path} node id"): index
                      for index, node in enumerate(raw_nodes)}
        nodes_by_id = {str(node["id"]): node for node in raw_nodes}
        start_actions = dialogue_actions(document.get("start_actions", []), f"{path} start_actions")
        for action in start_actions:
            flags.add(str(action["flag"]))
        choices_owner: list[int] = []
        for index, raw_node in enumerate(raw_nodes):
            node = expect(raw_node, dict, f"{path}.node")
            raw_choices = node.get("choices", [])
            if isinstance(raw_choices, str):
                choices_owner.append(node_index[identifier(
                    raw_choices, f"{path} node choices reference")])
            else:
                choices_owner.append(index)
        starts = dialogue_start_cases(document, path, set(node_index))
        for start in starts:
            if start["flag"] is not None:
                flags.add(str(start["flag"]))
            for condition in start["conditions"]:
                flags.add(str(condition["flag"]))
        nodes: list[dict[str, object]] = []
        compiled_choices: dict[int, list[dict[str, object]]] = {}
        for index, raw_node in enumerate(raw_nodes):
            node = expect(raw_node, dict, f"{path}.node")
            owner = choices_owner[index]
            if owner not in compiled_choices:
                owner_node = expect(raw_nodes[owner], dict, f"{path}.node")
                owner_choices: list[dict[str, object]] = []
                for raw_choice in expect(owner_node.get("choices", []), list, f"{path} choices"):
                    choice = expect(raw_choice, dict, f"{path} choice")
                    conditions = dialogue_conditions(
                        choice.get("when"), f"{path} choice condition")
                    for condition in conditions:
                        flags.add(str(condition["flag"]))
                    actions = dialogue_actions(choice.get("actions", []), f"{path} choice actions")
                    for action in actions:
                        flags.add(str(action["flag"]))
                    text, translation_parts = dialogue_choice_text(
                        choice, nodes_by_id, speaker_roles, f"{path} node {owner_node['id']} choice")
                    owner_choices.append({
                        "achievement_events": choice.get("achievement_events", []),
                        "text": text,
                        "translation_parts": translation_parts,
                        "next": node_index[identifier(choice.get("next"), f"{path} choice next")],
                        "actions": actions,
                        "conditions": conditions,
                        "repeatable": bool(choice.get("repeatable", False)),
                    })
                compiled_choices[owner] = owner_choices
            choices = compiled_choices[owner]
            actions = dialogue_actions(node.get("actions", []), f"{path} node actions")
            for action in actions:
                flags.add(str(action["flag"]))
            responses = []
            for response in node.get("responses", []):
                conditions = dialogue_conditions(response.get("when"), f"{path} response when")
                for condition in conditions:
                    flags.add(str(condition["flag"]))
                responses.append({"node": node_index[response["node"]], "conditions": conditions,
                                  "repeatable": int(response.get("repeatable", False))})
            explicit_next = node.get("next")
            if explicit_next is not None:
                next_node = node_index[identifier(explicit_next, f"{path} node next")]
            elif choices or responses or node.get("end", False):
                next_node = -1
            else:
                next_node = index + 1 if index + 1 < len(raw_nodes) else -1
            speaker_id = identifier(node.get("speaker"), f"{path} node speaker")
            node_presentation = node.get("presentation")
            node_presentations = {None: -1, "panel": 0, "map_balloon": 1, "notice": 3, "ambient": 4}
            if not isinstance(node_presentation, (str, type(None))) or node_presentation not in node_presentations:
                raise ContentError(f"{path}: unsupported node presentation {node_presentation!r}")
            if node_presentation in ("notice", "map_balloon", "ambient") and choices:
                raise ContentError(f"{path}: {node_presentation} nodes cannot have choices")
            auto_advance_frames = integer(
                node.get("auto_advance_frames", 0),
                f"{path} node auto_advance_frames")
            if auto_advance_frames < 0:
                raise ContentError(
                    f"{path}: auto_advance_frames cannot be negative")
            if node_presentation == "ambient" and (
                    next_node >= 0 or auto_advance_frames <= 0 or
                    node.get("on_end") is not None or document.get("on_end") is not None or
                    node.get("hold_at_end", False) is not False or
                    raw_speakers[speaker_index[speaker_id]]["entity_index"] < 0):
                raise ContentError(
                    f"{path}: ambient nodes must be terminal, have a positive duration, "
                    "an actor speaker, no held ending, and no completion script")
            hold_at_end = expect(node.get("hold_at_end", False), bool,
                                 f"{path} node hold_at_end")
            if hold_at_end and auto_advance_frames <= 0:
                raise ContentError(
                    f"{path}: hold_at_end requires positive auto_advance_frames")
            music_id = node.get("music")
            if music_id is None:
                music_track = -1
            else:
                music_id = identifier(music_id, f"{path} node music")
                if music_id not in music_index:
                    raise ContentError(f"{path}: unknown music track {music_id!r}")
                music_track = music_index[music_id]
            nodes.append({
                "achievement_events": node.get("achievement_events", []),
                "text": expect(node.get("text"), str, f"{path} node text"),
                "translation_parts": node.get("translation_parts"),
                "speaker": speaker_index[speaker_id],
                "presentation_mode": node_presentations[node_presentation],
                "choices": choices,
                "actions": actions,
                "responses": responses,
                "choices_owner": owner if choices else -1,
                "next": next_node,
                "auto_advance_frames": auto_advance_frames,
                "hold_at_end": int(hold_at_end),
                "music_track": music_track,
                "music_delay_frames": integer(
                    node.get("music_delay_frames", 0),
                    f"{path} node music_delay_frames"),
                "music_fade_out_frames": integer(
                    node.get("music_fade_out_frames", 0),
                    f"{path} node music_fade_out_frames"),
                "cutscene_finish_ranges": int(expect(
                    node.get("cutscene_finish_ranges", False), bool,
                    f"{path} node cutscene_finish_ranges")),
                "on_end": (-1 if node.get("on_end") is None else
                           script_index[identifier(node.get("on_end"),
                                                   f"{path} node on_end")]),
            })
        presentation = document.get("presentation", "panel")
        if isinstance(presentation, dict) and any(node["presentation_mode"] != -1 for node in nodes):
            raise ContentError(f"{path}: cutscene nodes cannot override presentation")
        presentation_mode = 0
        cutscene_layers: list[dict[str, object]] = []
        text_mode = 0
        text_x = text_y = text_width = text_bottom = text_rate = 0
        background_color = 0
        fade_in_frames = 0
        if isinstance(presentation, str):
            if presentation == "panel":
                presentation_mode = 0
            elif presentation == "map_balloon":
                presentation_mode = 1
            else:
                raise ContentError(
                    f"{path}: unsupported dialogue presentation {presentation!r}")
        else:
            presentation = expect(presentation, dict, f"{path} presentation")
            if presentation.get("type") != "cutscene":
                raise ContentError(f"{path}: presentation type must be 'cutscene'")
            presentation_mode = 2
            fade_in_frames = integer(
                presentation.get("fade_in_frames", 0),
                f"{path} cutscene fade_in_frames")
            if fade_in_frames < 0:
                raise ContentError(f"{path}: cutscene fade_in_frames cannot be negative")
            background = presentation.get("background")
            if background is not None:
                background_color = rgb_color(background, f"{path} cutscene background")
            raw_text = expect(presentation.get("text", {}), dict,
                              f"{path} cutscene text")
            text_kind = raw_text.get("mode", "none")
            text_modes = {"none": 0, "bubble": 1, "typeover": 2, "scroll": 3}
            if text_kind not in text_modes:
                raise ContentError(f"{path}: unsupported cutscene text mode {text_kind!r}")
            text_mode = text_modes[str(text_kind)]
            text_x = integer(
                raw_text.get("x", -1 if text_kind == "bubble" else 0),
                f"{path} cutscene text x")
            text_y = integer(raw_text.get("y", 0), f"{path} cutscene text y")
            text_width = integer(raw_text.get("width", 500),
                                 f"{path} cutscene text width")
            text_bottom = integer(raw_text.get("bottom", 360),
                                  f"{path} cutscene text bottom")
            text_rate = integer(raw_text.get("rate", 1), f"{path} cutscene text rate")
            if text_rate <= 0:
                raise ContentError(f"{path}: cutscene text rate must be positive")
            for layer_number, raw_layer in enumerate(expect(
                    presentation.get("layers", []), list,
                    f"{path} cutscene layers")):
                layer = expect(raw_layer, dict,
                               f"{path} cutscene layer {layer_number}")
                raw_images = layer.get("images", layer.get("image"))
                if isinstance(raw_images, str):
                    raw_images = [raw_images]
                raw_images = expect(raw_images, list,
                                    f"{path} cutscene layer images")
                images: list[int] = []
                for raw_image in raw_images:
                    image_id = identifier(raw_image, f"{path} cutscene layer image")
                    if image_id not in cutscene_image_index:
                        raise ContentError(
                            f"{path}: unknown cutscene image {image_id!r}")
                    images.append(cutscene_image_index[image_id])
                if not images:
                    raise ContentError(f"{path}: cutscene layer needs an image")
                first_node_id = identifier(layer.get("from_node", raw_nodes[0]["id"]),
                                           f"{path} cutscene layer from_node")
                last_node_id = identifier(layer.get("to_node", raw_nodes[-1]["id"]),
                                          f"{path} cutscene layer to_node")
                if first_node_id not in node_index or last_node_id not in node_index:
                    raise ContentError(f"{path}: cutscene layer refers to an unknown node")
                first_node = node_index[first_node_id]
                last_node = node_index[last_node_id]
                if first_node > last_node:
                    raise ContentError(f"{path}: cutscene layer node range is reversed")
                # A layer spanning several nodes represents one continuous
                # visual by default. Resetting its animation and alpha at every
                # caption boundary produces an unintended flash.
                default_clock = "range" if first_node != last_node else "node"
                clock = layer.get("clock", default_clock)
                clock_modes = {"node": 0, "sequence": 1, "range": 2}
                if clock not in clock_modes:
                    raise ContentError(
                        f"{path}: cutscene layer clock must be node, sequence, or range")
                tracks: dict[str, list[dict[str, int]]] = {}
                for track_name in ("x", "y", "alpha"):
                    keyframes: list[dict[str, int]] = []
                    previous_frame = -1
                    for raw_keyframe in expect(
                            layer.get(f"{track_name}_keyframes", []), list,
                            f"{path} cutscene {track_name}_keyframes"):
                        keyframe = expect(
                            raw_keyframe, dict,
                            f"{path} cutscene {track_name}_keyframe")
                        frame = integer(
                            keyframe.get("frame"),
                            f"{path} cutscene {track_name}_keyframe frame")
                        value = integer(
                            keyframe.get(track_name),
                            f"{path} cutscene {track_name}_keyframe {track_name}")
                        if frame < 0 or frame <= previous_frame:
                            raise ContentError(
                                f"{path}: cutscene {track_name}_keyframes must "
                                "have increasing frames")
                        if track_name == "alpha" and not 0 <= value <= 255:
                            raise ContentError(
                                f"{path}: cutscene alpha keyframe must be 0 through 255")
                        previous_frame = frame
                        keyframes.append({"frame": frame, "value": value})
                    tracks[track_name] = keyframes
                frame_delay = integer(layer.get("frame_delay", 0),
                                      f"{path} cutscene frame_delay")
                wrap_delay = integer(layer.get("wrap_x_delay", 0),
                                     f"{path} cutscene wrap_x_delay")
                wrap_step = integer(layer.get("wrap_x_step", 1),
                                    f"{path} cutscene wrap_x_step")
                if "fade_in_frames" in layer and "alpha_frames" in layer:
                    raise ContentError(
                        f"{path}: use only fade_in_frames or legacy alpha_frames")
                alpha_frames = integer(
                    layer.get("fade_in_frames", layer.get("alpha_frames", 0)),
                    f"{path} cutscene fade_in_frames")
                if frame_delay < 0 or wrap_delay < 0 or alpha_frames < 0:
                    raise ContentError(f"{path}: cutscene timing values cannot be negative")
                if len(images) > 1 and frame_delay <= 0:
                    raise ContentError(
                        f"{path}: animated cutscene layer needs positive frame_delay")
                cutscene_layers.append({
                    "images": images,
                    "x_keyframes": tracks["x"],
                    "y_keyframes": tracks["y"],
                    "alpha_keyframes": tracks["alpha"],
                    "first_node": first_node,
                    "last_node": last_node,
                    "x": integer(layer.get("x", 0), f"{path} cutscene layer x"),
                    "y": integer(layer.get("y", 0), f"{path} cutscene layer y"),
                    "clock_mode": clock_modes[str(clock)],
                    "frame_delay": frame_delay,
                    "wrap_delay": wrap_delay,
                    "wrap_step": wrap_step,
                    "alpha_frames": alpha_frames,
                })
            for node_number, (node, raw_node) in enumerate(zip(nodes, raw_nodes)):
                raw_node = expect(raw_node, dict, f"{path}.node")
                node_text = expect(raw_node.get("cutscene_text", raw_text), dict,
                                   f"{path} node cutscene_text")
                node_text_kind = node_text.get("mode", text_kind)
                if node_text_kind not in text_modes:
                    raise ContentError(
                        f"{path}: unsupported node cutscene text mode {node_text_kind!r}")
                node["cutscene_text_mode"] = text_modes[str(node_text_kind)]
                node["cutscene_text_x"] = integer(
                    node_text.get("x", text_x), f"{path} node cutscene text x")
                node["cutscene_text_y"] = integer(
                    node_text.get("y", text_y), f"{path} node cutscene text y")
                node["cutscene_text_width"] = integer(
                    node_text.get("width", text_width),
                    f"{path} node cutscene text width")
                node["cutscene_text_bottom"] = integer(
                    node_text.get("bottom", text_bottom),
                    f"{path} node cutscene text bottom")
                node["cutscene_text_rate"] = integer(
                    node_text.get("rate", text_rate),
                    f"{path} node cutscene text rate")
                node["cutscene_text_hold"] = integer(
                    node_text.get("hold_frames", 0),
                    f"{path} node cutscene text hold_frames")
                node["cutscene_text_shadow"] = int(expect(
                    node_text.get("shadow", raw_text.get("shadow", False)), bool,
                    f"{path} node cutscene text shadow"))
                if node["cutscene_text_rate"] <= 0 or node["cutscene_text_hold"] < 0:
                    raise ContentError(
                        f"{path}: cutscene text rate must be positive and hold_frames non-negative")
        for node in nodes:
            node.setdefault("cutscene_text_mode", text_mode)
            node.setdefault("cutscene_text_x", text_x)
            node.setdefault("cutscene_text_y", text_y)
            node.setdefault("cutscene_text_width", text_width)
            node.setdefault("cutscene_text_bottom", text_bottom)
            node.setdefault("cutscene_text_rate", text_rate)
            node.setdefault("cutscene_text_hold", 0)
            node.setdefault("cutscene_text_shadow", 0)
            if node["music_delay_frames"] < 0 or node["music_fade_out_frames"] < 0:
                raise ContentError(f"{path}: node music timing cannot be negative")
        dialogues.append({
            "id": dialogue_id,
            "start_actions": start_actions,
            "starts": [{
                "node": node_index[str(start["node"])],
                "flag": start["flag"],
                "value": start["value"],
                "conditions": start["conditions"],
            } for start in starts],
            "on_end": (-1 if document.get("on_end") is None else
                       script_index[identifier(document.get("on_end"), f"{path} on_end")]),
            "speakers": raw_speakers,
            "nodes": nodes,
            "presentation_mode": presentation_mode,
            "cutscene_layers": cutscene_layers,
            "text_mode": text_mode,
            "text_x": text_x,
            "text_y": text_y,
            "text_width": text_width,
            "text_bottom": text_bottom,
            "text_rate": text_rate,
            "background_color": background_color,
            "fade_in_frames": fade_in_frames,
        })
    dialogues.sort(key=lambda item: str(item["id"]))
    dialogue_ids = {str(item["id"]) for item in dialogues}
    script_dialogues: dict[str, str] = {}
    for path in script_paths:
        document = expect(load_jsonc(path), dict, str(path))
        script_id = identifier(document.get("id"), f"{path} script id")
        for action in expect(document.get("actions"), list, f"{path}.actions"):
            action = expect(action, dict, f"{path} action")
            if action.get("op") == "set":
                flags.add(identifier(action.get("flag"), f"{path} script flag"))
            if action.get("op") == "show_dialogue":
                dialogue_id = identifier(action.get("dialogue"), f"{path} dialogue")
                if dialogue_id not in dialogue_ids:
                    raise ContentError(f"{path}: unknown dialogue {dialogue_id!r}")
                script_dialogues[script_id] = dialogue_id
                break
    flag_index = {flag: index for index, flag in enumerate(sorted(flags))}
    converted_choice_lists: set[int] = set()
    for dialogue in dialogues:
        for action in dialogue["start_actions"]:
            action["flag"] = flag_index[str(action["flag"])]
        for start in dialogue["starts"]:
            if start["flag"] is not None:
                start["flag"] = flag_index[str(start["flag"])]
            for condition in start["conditions"]:
                condition["flag"] = flag_index[str(condition["flag"])]
        for node in dialogue["nodes"]:
            for action in node["actions"]:
                action["flag"] = flag_index[str(action["flag"])]
            for response in node["responses"]:
                for condition in response["conditions"]:
                    condition["flag"] = flag_index[str(condition["flag"])]
            choice_list_identity = id(node["choices"])
            if choice_list_identity in converted_choice_lists:
                continue
            converted_choice_lists.add(choice_list_identity)
            for choice in node["choices"]:
                for condition in choice["conditions"]:
                    condition["flag"] = flag_index[str(condition["flag"])]
                for action in choice["actions"]:
                    action["flag"] = flag_index[str(action["flag"])]
    return dialogues, script_dialogues, sorted(flags)


def runtime_schedules(schedules: dict[str, dict[str, object]],
                      entity_definitions: dict[str, dict[str, object]],
                      scenes: list[dict[str, object]]) -> list[dict[str, object]]:
    entity_index = {entity_id: index for index, entity_id in enumerate(sorted(entity_definitions))}
    scene_index = {str(scene["id"]): index for index, scene in enumerate(scenes)}
    object_index = {
        (str(scene["id"]), str(item["id"])): item
        for scene in scenes for item in scene["scenery"] if "id" in item
    }
    facing_index = {"north": 0, "south": 1, "west": 2, "east": 3}
    operation_index = {"move": 0, "place": 1, "wait": 2,
                       "set_object_state": 3, "toggle_object_state": 4,
                       "speak": 5, "jump": 6, "random_jump": 7,
                       "restore_actor_state": 8, "place_random": 9, "face": 10}
    schedule_index = {schedule_id: index for index, schedule_id in enumerate(sorted(schedules))}
    result: list[dict[str, object]] = []
    for schedule_id in sorted(schedules):
        schedule = schedules[schedule_id]
        authored_speech = schedule["speech"]
        ambient_lines = ([] if authored_speech is None else
                         list(authored_speech["lines"]))
        speech_lines = list(ambient_lines)
        labels = {
            str(step["label"]): index
            for index, step in enumerate(schedule["steps"])
            if "label" in step
        }
        branches: list[int] = []
        positions: list[tuple[int, int, int, int]] = []
        steps: list[tuple[int, int, int, int, int, int, int, int, int]] = []
        for step_number, step in enumerate(schedule["steps"]):
            operation = str(step["op"])
            delay_min = int(step["delay_min"])
            delay_max = int(step["delay_max"])
            if operation == "wait":
                steps.append((operation_index[operation], -1, 0, 0, 0,
                              delay_min, delay_max, -1, -1))
                continue
            if operation == "speak":
                text = str(step["text"])
                if text not in speech_lines:
                    speech_lines.append(text)
                steps.append((operation_index[operation], -1, 0, 0, 0,
                              delay_min, delay_max, speech_lines.index(text),
                              int(step["duration"])))
                continue
            if operation == "jump":
                steps.append((operation_index[operation], -1, 0, 0, 0,
                              delay_min, delay_max, labels[str(step["target"])], 0))
                continue
            if operation == "random_jump":
                first_branch = len(branches)
                branches.extend(labels[str(target)] for target in step["targets"])
                steps.append((operation_index[operation], -1, 0, 0, 0,
                              delay_min, delay_max, first_branch,
                              len(step["targets"])))
                continue
            if operation == "restore_actor_state":
                steps.append((operation_index[operation], -1, 0, 0, 0,
                              delay_min, delay_max, -1, -1))
                continue
            if operation == "face":
                steps.append((operation_index[operation], -1, 0, 0,
                              facing_index[str(step["facing"])],
                              delay_min, delay_max, -1, -1))
                continue
            scene_id = str(step["scene"])
            if scene_id not in scene_index:
                raise ContentError(
                    f"schedule {schedule_id!r} step {step_number} refers to unknown scene {scene_id!r}")
            if operation == "place_random":
                scene = scenes[scene_index[scene_id]]
                first_position = len(positions)
                for position_number, position in enumerate(step["positions"]):
                    x = int(position["x"])
                    y = int(position["y"])
                    if x < 0 or y < 0 or x >= int(scene["width"]) or y >= int(scene["height"]):
                        raise ContentError(
                            f"schedule {schedule_id!r} step {step_number} position "
                            f"{position_number} ({x}, {y}) is outside scene {scene_id!r}")
                    positions.append((scene_index[scene_id], x, y,
                                      facing_index[str(position["facing"])]))
                steps.append((operation_index[operation], scene_index[scene_id], 0, 0, 0,
                              delay_min, delay_max, first_position,
                              len(step["positions"])))
                continue
            if operation in {"move", "place"}:
                scene = scenes[scene_index[scene_id]]
                x = int(step["x"])
                y = int(step["y"])
                if x < 0 or y < 0 or x >= int(scene["width"]) or y >= int(scene["height"]):
                    raise ContentError(
                        f"schedule {schedule_id!r} step {step_number} position ({x}, {y}) "
                        f"is outside scene {scene_id!r}")
                steps.append((operation_index[operation], scene_index[scene_id], x, y,
                              facing_index[str(step["facing"])], delay_min, delay_max,
                              -1, -1))
                continue
            object_id = str(step["object"])
            target = object_index.get((scene_id, object_id))
            if target is None:
                raise ContentError(
                    f"schedule {schedule_id!r} step {step_number} refers to unknown stateful "
                    f"object {object_id!r} in scene {scene_id!r}")
            states = list(target["states"])
            value = -1
            if operation == "set_object_state":
                state = str(step["state"])
                if state not in states:
                    raise ContentError(
                        f"schedule {schedule_id!r} step {step_number} gives object "
                        f"{object_id!r} unknown state {state!r}")
                value = states.index(state)
            elif len(states) != 2:
                raise ContentError(
                    f"schedule {schedule_id!r} step {step_number} can only toggle a "
                    f"two-state object; {object_id!r} has {len(states)} states")
            steps.append((operation_index[operation], scene_index[scene_id], 0, 0, 0,
                          delay_min, delay_max, int(target["state_slot"]), value))
        speech = None
        if speech_lines:
            speech = {
                "lines": speech_lines,
                "ambient_count": len(ambient_lines),
                "delay_min": 0 if authored_speech is None else authored_speech["delay_min"],
                "delay_max": 0 if authored_speech is None else authored_speech["delay_max"],
                "duration": 0 if authored_speech is None else authored_speech["duration"],
            }
        result.append({"id": schedule_id,
                       "entity": entity_index[str(schedule["entity"])],
                       "loop": int(bool(schedule["loop"])),
                       "next": (-1 if schedule["next"] is None else
                                schedule_index[str(schedule["next"])]),
                       "steps": steps,
                       "branches": branches,
                       "positions": positions,
                       "speech": speech})
    return result


def runtime_scripts(script_paths: list[Path], entity_definitions: dict[str, dict[str, object]],
                    dialogue_index: dict[str, int], scenes: list[dict[str, object]],
                    music_index: dict[str, int], schedule_index: dict[str, int],
                    flag_index: dict[str, int],
                    actor_visuals: dict[tuple[str, str], int]) -> list[dict[str, object]]:
    """Compile the cooperative action subset required by the introductory handoff."""
    opcodes = {
        "set_control": 0,
        "set_entity_state": 1,
        "wait": 2,
        "show_dialogue": 3,
        "change_scene": 4,
        "play_music": 5,
        "start_schedule": 6,
        "stop_schedule": 7,
        "set_entity_dialogue": 8,
        "set_walkability": 9,
        "speak": 10,
        "set": 11,
        "set_actor_visual": 12,
        "save_actor_state": 13,
        "wait_schedule": 14,
        "face": 15,
        "place_actor": 16,
        "place_actor_random": 17,
        "walk_actor": 18,
        "walk_actor_random": 19,
        "wait_actor": 20,
    }
    facing_index = {"north": 0, "south": 1, "west": 2, "east": 3}
    entity_index = {entity_id: index for index, entity_id in enumerate(sorted(entity_definitions))}
    scene_index = {str(scene["id"]): index for index, scene in enumerate(scenes)}
    spawn_index = {
        str(scene["id"]): {str(spawn["id"]): index for index, spawn in enumerate(scene["spawns"])}
        for scene in scenes
    }
    scripts: list[dict[str, object]] = []
    for path in script_paths:
        document = expect(load_jsonc(path), dict, str(path))
        script_id = identifier(document.get("id"), f"{path} script id")
        actions: list[tuple[int, int, int, int, int]] = []
        positions: list[tuple[int, int, int, int]] = []
        speech_lines: list[str] = []
        for raw_action in expect(document.get("actions"), list, f"{path}.actions"):
            action = expect(raw_action, dict, f"{path} action")
            operation = identifier(action.get("op"), f"{path} action op")
            if operation not in opcodes:
                raise ContentError(f"{path}: action {operation!r} is validated but not yet supported at runtime")
            a = b = c = d = 0
            if operation == "set_control":
                a = int(bool(action["enabled"]))
            elif operation == "set_entity_state":
                entity_id = identifier(action.get("entity"), f"{path} entity")
                state = identifier(action.get("state"), f"{path} entity state")
                a = entity_index[entity_id]
                b = list(entity_definitions[entity_id]["states"]).index(state)
            elif operation == "wait":
                a = integer(action.get("frames"), f"{path} wait frames")
            elif operation == "show_dialogue":
                a = dialogue_index[identifier(action.get("dialogue"), f"{path} dialogue")]
            elif operation == "change_scene":
                scene_id = identifier(action.get("scene"), f"{path} scene")
                spawn_id = identifier(action.get("spawn"), f"{path} spawn")
                a = scene_index[scene_id]
                b = spawn_index[scene_id][spawn_id]
                c = int(action.get("player_hidden", False))
                if not any(int(entity["player_controlled"]) for entity in scenes[a]["entities"]):
                    raise ContentError(
                        f"{path}: change_scene target {scene_id!r} has no player-controlled entity")
            elif operation == "play_music":
                a = music_index[identifier(action.get("track"), f"{path} music track")]
            elif operation == "start_schedule":
                a = entity_index[identifier(action.get("entity"), f"{path} entity")]
                b = schedule_index[identifier(action.get("schedule"), f"{path} schedule")]
                c = integer(action.get("delay_frames", 0), f"{path} schedule delay")
            elif operation == "stop_schedule":
                a = entity_index[identifier(action.get("entity"), f"{path} entity")]
            elif operation == "set_entity_dialogue":
                a = entity_index[identifier(action.get("entity"), f"{path} entity")]
                b = dialogue_index[identifier(action.get("dialogue"), f"{path} dialogue")]
            elif operation == "set_walkability":
                scene_id = identifier(action.get("scene"), f"{path} walkability scene")
                if scene_id not in scene_index:
                    raise ContentError(f"{path}: unknown walkability scene {scene_id!r}")
                a = scene_index[scene_id]
                b = integer(action.get("x"), f"{path} walkability x")
                c = integer(action.get("y"), f"{path} walkability y")
                d = integer(action.get("mask"), f"{path} walkability mask")
                scene = scenes[a]
                if b < 0 or c < 0 or b >= int(scene["width"]) or c >= int(scene["height"]):
                    raise ContentError(
                        f"{path}: walkability square ({b}, {c}) is outside scene {scene_id!r}")
            elif operation == "speak":
                text = expect(action.get("text"), str, f"{path} speech text")
                if text not in speech_lines:
                    speech_lines.append(text)
                a = entity_index[identifier(action.get("entity"), f"{path} speaking entity")]
                b = speech_lines.index(text)
                c = integer(action.get("duration_frames", 180), f"{path} speech duration")
            elif operation == "set":
                a = flag_index[identifier(action.get("flag"), f"{path} flag")]
                b = integer(action.get("value"), f"{path} flag value")
            elif operation == "set_actor_visual":
                entity_id = identifier(action.get("entity"), f"{path} entity")
                visual_id = identifier(action.get("visual"), f"{path} actor visual")
                a = entity_index[entity_id]
                b = actor_visuals[(entity_id, visual_id)]
            elif operation == "save_actor_state":
                a = entity_index[identifier(action.get("entity"), f"{path} entity")]
            elif operation == "wait_schedule":
                a = entity_index[identifier(action.get("entity"), f"{path} entity")]
            elif operation == "face":
                a = entity_index[identifier(action.get("entity"), f"{path} entity")]
                b = facing_index[identifier(action.get("facing"), f"{path} face facing")]
            elif operation in {"place_actor", "place_actor_random",
                              "walk_actor", "walk_actor_random"}:
                entity_id = identifier(action.get("entity"), f"{path} entity")
                scene_id = identifier(action.get("scene"), f"{path} placement scene")
                if scene_id not in scene_index:
                    raise ContentError(
                        f"{path}: {operation} refers to unknown scene {scene_id!r}")
                scene = scenes[scene_index[scene_id]]
                authored_positions = ([action] if operation in {"place_actor", "walk_actor"} else
                                      expect(action.get("positions"), list,
                                             f"{path} {operation} positions"))
                compiled_positions: list[tuple[int, int, int, int]] = []
                for position_number, raw_position in enumerate(authored_positions):
                    position = expect(
                        raw_position, dict,
                        f"{path} {operation} position {position_number}")
                    x = integer(position.get("x"), f"{path} {operation} x")
                    y = integer(position.get("y"), f"{path} {operation} y")
                    if x < 0 or y < 0 or x >= int(scene["width"]) or y >= int(scene["height"]):
                        raise ContentError(
                            f"{path}: {operation} position ({x}, {y}) is outside "
                            f"scene {scene_id!r}")
                    facing = identifier(
                        position.get("facing"), f"{path} {operation} facing")
                    compiled_positions.append(
                        (scene_index[scene_id], x, y, facing_index[facing]))
                first_position = -1
                for candidate in range(len(positions) - len(compiled_positions) + 1):
                    if positions[candidate:candidate + len(compiled_positions)] == compiled_positions:
                        first_position = candidate
                        break
                if first_position < 0:
                    first_position = len(positions)
                    positions.extend(compiled_positions)
                a = entity_index[entity_id]
                b = first_position
                c = len(authored_positions)
            elif operation == "wait_actor":
                a = entity_index[identifier(action.get("entity"), f"{path} entity")]
            actions.append((opcodes[operation], a, b, c, d))
        scripts.append({
            "achievement_events": document.get("achievement_events", []),
            "id": script_id,
            "actions": actions,
            "positions": positions,
            "speech": None if not speech_lines else {"lines": speech_lines},
        })
    scripts.sort(key=lambda item: str(item["id"]))
    return scripts


def runtime_scene_data(map_paths: list[Path], entity_definitions: dict[str, dict[str, object]], game_root: Path,
                       script_dialogues: dict[str, str], dialogue_index: dict[str, int],
                       script_index: dict[str, int],
                       flag_index: dict[str, int]) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]], list[dict[str, int]], dict[tuple[str, str], int], list[str]]:
    """Compile the small initial scene runtime representation.

    This deliberately covers authored ground tiles, static depth-capable map
    objects, actor visual frames, collision rectangles, and placed entities.
    More map-layer capabilities are added only when a converted scene requires
    them.
    """
    raw_scenes: list[dict[str, object]] = []
    raw_visuals: dict[str, dict[str, object]] = {}
    raw_object_visuals: dict[str, dict[str, object]] = {}
    variant_sources: dict[tuple[str, str], str] = {}
    resources: set[str] = set()
    entity_index = {entity_id: index for index, entity_id in enumerate(sorted(entity_definitions))}
    move_index = {
        "stand_north": 0, "stand_south": 1, "stand_west": 2, "stand_east": 3,
        "walk_north": 0, "walk_south": 1, "walk_west": 2, "walk_east": 3,
        "stand_any": 4, "walk_any": 4,
    }

    def object_visual(tiles: dict[int, dict[str, object]], source_object: str, source_animation: int,
                      animation_delay: int, description: str) -> str:
        """Collect all frames for one legacy map-object animation."""
        visual_key = f"{source_object}#{source_animation}"
        if visual_key in raw_object_visuals:
            visual = raw_object_visuals[visual_key]
            if int(visual.get("animation_delay", 0)) != animation_delay:
                raise ContentError(
                    f"{description}: object visual {visual_key!r} uses inconsistent animation_delay")
            return visual_key
        frames: list[dict[str, object]] = []
        frame_delays: list[int] = []
        candidates: list[tuple[int, dict[str, object]]] = []
        for candidate in tiles.values():
            candidate_properties = expect(candidate["properties"], dict,
                                          f"{description} object tile properties")
            if (candidate_properties.get("source_object") != source_object or
                    candidate_properties.get("source_animation", 0) != source_animation):
                continue
            image_index = candidate_properties.get("source_image")
            if isinstance(image_index, int) and image_index >= 0:
                candidates.append((image_index, candidate))
        for image_index, candidate in sorted(candidates, key=lambda item: item[0]):
            if image_index != len(frames):
                raise ContentError(f"{description}: object visual {visual_key!r} has a frame gap")
            candidate_properties = expect(candidate["properties"], dict,
                                          f"{description} object tile properties")
            frame = {
                "image": str(candidate["image"]),
                "width": integer(candidate["pixel_width"], f"{description} object frame pixel width"),
                "height": integer(candidate["pixel_height"], f"{description} object frame pixel height"),
                "logical_width": integer(candidate["imagewidth"], f"{description} object frame width"),
                "logical_height": integer(candidate["imageheight"], f"{description} object frame height"),
                "offset_x": integer(candidate_properties.get("offset_x", 0), f"{description} object offset_x"),
                "offset_y": integer(candidate_properties.get("offset_y", 0), f"{description} object offset_y"),
            }
            frame_delay = integer(candidate_properties.get("animation_delay", animation_delay),
                                  f"{description} object animation_delay")
            if animation_delay > 0 and frame_delay <= 0:
                raise ContentError(
                    f"{description}: animated object {source_object!r} frame "
                    f"{image_index} delay must be positive")
            frames.append(frame)
            frame_delays.append(frame_delay)
            resources.add(str(frame["image"]))
        if not frames:
            raise ContentError(f"{description}: object visual {visual_key!r} has no frames")
        if animation_delay > 0:
            first_properties = expect(candidates[0][1]["properties"], dict,
                                      f"{description} object tile properties")
            raw_sequence = first_properties.get("animation_sequence")
            if raw_sequence is not None:
                if not isinstance(raw_sequence, str):
                    raise ContentError(
                        f"{description}: object animation_sequence must be a string")
                try:
                    sequence = [int(part.strip()) for part in raw_sequence.split(",")]
                except ValueError as error:
                    raise ContentError(
                        f"{description}: object animation_sequence must contain integers") from error
                if not sequence or any(index < 0 or index >= len(frames)
                                       for index in sequence):
                    raise ContentError(
                        f"{description}: object animation_sequence references a missing frame")
                frames = [frames[index] for index in sequence]
                frame_delays = [frame_delays[index] for index in sequence]
        raw_object_visuals[visual_key] = {
            "frames": frames,
            "animation_delay": animation_delay if len(frames) > 1 else 0,
            "frame_delays": frame_delays,
        }
        return visual_key

    def add_character_visual(source_character: str,
                             candidates: object,
                             description: str) -> None:
        if source_character not in raw_visuals:
            raw_visuals[source_character] = {
                # The fifth direction is an authoring-only fallback. It is
                # expanded into missing cardinal directions before emission.
                "frames": [[None] * 20, [None] * 20],
                "standing_count": [0, 0, 0, 0, 0],
                "standing_delay": [0, 0, 0, 0, 0],
                "walk_count": [0, 0, 0, 0, 0],
                "base_x": None,
                "base_y": None,
            }
        visual = raw_visuals[source_character]
        for candidate in candidates:
            candidate_properties = expect(candidate["properties"], dict,
                                          f"{description} actor tile properties")
            if candidate_properties.get("source_character") != source_character:
                continue
            move = candidate_properties.get("source_move")
            image_index = candidate_properties.get("source_image")
            if move not in move_index or not isinstance(image_index, int) or \
                    image_index < 0 or image_index >= 4:
                continue
            base_x = integer(candidate_properties.get("base_x"),
                             f"{description} actor base_x")
            base_y = integer(candidate_properties.get("base_y"),
                             f"{description} actor base_y")
            if visual["base_x"] is None:
                visual["base_x"] = base_x
                visual["base_y"] = base_y
            elif visual["base_x"] != base_x or visual["base_y"] != base_y:
                raise ContentError(f"{description}: inconsistent actor base point")
            frame = {
                "image": str(candidate["image"]),
                "width": integer(candidate["pixel_width"],
                                 f"{description} actor frame pixel width"),
                "height": integer(candidate["pixel_height"],
                                  f"{description} actor frame pixel height"),
                "logical_width": integer(candidate["imagewidth"],
                                         f"{description} actor frame width"),
                "logical_height": integer(candidate["imageheight"],
                                          f"{description} actor frame height"),
                "offset_x": integer(candidate_properties.get("offset_x"),
                                    f"{description} actor offset_x"),
                "offset_y": integer(candidate_properties.get("offset_y"),
                                    f"{description} actor offset_y"),
            }
            resources.add(str(frame["image"]))
            direction = move_index[str(move)]
            group = 0 if str(move).startswith("stand_") else 1
            slot = direction * 4 + image_index
            visual["frames"][group][slot] = frame
            if group == 0:
                visual["standing_count"][direction] = max(
                    visual["standing_count"][direction], image_index + 1)
                delay = integer(candidate_properties.get("frame_delay", 0),
                                f"{description} actor frame_delay")
                if delay > 0:
                    previous = visual["standing_delay"][direction]
                    if previous not in {0, delay}:
                        raise ContentError(
                            f"{description}: standing animation uses unequal frame delays")
                    visual["standing_delay"][direction] = delay
            else:
                visual["walk_count"][direction] = max(
                    visual["walk_count"][direction], image_index + 1)

    for map_path in map_paths:
        document = expect(load_jsonc(map_path), dict, str(map_path))
        scene_properties = properties(document.get("properties"), str(map_path))
        scene_id = identifier(scene_properties.get("id"), f"{map_path} scene id")
        display_name = scene_properties.get("display_name")
        if display_name is None:
            display_name = " ".join(part.capitalize() for part in scene_id.split("_"))
        if not isinstance(display_name, str) or not display_name.strip():
            raise ContentError(f"{map_path}: scene display_name must be a non-empty string")
        entry_dialogue = -1
        if "on_enter" in scene_properties:
            entry_script = identifier(scene_properties["on_enter"], f"{map_path} scene on_enter")
            if entry_script not in script_dialogues:
                raise ContentError(f"{map_path}: on_enter script {entry_script!r} must currently contain show_dialogue")
            entry_dialogue = dialogue_index[script_dialogues[entry_script]]
        width = integer(document.get("width"), f"{map_path}.width")
        height = integer(document.get("height"), f"{map_path}.height")
        tile_size = integer(document.get("tilewidth"), f"{map_path}.tilewidth")
        tiles = scene_tiles(map_path, document, game_root)
        terrain: list[dict[str, object]] = []
        collisions: list[dict[str, int]] = []
        navigation_blockers: list[dict[str, int]] = []
        entities: list[dict[str, int]] = []
        scenery: list[dict[str, int]] = []
        spawns: list[dict[str, object]] = []
        triggers: list[dict[str, int]] = []
        hotspots: list[dict[str, int]] = []
        stateful_scenery_count = 0

        for layer in expect(document.get("layers"), list, f"{map_path}.layers"):
            layer = expect(layer, dict, f"{map_path} layer")
            if layer.get("type") == "tilelayer":
                data = expect(layer.get("data"), list, f"{map_path} tile layer data")
                if len(data) != width * height:
                    raise ContentError(f"{map_path}: finite tile layer must contain {width * height} cells")
                for index, gid in enumerate(data):
                    gid = integer(gid, f"{map_path} tile layer gid")
                    if gid == 0:
                        continue
                    tile = tiles.get(gid)
                    if tile is None:
                        raise ContentError(f"{map_path}: tile layer uses unknown tile gid {gid}")
                    image = str(tile["image"])
                    image_width = integer(tile["imagewidth"], f"{map_path} terrain imagewidth")
                    image_height = integer(tile["imageheight"], f"{map_path} terrain imageheight")
                    # Tiled aligns collection-of-images tiles to the bottom
                    # left of an orthogonal cell. This permits transparent,
                    # oversized ground decals on a second Tile Layer while
                    # retaining the ordinary terrain beneath them.
                    terrain.append({
                        "image": image,
                        "x": (index % width) * tile_size,
                        "y": (index // width) * tile_size + tile_size - image_height,
                    })
                    resources.add(image)
                continue
            if layer.get("type") != "objectgroup":
                continue
            for obj in expect(layer.get("objects", []), list, f"{map_path} object layer"):
                obj = expect(obj, dict, f"{map_path} map object")
                values = properties(obj.get("properties"), f"{map_path} object {obj.get('name', '?')}")
                kind = values.get("kind")
                if kind == "spawn":
                    spawn_x = integer(obj.get("x"), f"{map_path} spawn x")
                    spawn_y = integer(obj.get("y"), f"{map_path} spawn y")
                    if spawn_x % tile_size or spawn_y % tile_size:
                        raise ContentError(f"{map_path}: spawn points must align to the {tile_size}-pixel grid")
                    facing_name = identifier(values.get("facing", "south"), f"{map_path} spawn facing")
                    facing = {"north": 0, "south": 1, "west": 2, "east": 3}.get(facing_name)
                    if facing is None:
                        raise ContentError(f"{map_path}: unsupported spawn facing {facing_name!r}")
                    spawns.append({
                        "id": identifier(values.get("id"), f"{map_path} spawn id"),
                        "tile_x": spawn_x // tile_size,
                        "tile_y": spawn_y // tile_size,
                        "facing": facing,
                    })
                    continue
                if kind in {"exit", "trigger"}:
                    trigger_x = integer(obj.get("x"), f"{map_path} trigger x")
                    trigger_y = integer(obj.get("y"), f"{map_path} trigger y")
                    trigger_width = integer(obj.get("width"), f"{map_path} trigger width")
                    trigger_height = integer(obj.get("height"), f"{map_path} trigger height")
                    if (trigger_x % tile_size or trigger_y % tile_size or
                        trigger_width <= 0 or trigger_height <= 0 or
                        trigger_width % tile_size or trigger_height % tile_size):
                        raise ContentError(f"{map_path}: triggers must be positive {tile_size}-pixel-aligned rectangles")
                    when_name = identifier(values.get("when", "enter"), f"{map_path} trigger when")
                    when = {"enter": 0, "leave": 1}.get(when_name)
                    if when is None:
                        raise ContentError(f"{map_path}: unsupported trigger phase {when_name!r}")
                    facing_name = values.get("facing")
                    facing = -1
                    if facing_name is not None:
                        facing_name = identifier(facing_name, f"{map_path} trigger facing")
                        facing = {"north": 0, "south": 1, "west": 2, "east": 3}.get(facing_name, -2)
                        if facing == -2:
                            raise ContentError(f"{map_path}: unsupported trigger facing {facing_name!r}")
                    condition_name = values.get("condition_flag")
                    condition_flag = -1
                    condition_value = 0
                    if condition_name is not None:
                        condition_name = identifier(
                            condition_name, f"{map_path} trigger condition flag")
                        if condition_name not in flag_index:
                            raise ContentError(
                                f"{map_path}: trigger refers to unknown flag {condition_name!r}")
                        condition_flag = flag_index[condition_name]
                        condition_value = integer(
                            values.get("condition_equals"),
                            f"{map_path} trigger condition equals")
                    triggers.append({
                        "x": trigger_x // tile_size,
                        "y": trigger_y // tile_size,
                        "width": trigger_width // tile_size,
                        "height": trigger_height // tile_size,
                        "script": script_index[identifier(values.get("script"), f"{map_path} trigger script")],
                        "when": when,
                        "facing": facing,
                        "condition_flag": condition_flag,
                        "condition_value": condition_value,
                    })
                    continue
                if kind == "hotspot":
                    hotspot_x = integer(obj.get("x"), f"{map_path} hotspot x")
                    hotspot_y = integer(obj.get("y"), f"{map_path} hotspot y")
                    hotspot_width = integer(obj.get("width"), f"{map_path} hotspot width")
                    hotspot_height = integer(obj.get("height"), f"{map_path} hotspot height")
                    if (hotspot_x % tile_size or hotspot_y % tile_size or
                        hotspot_width <= 0 or hotspot_height <= 0 or
                        hotspot_width % tile_size or hotspot_height % tile_size):
                        raise ContentError(
                            f"{map_path}: hotspots must be positive {tile_size}-pixel-aligned rectangles")
                    facing_name = values.get("facing")
                    facing = -1
                    if facing_name is not None:
                        facing_name = identifier(facing_name, f"{map_path} hotspot facing")
                        facing = {"north": 0, "south": 1, "west": 2, "east": 3}.get(facing_name, -2)
                        if facing == -2:
                            raise ContentError(f"{map_path}: unsupported hotspot facing {facing_name!r}")
                    hotspots.append({
                        "x": hotspot_x // tile_size,
                        "y": hotspot_y // tile_size,
                        "width": hotspot_width // tile_size,
                        "height": hotspot_height // tile_size,
                        "script": script_index[identifier(
                            values.get("interaction"), f"{map_path} hotspot interaction")],
                        "facing": facing,
                        "priority": integer(values.get("priority", 0),
                                            f"{map_path} hotspot priority"),
                    })
                    continue
                if kind == "collision":
                    collisions.append({
                        "x": integer(obj.get("x"), f"{map_path} collision x"),
                        "y": integer(obj.get("y"), f"{map_path} collision y"),
                        "width": integer(obj.get("width"), f"{map_path} collision width"),
                        "height": integer(obj.get("height"), f"{map_path} collision height"),
                        "walkability": integer(values.get("walkability"), f"{map_path} collision walkability"),
                    })
                    continue
                if kind == "navigation_blocker":
                    blocker_x = integer(obj.get("x"), f"{map_path} navigation blocker x")
                    blocker_y = integer(obj.get("y"), f"{map_path} navigation blocker y")
                    blocker_width = integer(obj.get("width"), f"{map_path} navigation blocker width")
                    blocker_height = integer(obj.get("height"), f"{map_path} navigation blocker height")
                    if (blocker_x % tile_size or blocker_y % tile_size or
                        blocker_width <= 0 or blocker_height <= 0 or
                        blocker_width % tile_size or blocker_height % tile_size):
                        raise ContentError(
                            f"{map_path}: navigation blockers must be positive "
                            f"{tile_size}-pixel-aligned rectangles")
                    navigation_blockers.append({
                        "x": blocker_x // tile_size,
                        "y": blocker_y // tile_size,
                        "width": blocker_width // tile_size,
                        "height": blocker_height // tile_size,
                    })
                    continue
                if kind == "tiled_occluder":
                    object_id = identifier(values.get("id"), f"{map_path} tiled occluder id")
                    tile_gid = integer(values.get("tile_gid"), f"{map_path} tiled occluder tile_gid")
                    tile = tiles.get(tile_gid)
                    if tile is None:
                        raise ContentError(f"{map_path}: tiled occluder uses unknown tile gid {tile_gid}")
                    area_x = integer(obj.get("x"), f"{map_path} tiled occluder x")
                    area_y = integer(obj.get("y"), f"{map_path} tiled occluder y")
                    area_width = integer(obj.get("width"), f"{map_path} tiled occluder width")
                    area_height = integer(obj.get("height"), f"{map_path} tiled occluder height")
                    # A merged fringe may begin/end between map rows because
                    # its source sprites project above their logical footing.
                    # Only its repeated horizontal run must align to tiles;
                    # complete vertical rows are selected by floor division
                    # below, matching the authored legacy-object coverage.
                    if (area_x % tile_size or area_width <= 0 or
                        area_height < tile_size or area_width % tile_size):
                        raise ContentError(
                            f"{map_path}: tiled occluder {object_id!r} must have a positive "
                            f"height and a {tile_size}-pixel-aligned horizontal run"
                        )
                    image = str(tile["image"])
                    image_width = integer(tile["imagewidth"],
                                          f"{map_path} tiled occluder imagewidth")
                    image_height = integer(tile["imageheight"],
                                           f"{map_path} tiled occluder imageheight")
                    pixel_width = integer(tile["pixel_width"],
                                          f"{map_path} tiled occluder pixel width")
                    pixel_height = integer(tile["pixel_height"],
                                           f"{map_path} tiled occluder pixel height")
                    if image_width != tile_size or image_height != tile_size:
                        raise ContentError(
                            f"{map_path}: tiled occluder {object_id!r} image must be "
                            f"{tile_size}x{tile_size} pixels"
                        )
                    columns = area_width // tile_size
                    rows = area_height // tile_size
                    alpha = integer(values.get("alpha", 255),
                                    f"{map_path} tiled occluder alpha")
                    if alpha < 0 or alpha > 255:
                        raise ContentError(f"{map_path}: scenery alpha must be between 0 and 255")
                    for row in range(rows):
                        visual_y = area_y + row * tile_size
                        scenery.append({
                            "image": image,
                            "width": pixel_width,
                            "height": pixel_height,
                            "logical_width": tile_size,
                            "logical_height": tile_size,
                            "x": area_x,
                            "y": visual_y,
                            # Sort just after an actor whose footing is at the
                            # visible fringe's baseline. A source object's
                            # collision footprint may extend below its image;
                            # using it here makes fringe art cover scenery one
                            # row closer to the camera.
                            "depth": visual_y + image_height + 1,
                            "alpha": alpha,
                            "repeat_count": columns,
                            "repeat_key": f"{object_id}-{row:03d}",
                        })
                    resources.add(image)
                    continue
                if "gid" not in obj:
                    continue
                tile = tiles.get(integer(obj["gid"], f"{map_path} entity gid"))
                if tile is None:
                    raise ContentError(f"{map_path}: object uses unknown tile gid {obj['gid']}")
                tile_properties = expect(tile["properties"], dict, f"{map_path} entity tile properties")
                image = str(tile["image"])
                image_width = integer(tile["imagewidth"], f"{map_path} object imagewidth")
                image_height = integer(tile["imageheight"], f"{map_path} object imageheight")
                pixel_width = integer(tile["pixel_width"], f"{map_path} object pixel width")
                pixel_height = integer(tile["pixel_height"], f"{map_path} object pixel height")
                offset_x = integer(tile_properties.get("offset_x", 0), f"{map_path} object offset_x")
                offset_y = integer(tile_properties.get("offset_y", 0), f"{map_path} object offset_y")
                if kind != "entity":
                    alpha = integer(values.get("alpha", 255), f"{map_path} scenery alpha")
                    if alpha < 0 or alpha > 255:
                        raise ContentError(f"{map_path}: scenery alpha must be between 0 and 255")
                    source_object = tile_properties.get("source_object")
                    source_animation = tile_properties.get("source_animation", 0)
                    visual_key = None
                    if isinstance(source_object, str):
                        animation_delay = integer(
                            tile_properties.get("animation_delay", 0),
                            f"{map_path} object animation_delay")
                        if animation_delay < 0:
                            raise ContentError(f"{map_path}: object animation_delay must not be negative")
                    if isinstance(source_object, str) and animation_delay > 0:
                        visual_key = object_visual(
                            tiles, source_object, integer(source_animation,
                                                         f"{map_path} object source_animation"),
                            animation_delay, str(map_path))
                    # Tiled tile objects use x at the left edge and y at the
                    # image's baseline. Legacy Adonthell objects, however,
                    # sort on their logical base square rather than their
                    # image bottom. The imported tiles retain enough base and
                    # animation-offset metadata to recover that anchor. This
                    # is deliberately only a depth calculation: the visible
                    # position remains exactly where it was authored in Tiled.
                    baseline = integer(obj.get("y"), f"{map_path} scenery y")
                    source_depth = baseline
                    if "base_y" in tile_properties:
                        source_depth = (((baseline - image_height - offset_y) // tile_size +
                                         integer(tile_properties["base_y"],
                                                 f"{map_path} object base_y")) * tile_size)
                    scenery.append({
                        "image": image,
                        "width": pixel_width,
                        "height": pixel_height,
                        "logical_width": image_width,
                        "logical_height": image_height,
                        "x": integer(obj.get("x"), f"{map_path} scenery x"),
                        "y": baseline - image_height,
                        # Explicit sort_y remains available for authored
                        # exceptions and composite overlays.
                        "depth": integer(values.get("sort_y", source_depth),
                                         f"{map_path} scenery sort_y"),
                        "alpha": alpha,
                    })
                    if visual_key is not None:
                        scenery[-1]["visual_key"] = visual_key
                    resources.add(image)
                    continue
                entity_def = identifier(values.get("entity_def"), f"{map_path} entity_def")
                interaction = values.get("interaction")
                interaction_dialogue = -1
                if interaction is not None:
                    interaction_id = identifier(interaction, f"{map_path} entity interaction")
                    if interaction_id in script_dialogues:
                        interaction_dialogue = dialogue_index[script_dialogues[interaction_id]]
                source_character = tile_properties.get("source_character")
                if not isinstance(source_character, str):
                    if entity_definitions[entity_def]["kind"] != "object":
                        raise ContentError(f"{map_path}: actor entity {entity_def!r} has no character visual")
                    alpha = integer(values.get("alpha", 255), f"{map_path} scenery alpha")
                    if alpha < 0 or alpha > 255:
                        raise ContentError(f"{map_path}: scenery alpha must be between 0 and 255")
                    source_object = tile_properties.get("source_object")
                    source_animation = tile_properties.get("source_animation", 0)
                    if not isinstance(source_object, str):
                        raise ContentError(f"{map_path}: object entity {entity_def!r} has no source_object")
                    object_id = identifier(values.get("id"), f"{map_path} object entity id")
                    state_names = list(entity_definitions[entity_def]["states"])
                    initial_state_name = identifier(
                        values.get("initial_state", state_names[0]),
                        f"{map_path} object entity {object_id} initial_state")
                    if initial_state_name not in state_names:
                        raise ContentError(
                            f"{map_path}: object entity {object_id!r} has unknown initial state "
                            f"{initial_state_name!r}")
                    visual_key = object_visual(tiles, source_object, source_animation,
                                               0, str(map_path))
                    frames = raw_object_visuals[visual_key]["frames"]
                    state_count = len(entity_definitions[entity_def]["states"])
                    if len(frames) > state_count:
                        raise ContentError(
                            f"{map_path}: object visual {source_object!r} has more images than "
                            f"entity {entity_def!r} has states"
                        )
                    # Legacy state animations may use a zero-sized image to
                    # mean "draw nothing". Such images cannot be Tiled
                    # collection tiles, so missing trailing states compile
                    # to an explicit empty runtime frame.
                    frames.extend([None] * (state_count - len(frames)))
                    baseline = integer(obj.get("y"), f"{map_path} scenery y")
                    source_depth = baseline
                    if "base_y" in tile_properties:
                        source_depth = (((baseline - image_height - offset_y) // tile_size +
                                         integer(tile_properties["base_y"],
                                                 f"{map_path} object base_y")) * tile_size)
                    scenery.append({
                        "id": object_id,
                        "image": image,
                        "width": pixel_width,
                        "height": pixel_height,
                        "logical_width": image_width,
                        "logical_height": image_height,
                        "x": integer(obj.get("x"), f"{map_path} scenery x"),
                        "y": baseline - image_height,
                        "depth": integer(values.get("sort_y", source_depth),
                                         f"{map_path} scenery sort_y"),
                        "alpha": alpha,
                        "definition": entity_index[entity_def],
                        "state_slot": stateful_scenery_count,
                        "initial_state": state_names.index(initial_state_name),
                        "states": state_names,
                        "visual_key": visual_key,
                    })
                    stateful_scenery_count += 1
                    continue
                # Gather all frames in this character collection, not just the
                # one used by the scene object.
                add_character_visual(source_character, tiles.values(), str(map_path))
                facing_name = values.get("facing", "south")
                facing = {"north": 0, "south": 1, "west": 2, "east": 3}.get(facing_name)
                if facing is None:
                    raise ContentError(f"{map_path}: unsupported entity facing {facing_name!r}")
                initially_present = values.get("initially_present", True)
                if not isinstance(initially_present, bool):
                    raise ContentError(f"{map_path}: entity initially_present must be a bool")
                entities.append({
                    "visual_key": source_character,
                    "tile_x": (integer(obj.get("x"), f"{map_path} entity x") - integer(tile_properties.get("offset_x"), f"{map_path} entity offset_x")) // tile_size + integer(tile_properties.get("base_x"), f"{map_path} entity base_x"),
                    "tile_y": (integer(obj.get("y"), f"{map_path} entity y") - image_height - integer(tile_properties.get("offset_y"), f"{map_path} entity offset_y")) // tile_size + integer(tile_properties.get("base_y"), f"{map_path} entity base_y"),
                    "facing": facing,
                    "blocks_movement": int(bool(entity_definitions[entity_def]["blocks_movement"])),
                    "player_controlled": int(bool(entity_definitions[entity_def]["player_controlled"])),
                    "interaction_dialogue": interaction_dialogue,
                    "definition": entity_index[entity_def],
                    "initially_present": int(initially_present),
                })
        scenery.sort(key=lambda item: item["depth"])
        spawns.sort(key=lambda item: str(item["id"]))
        raw_scenes.append({"id": scene_id, "display_name": display_name,
                           "width": width, "height": height, "tile_size": tile_size,
                           "entry_dialogue": entry_dialogue, "terrain": terrain,
                           "collisions": collisions, "navigation_blockers": navigation_blockers,
                           "scenery": scenery, "entities": entities,
                           "spawns": spawns, "triggers": triggers, "hotspots": hotspots,
                           "stateful_scenery_count": stateful_scenery_count})

    # Alternate actor appearances are authored as standalone Tiled collection
    # tilesets. They need no dummy map placement: scripts select them by the
    # stable variant name declared on the actor definition.
    for entity_id, definition in entity_definitions.items():
        for variant_id, relative_tileset in definition["visuals"].items():
            tileset_path = path_inside(
                game_root, (game_root / str(relative_tileset)).resolve(),
                f"actor {entity_id} visual {variant_id} tileset")
            candidates = character_tileset_tiles(tileset_path, game_root)
            sources = {
                str(expect(candidate["properties"], dict,
                           f"{tileset_path} actor tile properties").get("source_character"))
                for candidate in candidates
            }
            if len(sources) != 1 or "None" in sources:
                raise ContentError(
                    f"{tileset_path}: actor visual must contain exactly one source_character")
            source_character = next(iter(sources))
            if source_character in raw_visuals:
                raise ContentError(
                    f"{tileset_path}: duplicate actor visual source {source_character!r}")
            add_character_visual(source_character, candidates, str(tileset_path))
            variant_sources[(entity_id, variant_id)] = source_character

    # Runtime indices must match the alphabetical IDs emitted in content_ids.h.
    # Keeping this independent of manifest order also makes reordering inputs a
    # no-op for scripts and schedules that reference scenes by stable name.
    raw_scenes.sort(key=lambda item: str(item["id"]))

    # Object state belongs to the world, not to the currently displayed scene.
    # Assign stable global slots so off-screen schedules can change scenery and
    # the result remains visible after a later scene transition.
    global_state_slot = 0
    for scene in raw_scenes:
        object_ids: set[str] = set()
        for item in scene["scenery"]:
            if int(item.get("state_slot", -1)) < 0:
                continue
            object_id = str(item["id"])
            if object_id in object_ids:
                raise ContentError(
                    f"scene {scene['id']!r} duplicates stateful object id {object_id!r}")
            object_ids.add(object_id)
            item["state_slot"] = global_state_slot
            global_state_slot += 1

    visuals = []
    for source_character in sorted(raw_visuals):
        visual = raw_visuals[source_character]
        for group, count_key in ((0, "standing_count"), (1, "walk_count")):
            fallback_count = visual[count_key][4]
            fallback_offset = 16
            if any(visual["frames"][group][fallback_offset + index] is None
                   for index in range(fallback_count)):
                raise ContentError(
                    f"actor tileset {source_character!r} {count_key.removesuffix('_count')} "
                    "fallback has a frame gap")
            for direction in range(4):
                if visual[count_key][direction] > 0 or fallback_count <= 0:
                    continue
                direction_offset = direction * 4
                fallback_frames = visual["frames"][group][fallback_offset:fallback_offset + 4]
                visual["frames"][group][direction_offset:direction_offset + 4] = [
                    None if frame is None else dict(frame) for frame in fallback_frames
                ]
                visual[count_key][direction] = fallback_count
                if group == 0:
                    visual["standing_delay"][direction] = visual["standing_delay"][4]

        # The runtime knows only cardinal directions; discard the authoring
        # fallback slots after resolving them at compile time.
        visual["frames"][0] = visual["frames"][0][:16]
        visual["frames"][1] = visual["frames"][1][:16]
        visual["standing_count"] = visual["standing_count"][:4]
        visual["standing_delay"] = visual["standing_delay"][:4]
        visual["walk_count"] = visual["walk_count"][:4]
        for direction in range(4):
            if visual["standing_count"][direction] <= 0 or \
                    visual["frames"][0][direction * 4] is None:
                raise ContentError(f"actor tileset {source_character!r} is missing standing direction {direction}")
            if (visual["standing_count"][direction] > 1 and
                    visual["standing_delay"][direction] <= 0):
                raise ContentError(
                    f"actor tileset {source_character!r} standing direction {direction} "
                    "needs a positive frame_delay")
            walk_offset = direction * 4
            walking_count = visual["walk_count"][direction]
            if any(visual["frames"][1][walk_offset + index] is None
                   for index in range(walking_count)):
                raise ContentError(
                    f"actor tileset {source_character!r} walking direction {direction} "
                    "has a frame gap")
            if walking_count == 4:
                # Waste's Edge walking sheets conventionally duplicate the
                # second stride as frame four. Store only the first three
                # unique poses; the renderer plays them as 0, 1, 2, 1.
                visual["frames"][1][walk_offset + 3] = None
                visual["walk_count"][direction] = 3
        visuals.append({"source_character": source_character, **visual})
    visual_index = {str(visual["source_character"]): index for index, visual in enumerate(visuals)}
    for scene in raw_scenes:
        for entity in scene["entities"]:
            entity["visual"] = visual_index[str(entity.pop("visual_key"))]

    # Actors have one world-level identity. Tiled placements establish their
    # visual/default interaction and, when initially_present is true, their
    # initial location. They are not a per-scene whitelist: schedules and
    # scripts may subsequently place an actor in any compiled scene.
    scene_index = {str(scene["id"]): index for index, scene in enumerate(raw_scenes)}
    actors: list[dict[str, int]] = []
    for definition_id in sorted(entity_definitions):
        definition = entity_definitions[definition_id]
        actors.append({
            "visual": -1,
            "blocks_movement": int(bool(definition["blocks_movement"])),
            "player_controlled": int(bool(definition["player_controlled"])),
            "speech_color": int(definition["speech_color"]),
            "interaction_dialogue": -1,
            "initial_scene": -1,
            "initial_x": 0,
            "initial_y": 0,
            "initial_facing": 1,
        })
    initial_actor_placements: dict[int, str] = {}
    for scene in raw_scenes:
        for entity in scene["entities"]:
            definition = int(entity["definition"])
            actor = actors[definition]
            visual = int(entity["visual"])
            dialogue = int(entity["interaction_dialogue"])
            if actor["visual"] >= 0 and actor["visual"] != visual:
                raise ContentError(
                    f"actor definition {definition} uses different visuals in scene "
                    f"{scene['id']!r}")
            actor["visual"] = visual
            if dialogue >= 0:
                if (actor["interaction_dialogue"] >= 0 and
                        actor["interaction_dialogue"] != dialogue):
                    raise ContentError(
                        f"actor definition {definition} uses different default dialogues")
                actor["interaction_dialogue"] = dialogue
            if entity["player_controlled"] or not entity["initially_present"]:
                continue
            if definition in initial_actor_placements:
                raise ContentError(
                    f"actor definition {definition} is initially present in both "
                    f"{initial_actor_placements[definition]!r} and {scene['id']!r}")
            initial_actor_placements[definition] = str(scene["id"])
            actor["initial_scene"] = scene_index[str(scene["id"])]
            actor["initial_x"] = int(entity["tile_x"])
            actor["initial_y"] = int(entity["tile_y"])
            actor["initial_facing"] = int(entity["facing"])
    for definition, definition_id in enumerate(sorted(entity_definitions)):
        if (entity_definitions[definition_id]["kind"] == "actor" and
                actors[definition]["visual"] < 0):
            raise ContentError(
                f"actor definition {definition_id!r} has no visual-bearing Tiled placement")
    actor_visuals: dict[tuple[str, str], int] = {}
    for definition, definition_id in enumerate(sorted(entity_definitions)):
        if entity_definitions[definition_id]["kind"] != "actor":
            continue
        actor_visuals[(definition_id, "default")] = actors[definition]["visual"]
        for variant_id in entity_definitions[definition_id]["visuals"]:
            source_character = variant_sources[(definition_id, variant_id)]
            actor_visuals[(definition_id, variant_id)] = visual_index[source_character]
    object_visuals = [{"visual_key": key, **raw_object_visuals[key]} for key in sorted(raw_object_visuals)]
    object_visual_index = {str(visual["visual_key"]): index for index, visual in enumerate(object_visuals)}
    for scene in raw_scenes:
        for item in scene["scenery"]:
            if "visual_key" in item:
                item["visual"] = object_visual_index[str(item.pop("visual_key"))]
    return raw_scenes, visuals, object_visuals, actors, actor_visuals, sorted(resources)


def collect_achievements(manifest: dict, game_root: Path) -> tuple[list[dict], dict | None]:
    """Validate optional achievement definitions; preserve their authored order as RAM bit indices."""
    if "achievements" not in manifest:
        return [], None
    source = expect(manifest["achievements"], str, "manifest achievements")
    path = path_inside(game_root, (game_root / source).resolve(), "achievements")
    document = expect(load_jsonc(path), dict, str(path))
    entries = expect(document.get("entries"), list, "achievement entries")
    if len(entries) > 32:
        raise ContentError("at most 32 achievements are supported")
    seen = set()
    result = []
    for raw in entries:
        entry = dict(expect(raw, dict, "achievement"))
        key = expect(entry.get("id"), str, "achievement id")
        if not key or key in seen:
            raise ContentError(f"empty or duplicate achievement id {key!r}")
        seen.add(key)
        if "expected" not in entry:
            raise ContentError(f"achievement {key}: expected mask is required")
        for field in ("expected", "initial"):
            value = entry.get(field, 0)
            try:
                value = int(value, 0) if isinstance(value, str) else integer(value, field)
            except ValueError as error:
                raise ContentError(f"achievement {key}: invalid {field}") from error
            if not 0 <= value <= 0xffffffff:
                raise ContentError(f"achievement {key}: {field} must be an unsigned 32-bit mask")
            entry[field] = value
        for field in ("title", "description"):
            expect(entry.get(field), str, f"achievement {key} {field}")
        if not entry["title"]:
            raise ContentError(f"achievement {key}: title must not be empty")
        entry["points"] = integer(entry.get("points", 5), "achievement points")
        if entry["points"] < 0:
            raise ContentError("achievement points must not be negative")
        entry["frame"] = manifest_frame(game_root, entry.get("icon"), f"achievement {key} icon")
        result.append(entry)
    return result, manifest_frame(game_root, document.get("locked_icon"), "locked achievement icon", optional=True)


def achievement_event_table(achievements: list[dict], dialogues: list[dict], scripts: list[dict]) -> list[tuple]:
    """Resolve dialogue/choice/script hooks into a compact table, including shared-choice owners."""
    indices = {entry["id"]: index for index, entry in enumerate(achievements)}
    events = []

    def add(owner: dict, kind: int, source: int, node: int, choice: int) -> None:
        """Validate and append each bit event owned by this authored location."""
        for raw in expect(owner.get("achievement_events", []), list, "achievement_events"):
            event = expect(raw, dict, "achievement event")
            key = expect(event.get("achievement"), str, "achievement event id")
            bit = integer(event.get("bit"), "achievement event bit")
            if key not in indices or not 0 <= bit < 32:
                raise ContentError(f"invalid achievement event {event!r}: unknown id or bit outside 0..31")
            events.append((kind, source, node, choice, indices[key], bit))

    for source, dialogue in enumerate(dialogues):
        for node_index, node in enumerate(dialogue["nodes"]):
            add(node, 0, source, node_index, -1)
            for choice_index, choice in enumerate(node["choices"]):
                add(choice, 1, source, node_index, choice_index)
    for source, script in enumerate(scripts):
        add(script, 2, source, -1, -1)
    return events


def achievement_source(achievements: list[dict], locked: dict | None, events: list[tuple], resources: dict) -> str:
    """Emit achievement text, icons and exact-mask rules without game-specific runtime code."""
    lines = []
    for index, entry in enumerate(achievements):
        for field in ("title", "description"):
            lines.append(f"static const int achievement_{index}_{field}[] = {{ " +
                         ", ".join(str(glyph) for glyph in entry[field + "_glyphs"]) + " };")
    lines.append("const struct generated_runtime_achievement generated_runtime_achievements[] = {")
    for index, entry in enumerate(achievements):
        texts = [f"{{ achievement_{index}_{field}, {len(entry[field + '_glyphs'])}, {entry[field + '_message']} }}"
                 for field in ("title", "description")]
        lines.append(f"    {{ {entry['expected']}u, {entry['initial']}u, " + ", ".join(texts) +
                     ", " + frame_initializer(entry["frame"], resources) + " },")
    if not achievements:
        lines.append("    { 0 },")
    lines.append("};")
    layout = [(entry["id"], entry["expected"], entry["initial"]) for entry in achievements]
    signature = int(hashlib.sha256(json.dumps(layout).encode()).hexdigest()[:8], 16)
    lines.append(f"const unsigned int generated_runtime_achievement_signature = {signature}u;")
    lines.append("const struct generated_runtime_frame generated_runtime_achievement_locked = " +
                 frame_initializer(locked, resources) + ";")
    lines.append("const struct generated_runtime_achievement_event generated_runtime_achievement_events[] = {")
    lines.extend("    { %d, %d, %d, %d, %d, %d }," % event for event in events)
    if not events:
        lines.append("    { 0 },")
    lines.extend(["};", f"const int generated_runtime_achievement_event_count = {len(events)};", ""])
    return "\n".join(lines)


def runtime_header(flag_count: int, stateful_scenery_count: int, entity_count: int,
                   maximum_dialogue_nodes: int, achievement_count: int,
                   nine_patches: dict[str, dict]) -> str:
    return """/* Generated by tools/content_compiler/compile_content.py; do not edit. */
#ifndef WASTESEDGE_GENERATED_CONTENT_SCENE_DATA_H
#define WASTESEDGE_GENERATED_CONTENT_SCENE_DATA_H

struct generated_runtime_frame {
    int texture, source_x, source_y, width, height, logical_width, logical_height;
    int offset_x, offset_y;
    float scale_x, scale_y;
};
struct generated_runtime_nine_patch {
    struct generated_runtime_frame frame;
    int left, top, right, bottom;
};
struct generated_runtime_actor_visual {
    int base_x, base_y;
    struct generated_runtime_frame standing[4][4];
    int standing_count[4];
    int standing_delay[4];
    struct generated_runtime_frame walking[4][4];
    int walking_count[4];
};
struct generated_runtime_actor {
    int visual, blocks_movement, player_controlled, interaction_dialogue;
    unsigned int speech_color;
    int initial_scene, initial_x, initial_y, initial_facing;
};
struct generated_runtime_collision { int x, y, width, height, walkability; };
struct generated_runtime_navigation_blocker { int x, y, width, height; };
struct generated_runtime_background { struct generated_runtime_frame frame; int x, y; };
struct generated_runtime_object_visual {
    const struct generated_runtime_frame *frames;
    const int *frame_delays;
    int frame_count;
    int cycle_delay;
};
struct generated_runtime_scenery { struct generated_runtime_frame frame; int x, y, depth, alpha, definition, state_slot, initial_state, visual; };
struct generated_runtime_entity { int visual, tile_x, tile_y, facing, blocks_movement, player_controlled, interaction_dialogue, definition, initially_present; };
struct generated_runtime_spawn { int tile_x, tile_y, facing; };
struct generated_runtime_trigger { int x, y, width, height, script, when, facing, condition_flag, condition_value; };
struct generated_runtime_hotspot { int x, y, width, height, script, facing, priority; };
struct generated_runtime_music { int sound, loop; float speed, volume; };
struct generated_runtime_sound { int sound, loop; float speed, volume; };
struct generated_runtime_text { const int *glyphs; int glyph_count, message; };
struct generated_runtime_language {
    const char *id;
    struct generated_runtime_text name;
};
struct generated_runtime_script_action { int op, a, b, c, d; };
struct generated_runtime_actor_position { int scene, x, y, facing; };
struct generated_runtime_script {
    const struct generated_runtime_script_action *actions;
    const struct generated_runtime_text *speech;
    int action_count, speech_count;
};
struct generated_runtime_schedule_step { int op, scene, x, y, facing, delay_min, delay_max, target, value; };
struct generated_runtime_schedule {
    const struct generated_runtime_schedule_step *steps;
    const int *branches;
    const struct generated_runtime_actor_position *positions;
    const struct generated_runtime_text *speech;
    int step_count, branch_count, position_count, entity, loop, next_schedule;
    int speech_count, ambient_speech_count;
    int speech_delay_min, speech_delay_max, speech_duration;
};
struct generated_runtime_dialogue_action { int flag, value, set_bits; };
enum generated_runtime_dialogue_comparison {
    GENERATED_RUNTIME_DIALOGUE_EQUALS,
    GENERATED_RUNTIME_DIALOGUE_NOT_EQUALS,
    GENERATED_RUNTIME_DIALOGUE_LESS_THAN,
    GENERATED_RUNTIME_DIALOGUE_HAS_BITS,
    GENERATED_RUNTIME_DIALOGUE_LACKS_BITS
};
struct generated_runtime_dialogue_condition { int flag, value, comparison; };
struct generated_runtime_glyph {
    int texture, min_x, min_y, max_x, max_y, hotspot_x, hotspot_y, advance;
};
struct generated_runtime_dialogue_speaker {
    const char *name;
    struct generated_runtime_text name_text;
    struct generated_runtime_frame portrait;
    unsigned int speech_color;
    int is_player, is_narrator, entity;
};
struct generated_runtime_achievement {
    unsigned int expected, initial;
    struct generated_runtime_text title, description;
    struct generated_runtime_frame icon;
};
struct generated_runtime_achievement_event { int kind, source, node, choice, achievement, bit; };
extern const struct generated_runtime_achievement generated_runtime_achievements[];
extern const unsigned int generated_runtime_achievement_signature;
extern const struct generated_runtime_frame generated_runtime_achievement_locked;
extern const struct generated_runtime_achievement_event generated_runtime_achievement_events[];
extern const int generated_runtime_achievement_event_count;
struct generated_runtime_dialogue_choice {
    const char *text;
    struct generated_runtime_text display;
    const struct generated_runtime_dialogue_action *actions;
    const struct generated_runtime_dialogue_condition *conditions;
    int action_count, condition_count, next_node, repeatable;
};
struct generated_runtime_dialogue_response {
    int node;
    const struct generated_runtime_dialogue_condition *conditions;
    int condition_count, repeatable;
};
struct generated_runtime_dialogue_node {
    const char *text;
    struct generated_runtime_text display;
    const struct generated_runtime_dialogue_choice *choices;
    int choice_count, next_node, speaker, end_script, auto_advance_frames;
    int music_track, hold_at_end, music_delay_frames, music_fade_out_frames;
    int cutscene_text_mode, cutscene_text_x, cutscene_text_y;
    int cutscene_text_width, cutscene_text_bottom, cutscene_text_rate;
    int cutscene_text_hold, cutscene_text_shadow, cutscene_finish_ranges, presentation_mode;
    const struct generated_runtime_dialogue_action *actions;
    int action_count;
    const struct generated_runtime_dialogue_response *responses;
    int response_count;
};
struct generated_runtime_cutscene_keyframe { int frame, value; };
struct generated_runtime_cutscene_layer {
    const int *images;
    const struct generated_runtime_cutscene_keyframe *x_keyframes;
    const struct generated_runtime_cutscene_keyframe *y_keyframes;
    const struct generated_runtime_cutscene_keyframe *alpha_keyframes;
    int image_count, x_keyframe_count, y_keyframe_count, alpha_keyframe_count;
    int first_node, last_node, x, y, clock_mode;
    int frame_delay, wrap_x_delay, wrap_x_step, alpha_frames;
};
struct generated_runtime_dialogue_start {
    int node, flag, value;
    const struct generated_runtime_dialogue_condition *conditions;
    int condition_count;
};
struct generated_runtime_dialogue {
    const struct generated_runtime_dialogue_speaker *speakers;
    int speaker_count;
    const struct generated_runtime_dialogue_node *nodes;
    int node_count;
    const struct generated_runtime_dialogue_start *starts;
    int start_count, end_script, presentation_mode;
    const struct generated_runtime_cutscene_layer *cutscene_layers;
    int cutscene_layer_count;
    int text_mode, text_x, text_y, text_width, text_bottom, text_rate;
    unsigned int background_color;
    int fade_in_frames;
    const struct generated_runtime_dialogue_action *start_actions;
    int start_action_count;
};
#define GENERATED_DIALOGUE_PRESENTATION_PANEL 0
#define GENERATED_DIALOGUE_PRESENTATION_MAP_BALLOON 1
#define GENERATED_DIALOGUE_PRESENTATION_CUTSCENE 2
#define GENERATED_DIALOGUE_PRESENTATION_NOTICE 3
#define GENERATED_DIALOGUE_PRESENTATION_AMBIENT 4
#define GENERATED_CUTSCENE_TEXT_NONE 0
#define GENERATED_CUTSCENE_TEXT_BUBBLE 1
#define GENERATED_CUTSCENE_TEXT_TYPEOVER 2
#define GENERATED_CUTSCENE_TEXT_SCROLL 3
#define GENERATED_CUTSCENE_CLOCK_NODE 0
#define GENERATED_CUTSCENE_CLOCK_SEQUENCE 1
#define GENERATED_CUTSCENE_CLOCK_RANGE 2
struct generated_runtime_scene {
    const char *display_name;
    int width, height, tile_size, entry_dialogue;
    const struct generated_runtime_background *background; int background_count;
    const struct generated_runtime_collision *collisions; int collision_count;
    const struct generated_runtime_navigation_blocker *navigation_blockers; int navigation_blocker_count;
    const struct generated_runtime_scenery *scenery; int scenery_count, stateful_scenery_count;
    const struct generated_runtime_entity *entities; int entity_count;
    const struct generated_runtime_spawn *spawns; int spawn_count;
    const struct generated_runtime_trigger *triggers; int trigger_count;
    const struct generated_runtime_hotspot *hotspots; int hotspot_count;
};
extern const struct generated_runtime_actor_visual generated_runtime_actor_visuals[];
extern const int generated_runtime_actor_visual_count;
extern const struct generated_runtime_actor generated_runtime_actors[];
extern const int generated_runtime_actor_count;
extern const struct generated_runtime_object_visual generated_runtime_object_visuals[];
extern const int generated_runtime_object_visual_count;
extern const struct generated_runtime_script generated_runtime_scripts[];
extern const int generated_runtime_script_count;
extern const struct generated_runtime_actor_position generated_runtime_script_positions[];
extern const int generated_runtime_script_position_count;
extern const struct generated_runtime_schedule generated_runtime_schedules[];
extern const int generated_runtime_schedule_count;
extern const struct generated_runtime_music generated_runtime_music[];
extern const int generated_runtime_music_count;
extern const struct generated_runtime_sound generated_runtime_effects[];
extern const int generated_runtime_effect_count;
extern const int generated_runtime_ui_sounds[3];
extern const struct generated_runtime_scene generated_runtime_scenes[];
extern const int generated_runtime_scene_count;
extern const int generated_runtime_initial_scene;
extern const int generated_runtime_initial_game_time;
extern const int generated_runtime_new_game_cutscene;
extern const int generated_runtime_title_cutscene;
extern const char generated_runtime_game_title[];
extern const char generated_runtime_default_player_name[];
extern const int generated_runtime_title_music;
struct generated_gameplay_music {
    int first, second, override_scene, override_track;
};
extern const struct generated_gameplay_music generated_runtime_gameplay_music;
extern const unsigned int generated_runtime_previous_save_fingerprint;
extern const int generated_runtime_save_signature[20];
extern const int generated_runtime_save_magic;
extern const struct generated_runtime_dialogue generated_runtime_dialogues[];
extern const int generated_runtime_dialogue_count;
extern const struct generated_runtime_glyph generated_runtime_glyphs[];
extern const int generated_runtime_glyph_count;
extern const int generated_runtime_space_advance;
extern const int generated_runtime_line_height;
extern const struct generated_runtime_language generated_runtime_languages[];
extern const int generated_runtime_language_count;
extern const struct generated_runtime_text generated_runtime_localized_texts[];
extern const int generated_runtime_localized_message_count;
extern const int generated_runtime_ui_text_messages[];
extern const struct generated_runtime_frame generated_runtime_title_background;
extern const struct generated_runtime_frame generated_runtime_title_logo;
extern const struct generated_runtime_frame generated_runtime_ui_icons[];
extern const struct generated_runtime_frame generated_runtime_cutscene_images[];
extern const int generated_runtime_cutscene_image_count;
#define GENERATED_RUNTIME_FLAG_COUNT %d
#define GENERATED_RUNTIME_FLAG_STORAGE_COUNT (GENERATED_RUNTIME_FLAG_COUNT > 0 ? GENERATED_RUNTIME_FLAG_COUNT : 1)
#define GENERATED_RUNTIME_STATEFUL_SCENERY_COUNT %d
#define GENERATED_RUNTIME_STATEFUL_STORAGE_COUNT (GENERATED_RUNTIME_STATEFUL_SCENERY_COUNT > 0 ? GENERATED_RUNTIME_STATEFUL_SCENERY_COUNT : 1)
#define GENERATED_RUNTIME_ENTITY_COUNT %d
#define GENERATED_RUNTIME_ENTITY_STORAGE_COUNT (GENERATED_RUNTIME_ENTITY_COUNT > 0 ? GENERATED_RUNTIME_ENTITY_COUNT : 1)
#define GENERATED_RUNTIME_DIALOGUE_USED_COUNT %d
#define GENERATED_RUNTIME_DIALOGUE_USED_STORAGE_COUNT (GENERATED_RUNTIME_DIALOGUE_USED_COUNT > 0 ? GENERATED_RUNTIME_DIALOGUE_USED_COUNT : 1)
%s
#define GENERATED_SCRIPT_SET_CONTROL 0
#define GENERATED_SCRIPT_SET_ENTITY_STATE 1
#define GENERATED_SCRIPT_WAIT 2
#define GENERATED_SCRIPT_SHOW_DIALOGUE 3
#define GENERATED_SCRIPT_CHANGE_SCENE 4
#define GENERATED_SCRIPT_PLAY_MUSIC 5
#define GENERATED_SCRIPT_START_SCHEDULE 6
#define GENERATED_SCRIPT_STOP_SCHEDULE 7
#define GENERATED_SCRIPT_SET_ENTITY_DIALOGUE 8
#define GENERATED_SCRIPT_SET_WALKABILITY 9
#define GENERATED_SCRIPT_SPEAK 10
#define GENERATED_SCRIPT_SET_FLAG 11
#define GENERATED_SCRIPT_SET_ACTOR_VISUAL 12
#define GENERATED_SCRIPT_SAVE_ACTOR_STATE 13
#define GENERATED_SCRIPT_WAIT_SCHEDULE 14
#define GENERATED_SCRIPT_FACE 15
#define GENERATED_SCRIPT_PLACE_ACTOR 16
#define GENERATED_SCRIPT_PLACE_ACTOR_RANDOM 17
#define GENERATED_SCRIPT_WALK_ACTOR 18
#define GENERATED_SCRIPT_WALK_ACTOR_RANDOM 19
#define GENERATED_SCRIPT_WAIT_ACTOR 20
#define GENERATED_SCHEDULE_MOVE 0
#define GENERATED_SCHEDULE_PLACE 1
#define GENERATED_SCHEDULE_WAIT 2
#define GENERATED_SCHEDULE_SET_OBJECT_STATE 3
#define GENERATED_SCHEDULE_TOGGLE_OBJECT_STATE 4
#define GENERATED_SCHEDULE_SPEAK 5
#define GENERATED_SCHEDULE_JUMP 6
#define GENERATED_SCHEDULE_RANDOM_JUMP 7
#define GENERATED_SCHEDULE_RESTORE_ACTOR_STATE 8
#define GENERATED_SCHEDULE_PLACE_RANDOM 9
#define GENERATED_SCHEDULE_FACE 10
#define GENERATED_TRIGGER_ENTER 0
#define GENERATED_TRIGGER_LEAVE 1
#endif
""" % (flag_count, stateful_scenery_count, entity_count, maximum_dialogue_nodes,
       "\n".join(
           f"#define GENERATED_UI_TEXT_{name} {index}"
           for index, name in enumerate(UI_TEXT_ROLES)) +
       f"\n#define GENERATED_UI_TEXT_COUNT {len(UI_TEXT_ROLES)}\n" +
       f"#define GENERATED_RUNTIME_ACHIEVEMENT_COUNT {achievement_count}\n" +
       "#define GENERATED_RUNTIME_ACHIEVEMENT_STORAGE_COUNT (GENERATED_RUNTIME_ACHIEVEMENT_COUNT > 0 ? GENERATED_RUNTIME_ACHIEVEMENT_COUNT : 1)\n" +
       "\n".join(f"#define GENERATED_UI_ICON_{name} {index}"
                 for index, name in enumerate(UI_ICON_ROLES)) +
       f"\n#define GENERATED_UI_ICON_COUNT {len(UI_ICON_ROLES)}" +
       "".join(f"\nextern const struct generated_runtime_nine_patch generated_runtime_nine_patch_{name};"
               for name in nine_patches))


def frame_initializer(frame: object, resource_index: dict[str, int]) -> str:
    if frame is None:
        return "{ -1, 0, 0, 0, 0, 0, 0, 0, 0, 1.0f, 1.0f }"
    frame = expect(frame, dict, "runtime frame")
    return "{ %d, %d, %d, %d, %d, %d, %d, %d, %d, %.8ff, %.8ff }" % (
        resource_index[str(frame["image"])], integer(frame.get("source_x", 0), "runtime frame source_x"),
        integer(frame.get("source_y", 0), "runtime frame source_y"),
        integer(frame["width"], "runtime frame width"),
        integer(frame["height"], "runtime frame height"),
        integer(frame.get("logical_width", frame["width"]), "runtime frame logical width"),
        integer(frame.get("logical_height", frame["height"]), "runtime frame logical height"),
        integer(frame["offset_x"], "runtime frame offset_x"),
        integer(frame["offset_y"], "runtime frame offset_y"),
        float(frame.get("scale_x", 1.0)), float(frame.get("scale_y", 1.0)),
    )


def runtime_source(scenes: list[dict[str, object]], visuals: list[dict[str, object]],
                   actors: list[dict[str, int]],
                   object_visuals: list[dict[str, object]], resources: list[str], initial_scene: str,
                   initial_game_time: int,
                   dialogues: list[dict[str, object]], scripts: list[dict[str, object]],
                   glyphs: list[dict[str, object]], space_advance: int,
                   line_height: int, localization: dict[str, object],
                   music: list[dict[str, object]], effects: list[dict[str, object]],
                   ui_sounds: list[int], schedules: list[dict[str, object]],
                   title_background: dict[str, object],
                   title_logo: dict[str, object] | None,
                   ui_icons: list[dict[str, object] | None],
                   nine_patches: dict[str, dict],
                   cutscene_images: list[dict[str, object]],
                   new_game_cutscene: int, title_cutscene: int, game_title: str,
                   title_music: int, gameplay_music: tuple[int, int, int, int],
                   previous_save_fingerprint: int, save_signature: list[int],
                   save_magic: int, achievements: list[dict], achievement_locked: dict | None,
                   achievement_events: list[tuple]) -> str:
    resource_index = {path: index for index, path in enumerate(resources)}
    lines = ["/* Generated by tools/content_compiler/compile_content.py; do not edit. */", '#include "content_scene_data.h"', ""]
    lines.append(achievement_source(achievements, achievement_locked, achievement_events, resource_index))
    lines.append("const struct generated_runtime_frame generated_runtime_title_background = " +
                 frame_initializer(title_background, resource_index) + ";\n")
    lines.append("const struct generated_runtime_frame generated_runtime_title_logo = " +
                 frame_initializer(title_logo, resource_index) + ";\n")
    lines.append("const struct generated_runtime_frame generated_runtime_ui_icons[] = {")
    for icon in ui_icons:
        lines.append("    " + frame_initializer(icon, resource_index) + ",")
    lines.append("};\n")
    for name, patch in nine_patches.items():
        frame = frame_initializer(patch, resource_index)
        insets = ", ".join(map(str, patch["insets"]))
        lines.append(f"const struct generated_runtime_nine_patch generated_runtime_nine_patch_{name} = "
                     f"{{ {frame}, {insets} }};")
    lines.append("const struct generated_runtime_frame generated_runtime_cutscene_images[] = {")
    if cutscene_images:
        for frame in cutscene_images:
            lines.append("    " + frame_initializer(frame, resource_index) + ",")
    else:
        lines.append("    { -1, 0, 0, 0, 0, 0, 0 },")
    lines.append("};")
    lines.append(f"const int generated_runtime_cutscene_image_count = {len(cutscene_images)};\n")
    lines.append("const struct generated_runtime_music generated_runtime_music[] = {")
    for sound, track in enumerate(music):
        lines.append("    { %d, %d, %.8gf, %.8gf }," % (
            sound, track["loop"], track["speed"], track["volume"]))
    lines.append("};")
    lines.append(f"const int generated_runtime_music_count = {len(music)};\n")
    lines.append("const struct generated_runtime_sound generated_runtime_effects[] = {")
    for effect_index, effect in enumerate(effects):
        lines.append("    { %d, %d, %.8gf, %.8gf }," % (
            len(music) + effect_index, effect["loop"],
            effect["speed"], effect["volume"]))
    if not effects:
        lines.append("    { -1, 0, 1.0f, 0.0f },")
    lines.append("};")
    lines.append(f"const int generated_runtime_effect_count = {len(effects)};")
    lines.append("const int generated_runtime_ui_sounds[3] = { " +
                 ", ".join(str(index) for index in ui_sounds) + " };\n")
    lines.append("const struct generated_runtime_actor generated_runtime_actors[] = {")
    for actor in actors:
        lines.append("    { %d, %d, %d, %d, 0x%08Xu, %d, %d, %d, %d }," % (
            actor["visual"], actor["blocks_movement"], actor["player_controlled"],
            actor["interaction_dialogue"], actor["speech_color"],
            actor["initial_scene"], actor["initial_x"],
            actor["initial_y"], actor["initial_facing"]))
    lines.append("};")
    lines.append(f"const int generated_runtime_actor_count = {len(actors)};\n")
    for index, scene in enumerate(scenes):
        lines.append(f"static const struct generated_runtime_background generated_runtime_background_{index}[] = {{")
        for item in scene["background"]:
            frame = {"image": item["image"], "source_x": item.get("source_x", 0),
                     "source_y": item.get("source_y", 0), "width": item["width"],
                     "height": item["height"], "logical_width": item["logical_width"],
                     "logical_height": item["logical_height"], "offset_x": 0, "offset_y": 0}
            lines.append("    { %s, %d, %d }," % (frame_initializer(frame, resource_index), integer(item["x"], "runtime background x"), integer(item["y"], "runtime background y")))
        lines.append("};")
        lines.append(f"static const struct generated_runtime_collision generated_runtime_collisions_{index}[] = {{")
        for collision in scene["collisions"]:
            lines.append("    { %d, %d, %d, %d, %d }," % (collision["x"], collision["y"], collision["width"], collision["height"], collision["walkability"]))
        lines.append("};")
        lines.append(f"static const struct generated_runtime_navigation_blocker generated_runtime_navigation_blockers_{index}[] = {{")
        for blocker in scene["navigation_blockers"]:
            lines.append("    { %d, %d, %d, %d }," % (
                blocker["x"], blocker["y"], blocker["width"], blocker["height"]))
        lines.append("};")
        lines.append(f"static const struct generated_runtime_scenery generated_runtime_scenery_{index}[] = {{")
        for item in scene["scenery"]:
            frame = {"image": item["image"], "source_x": item.get("source_x", 0),
                     "source_y": item.get("source_y", 0), "width": item["width"],
                     "height": item["height"], "logical_width": item["logical_width"],
                     "logical_height": item["logical_height"], "offset_x": 0, "offset_y": 0}
            lines.append("    { %s, %d, %d, %d, %d, %d, %d, %d, %d }," % (
                frame_initializer(frame, resource_index), integer(item["x"], "runtime scenery x"),
                integer(item["y"], "runtime scenery y"), integer(item["depth"], "runtime scenery depth"),
                integer(item.get("alpha", 255), "runtime scenery alpha"),
                integer(item.get("definition", -1), "runtime scenery definition"),
                integer(item.get("state_slot", -1), "runtime scenery state slot"),
                integer(item.get("initial_state", 0), "runtime scenery initial state"),
                integer(item.get("visual", -1), "runtime scenery visual")))
        lines.append("};")
        lines.append(f"static const struct generated_runtime_entity generated_runtime_entities_{index}[] = {{")
        for entity in scene["entities"]:
            lines.append("    { %d, %d, %d, %d, %d, %d, %d, %d, %d }," % (
                entity["visual"], entity["tile_x"], entity["tile_y"], entity["facing"],
                entity["blocks_movement"], entity["player_controlled"],
                entity["interaction_dialogue"], entity["definition"], entity["initially_present"]))
        lines.append("};\n")
        lines.append(f"static const struct generated_runtime_spawn generated_runtime_spawns_{index}[] = {{")
        for spawn in scene["spawns"]:
            lines.append("    { %d, %d, %d }," % (
                spawn["tile_x"], spawn["tile_y"], spawn["facing"]))
        lines.append("};")
        lines.append(f"static const struct generated_runtime_trigger generated_runtime_triggers_{index}[] = {{")
        for trigger in scene["triggers"]:
            lines.append("    { %d, %d, %d, %d, %d, %d, %d, %d, %d }," % (
                trigger["x"], trigger["y"], trigger["width"], trigger["height"],
                trigger["script"], trigger["when"], trigger["facing"],
                trigger["condition_flag"], trigger["condition_value"]))
        lines.append("};\n")
        lines.append(f"static const struct generated_runtime_hotspot generated_runtime_hotspots_{index}[] = {{")
        for hotspot in scene["hotspots"]:
            lines.append("    { %d, %d, %d, %d, %d, %d, %d }," % (
                hotspot["x"], hotspot["y"], hotspot["width"], hotspot["height"],
                hotspot["script"], hotspot["facing"], hotspot["priority"]))
        lines.append("};\n")
    lines.append("const struct generated_runtime_actor_visual generated_runtime_actor_visuals[] = {")
    for visual in visuals:
        lines.append(f"    {{ {visual['base_x']}, {visual['base_y']},")
        lines.append("      {")
        for direction in range(4):
            frames = visual["frames"][0][direction * 4:direction * 4 + 4]
            lines.append("        { " + ", ".join(frame_initializer(frame, resource_index) for frame in frames) + " },")
        lines.append("      },")
        lines.append("      { " + ", ".join(str(value) for value in visual["standing_count"]) + " },")
        lines.append("      { " + ", ".join(str(value) for value in visual["standing_delay"]) + " },")
        lines.append("      {")
        for direction in range(4):
            frames = visual["frames"][1][direction * 4:direction * 4 + 4]
            lines.append("        { " + ", ".join(frame_initializer(frame, resource_index) for frame in frames) + " },")
        lines.append("      },")
        lines.append("      { " + ", ".join(str(value) for value in visual["walk_count"]) + " } },")
    lines.append("};")
    lines.append(f"const int generated_runtime_actor_visual_count = {len(visuals)};\n")
    for index, visual in enumerate(object_visuals):
        lines.append(f"static const struct generated_runtime_frame generated_runtime_object_frames_{index}[] = {{")
        lines.extend("    %s," % frame_initializer(frame, resource_index) for frame in visual["frames"])
        lines.append("};")
        lines.append(f"static const int generated_runtime_object_delays_{index}[] = {{ " +
                     ", ".join(str(value) for value in visual["frame_delays"]) + " };")
    lines.append("const struct generated_runtime_object_visual generated_runtime_object_visuals[] = {")
    for index, visual in enumerate(object_visuals):
        cycle_delay = sum(int(value) for value in visual["frame_delays"])
        lines.append(
            f"    {{ generated_runtime_object_frames_{index}, "
            f"generated_runtime_object_delays_{index}, {len(visual['frames'])}, "
            f"{cycle_delay} }},")
    lines.append("};")
    lines.append(f"const int generated_runtime_object_visual_count = {len(object_visuals)};\n")
    script_position_offsets: list[int] = []
    shared_script_positions: list[tuple[int, int, int, int]] = []
    for script in scripts:
        script_positions = list(script["positions"])
        position_offset = -1
        for candidate in range(len(shared_script_positions) - len(script_positions) + 1):
            if shared_script_positions[candidate:candidate + len(script_positions)] == script_positions:
                position_offset = candidate
                break
        if position_offset < 0:
            position_offset = len(shared_script_positions)
            shared_script_positions.extend(script_positions)
        script_position_offsets.append(position_offset)
    if shared_script_positions:
        lines.append(
            "const struct generated_runtime_actor_position "
            "generated_runtime_script_positions[] = {")
        lines.extend("    { %d, %d, %d, %d }," % position
                     for position in shared_script_positions)
        lines.append("};")
    else:
        lines.append(
            "const struct generated_runtime_actor_position "
            "generated_runtime_script_positions[1] = { { 0, 0, 0, 0 } };")
    lines.append(
        f"const int generated_runtime_script_position_count = "
        f"{len(shared_script_positions)};\n")
    for index, script in enumerate(scripts):
        speech = script.get("speech")
        if speech is not None:
            for line_index, line_glyphs in enumerate(speech["line_glyphs"]):
                lines.append(
                    f"static const int generated_runtime_script_speech_glyphs_{index}_{line_index}[] = {{ " +
                    ", ".join(str(glyph) for glyph in line_glyphs) + " };")
            lines.append(f"static const struct generated_runtime_text generated_runtime_script_speech_{index}[] = {{")
            for line_index, line_glyphs in enumerate(speech["line_glyphs"]):
                lines.append(
                    f"    {{ generated_runtime_script_speech_glyphs_{index}_{line_index}, "
                    f"{len(line_glyphs)}, {speech['line_messages'][line_index]} }},")
            lines.append("};")
        lines.append(f"static const struct generated_runtime_script_action generated_runtime_script_actions_{index}[] = {{")
        for action in script["actions"]:
            emitted_action = action
            if action[0] in (16, 17, 18, 19):
                emitted_action = (action[0], action[1],
                                  action[2] + script_position_offsets[index],
                                  action[3], action[4])
            lines.append("    { %d, %d, %d, %d, %d }," % emitted_action)
        lines.append("};")
    lines.append("const struct generated_runtime_script generated_runtime_scripts[] = {")
    for index, script in enumerate(scripts):
        speech = script.get("speech")
        speech_name = f"generated_runtime_script_speech_{index}" if speech is not None else "0"
        speech_count = len(speech["lines"]) if speech is not None else 0
        lines.append(
            f"    {{ generated_runtime_script_actions_{index}, {speech_name}, "
            f"{len(script['actions'])}, {speech_count} }},")
    lines.append("};")
    lines.append(f"const int generated_runtime_script_count = {len(scripts)};\n")
    for index, schedule in enumerate(schedules):
        lines.append(f"static const struct generated_runtime_schedule_step generated_runtime_schedule_steps_{index}[] = {{")
        lines.extend("    { %d, %d, %d, %d, %d, %d, %d, %d, %d }," % step
                     for step in schedule["steps"])
        lines.append("};")
        if schedule["branches"]:
            lines.append(f"static const int generated_runtime_schedule_branches_{index}[] = {{ " +
                         ", ".join(str(branch) for branch in schedule["branches"]) + " };")
        if schedule["positions"]:
            lines.append(
                f"static const struct generated_runtime_actor_position "
                f"generated_runtime_schedule_positions_{index}[] = {{")
            lines.extend("    { %d, %d, %d, %d }," % position
                         for position in schedule["positions"])
            lines.append("};")
        speech = schedule.get("speech")
        if speech is not None:
            for line_index, line_glyphs in enumerate(speech["line_glyphs"]):
                lines.append(
                    f"static const int generated_runtime_schedule_speech_glyphs_{index}_{line_index}[] = {{ " +
                    ", ".join(str(glyph) for glyph in line_glyphs) + " };")
            lines.append(f"static const struct generated_runtime_text generated_runtime_schedule_speech_{index}[] = {{")
            for line_index, line_glyphs in enumerate(speech["line_glyphs"]):
                lines.append(
                    f"    {{ generated_runtime_schedule_speech_glyphs_{index}_{line_index}, "
                    f"{len(line_glyphs)}, {speech['line_messages'][line_index]} }},")
            lines.append("};")
    lines.append("const struct generated_runtime_schedule generated_runtime_schedules[] = {")
    for index, schedule in enumerate(schedules):
        speech = schedule.get("speech")
        branches_name = (f"generated_runtime_schedule_branches_{index}"
                         if schedule["branches"] else "0")
        positions_name = (f"generated_runtime_schedule_positions_{index}"
                          if schedule["positions"] else "0")
        speech_name = f"generated_runtime_schedule_speech_{index}" if speech is not None else "0"
        speech_count = len(speech["lines"]) if speech is not None else 0
        ambient_count = speech["ambient_count"] if speech is not None else 0
        delay_min = speech["delay_min"] if speech is not None else 0
        delay_max = speech["delay_max"] if speech is not None else 0
        duration = speech["duration"] if speech is not None else 0
        lines.append(
            f"    {{ generated_runtime_schedule_steps_{index}, {branches_name}, "
            f"{positions_name}, {speech_name}, "
            f"{len(schedule['steps'])}, {len(schedule['branches'])}, "
            f"{len(schedule['positions'])}, "
            f"{schedule['entity']}, {schedule['loop']}, {schedule['next']}, "
            f"{speech_count}, {ambient_count}, {delay_min}, {delay_max}, {duration} }},")
    lines.append("};")
    lines.append(f"const int generated_runtime_schedule_count = {len(schedules)};\n")
    lines.append("const struct generated_runtime_glyph generated_runtime_glyphs[] = {")
    for glyph in glyphs:
        lines.append("    { %d, %d, %d, %d, %d, %d, %d, %d }," % (
            resource_index[str(glyph["image"])], glyph["x"], glyph["y"],
            glyph["x"] + glyph["width"] - 1, glyph["y"] + glyph["height"] - 1,
            glyph["x"] + glyph["origin_x"],
            glyph["y"] + glyph["origin_y"],
            glyph["advance"],
        ))
    lines.append("};")
    lines.append(f"const int generated_runtime_glyph_count = {len(glyphs)};")
    lines.append(f"const int generated_runtime_space_advance = {space_advance};\n")
    lines.append(f"const int generated_runtime_line_height = {line_height};\n")
    languages = expect(localization["languages"], list, "runtime languages")
    localized_glyphs = expect(localization["glyphs"], list, "localized glyphs")
    messages = expect(localization["messages"], list, "localized messages")
    for language_index, language_texts in enumerate(localized_glyphs):
        flattened = [glyph for text in language_texts for glyph in text]
        lines.append(
            f"static const int generated_runtime_language_glyphs_{language_index}[] = {{ " +
            ", ".join(str(glyph) for glyph in flattened) + " };")
    lines.append(
        "const struct generated_runtime_text generated_runtime_localized_texts[] = {")
    for language_index, language_texts in enumerate(localized_glyphs):
        offset = 0
        for message, text_glyphs in enumerate(language_texts):
            lines.append(
                f"    {{ generated_runtime_language_glyphs_{language_index} + "
                f"{offset}, {len(text_glyphs)}, {message} }},")
            offset += len(text_glyphs)
    lines.append("};")
    lines.append(
        f"const int generated_runtime_localized_message_count = {len(messages)};\n")
    for language_index, language in enumerate(languages):
        name_glyphs = expect(language["name_glyphs"], list, "language name glyphs")
        lines.append(
            f"static const int generated_runtime_language_name_{language_index}[] = {{ " +
            ", ".join(str(glyph) for glyph in name_glyphs) + " };")
    lines.append("const struct generated_runtime_language generated_runtime_languages[] = {")
    for language_index, language in enumerate(languages):
        name_glyphs = expect(language["name_glyphs"], list, "language name glyphs")
        lines.append(
            "    { %s, { generated_runtime_language_name_%d, %d, -1 } }," % (
                json.dumps(language["id"]), language_index, len(name_glyphs)))
    lines.append("};")
    lines.append(f"const int generated_runtime_language_count = {len(languages)};")
    lines.append("const int generated_runtime_ui_text_messages[] = { " +
                 ", ".join(str(value) for value in localization["ui_messages"]) +
                 " };\n")
    for dialogue_index, dialogue in enumerate(dialogues):
        for layer_index, layer in enumerate(dialogue["cutscene_layers"]):
            lines.append(
                f"static const int generated_runtime_cutscene_images_{dialogue_index}_{layer_index}[] = {{ " +
                ", ".join(str(image) for image in layer["images"]) + " };")
            for track_name in ("x", "y", "alpha"):
                keyframes = layer[f"{track_name}_keyframes"]
                if keyframes:
                    lines.append(
                        f"static const struct generated_runtime_cutscene_keyframe "
                        f"generated_runtime_cutscene_{track_name}_{dialogue_index}_{layer_index}[] = {{")
                    lines.extend(
                        "    { %d, %d }," % (keyframe["frame"], keyframe["value"])
                        for keyframe in keyframes)
                    lines.append("};")
        if dialogue["cutscene_layers"]:
            lines.append(
                f"static const struct generated_runtime_cutscene_layer "
                f"generated_runtime_cutscene_layers_{dialogue_index}[] = {{")
            for layer_index, layer in enumerate(dialogue["cutscene_layers"]):
                track_names = [
                    (f"generated_runtime_cutscene_{track}_{dialogue_index}_{layer_index}"
                     if layer[f"{track}_keyframes"] else "0")
                    for track in ("x", "y", "alpha")
                ]
                lines.append(
                    "    { generated_runtime_cutscene_images_%d_%d, %s, %s, %s, "
                    "%d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d }," % (
                        dialogue_index, layer_index, *track_names,
                        len(layer["images"]), len(layer["x_keyframes"]),
                        len(layer["y_keyframes"]), len(layer["alpha_keyframes"]),
                        layer["first_node"], layer["last_node"],
                        layer["x"], layer["y"], layer["clock_mode"],
                        layer["frame_delay"], layer["wrap_delay"],
                        layer["wrap_step"], layer["alpha_frames"]))
            lines.append("};")
        if dialogue["start_actions"]:
            lines.append(f"static const struct generated_runtime_dialogue_action generated_runtime_dialogue_start_actions_{dialogue_index}[] = {{")
            lines.extend("    { %d, %d, %d }," % (a["flag"], a["value"], a["op"])
                         for a in dialogue["start_actions"])
            lines.append("};")
        for start_index, start in enumerate(dialogue["starts"]):
            if start["conditions"]:
                lines.append(f"static const struct generated_runtime_dialogue_condition generated_runtime_start_conditions_{dialogue_index}_{start_index}[] = {{")
                lines.extend("    { %d, %d, %s }," % (
                    condition["flag"], condition["value"], {
                        "equals": "GENERATED_RUNTIME_DIALOGUE_EQUALS",
                        "not_equals": "GENERATED_RUNTIME_DIALOGUE_NOT_EQUALS",
                        "less_than": "GENERATED_RUNTIME_DIALOGUE_LESS_THAN",
                        "has_bits": "GENERATED_RUNTIME_DIALOGUE_HAS_BITS",
                        "lacks_bits": "GENERATED_RUNTIME_DIALOGUE_LACKS_BITS",
                    }[str(condition["comparison"])]) for condition in start["conditions"])
                lines.append("};")
        lines.append(f"static const struct generated_runtime_dialogue_start generated_runtime_dialogue_starts_{dialogue_index}[] = {{")
        for start_index, start in enumerate(dialogue["starts"]):
            flag = -1 if start["flag"] is None else start["flag"]
            conditions = (f"generated_runtime_start_conditions_{dialogue_index}_{start_index}"
                          if start["conditions"] else "0")
            lines.append("    { %d, %d, %d, %s, %d }," % (
                start["node"], flag, start["value"], conditions, len(start["conditions"])))
        lines.append("};")
        for speaker_index, speaker in enumerate(dialogue["speakers"]):
            lines.append(f"static const int generated_runtime_dialogue_speaker_glyphs_{dialogue_index}_{speaker_index}[] = {{ " +
                         ", ".join(str(glyph) for glyph in speaker["name_glyphs"]) + " };")
        lines.append(f"static const struct generated_runtime_dialogue_speaker generated_runtime_dialogue_speakers_{dialogue_index}[] = {{")
        for speaker_index, speaker in enumerate(dialogue["speakers"]):
            portrait = None
            if speaker["portrait"] is not None:
                portrait = {
                    "image": speaker["portrait"],
                    "source_x": speaker.get("portrait_source_x", 0),
                    "source_y": speaker.get("portrait_source_y", 0),
                    "width": speaker["portrait_width"],
                    "height": speaker["portrait_height"],
                    "offset_x": 0,
                    "offset_y": 0,
                }
            lines.append("    { %s, { generated_runtime_dialogue_speaker_glyphs_%d_%d, %d, %d }, %s, 0x%08X, %d, %d, %d }," % (
                json.dumps(speaker["name"]), dialogue_index, speaker_index,
                len(speaker["name_glyphs"]), speaker["name_message"],
                frame_initializer(portrait, resource_index), speaker["speech_color"],
                int(speaker["role"] == "player"),
                int(speaker["role"] == "narrator"), speaker["entity_index"],
            ))
        lines.append("};")
        for node_index, node in enumerate(dialogue["nodes"]):
            lines.append(f"static const int generated_runtime_dialogue_node_glyphs_{dialogue_index}_{node_index}[] = {{ " +
                         ", ".join(str(glyph) for glyph in node["text_glyphs"]) + " };")
            if node["choices_owner"] != node_index:
                continue
            for choice_index, choice in enumerate(node["choices"]):
                lines.append(f"static const int generated_runtime_dialogue_choice_glyphs_{dialogue_index}_{node_index}_{choice_index}[] = {{ " +
                             ", ".join(str(glyph) for glyph in choice["text_glyphs"]) + " };")
                conditions = choice["conditions"]
                if conditions:
                    lines.append(f"static const struct generated_runtime_dialogue_condition generated_runtime_dialogue_conditions_{dialogue_index}_{node_index}_{choice_index}[] = {{")
                    lines.extend("    { %d, %d, %s }," % (
                        condition["flag"], condition["value"], {
                            "equals": "GENERATED_RUNTIME_DIALOGUE_EQUALS",
                            "not_equals": "GENERATED_RUNTIME_DIALOGUE_NOT_EQUALS",
                            "less_than": "GENERATED_RUNTIME_DIALOGUE_LESS_THAN",
                        "has_bits": "GENERATED_RUNTIME_DIALOGUE_HAS_BITS",
                        "lacks_bits": "GENERATED_RUNTIME_DIALOGUE_LACKS_BITS",
                        }[str(condition["comparison"])])
                                 for condition in conditions)
                    lines.append("};")
                actions = choice["actions"]
                if actions:
                    lines.append(f"static const struct generated_runtime_dialogue_action generated_runtime_dialogue_actions_{dialogue_index}_{node_index}_{choice_index}[] = {{")
                    lines.extend("    { %d, %d, %d }," % (action["flag"], action["value"], action["op"]) for action in actions)
                    lines.append("};")
            if node["choices"]:
                lines.append(f"static const struct generated_runtime_dialogue_choice generated_runtime_dialogue_choices_{dialogue_index}_{node_index}[] = {{")
                for choice_index, choice in enumerate(node["choices"]):
                    actions = choice["actions"]
                    action_name = (f"generated_runtime_dialogue_actions_{dialogue_index}_{node_index}_{choice_index}"
                                   if actions else "0")
                    conditions = choice["conditions"]
                    condition_name = (f"generated_runtime_dialogue_conditions_{dialogue_index}_{node_index}_{choice_index}"
                                      if conditions else "0")
                    lines.append("    { %s, { generated_runtime_dialogue_choice_glyphs_%d_%d_%d, %d, %d }, %s, %s, %d, %d, %d, %d }," % (
                        json.dumps(choice["text"]), dialogue_index, node_index, choice_index,
                        len(choice["text_glyphs"]), choice["text_message"],
                        action_name, condition_name, len(actions),
                        len(conditions), choice["next"], int(choice["repeatable"])))
                lines.append("};")
        for node_index, node in enumerate(dialogue["nodes"]):
            prefix = f"generated_runtime_dialogue_node_{dialogue_index}_{node_index}"
            if node["actions"]:
                lines.append(f"static const struct generated_runtime_dialogue_action {prefix}_actions[] = {{")
                lines.extend("    { %d, %d, %d }," % (a["flag"], a["value"], a["op"]) for a in node["actions"])
                lines.append("};")
            for response_index, response in enumerate(node["responses"]):
                if response["conditions"]:
                    lines.append(f"static const struct generated_runtime_dialogue_condition {prefix}_conditions_{response_index}[] = {{")
                    lines.extend("    { %d, %d, %s }," % (c["flag"], c["value"], {
                        "equals": "GENERATED_RUNTIME_DIALOGUE_EQUALS",
                        "not_equals": "GENERATED_RUNTIME_DIALOGUE_NOT_EQUALS",
                        "less_than": "GENERATED_RUNTIME_DIALOGUE_LESS_THAN",
                        "has_bits": "GENERATED_RUNTIME_DIALOGUE_HAS_BITS",
                        "lacks_bits": "GENERATED_RUNTIME_DIALOGUE_LACKS_BITS",
                    }[c["comparison"]]) for c in response["conditions"])
                    lines.append("};")
            if node["responses"]:
                lines.append(f"static const struct generated_runtime_dialogue_response {prefix}_responses[] = {{")
                for response_index, response in enumerate(node["responses"]):
                    conditions = f"{prefix}_conditions_{response_index}" if response["conditions"] else "0"
                    lines.append("    { %d, %s, %d, %d }," % (
                        response["node"], conditions, len(response["conditions"]), response["repeatable"]))
                lines.append("};")
        lines.append(f"static const struct generated_runtime_dialogue_node generated_runtime_dialogue_nodes_{dialogue_index}[] = {{")
        for node_index, node in enumerate(dialogue["nodes"]):
            choices_name = (f"generated_runtime_dialogue_choices_{dialogue_index}_{node['choices_owner']}"
                            if node["choices"] else "0")
            lines.append("    { %s, { generated_runtime_dialogue_node_glyphs_%d_%d, %d, %d }, %s, "
                         "%d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %d, %s, %d, %s, %d }," % (
                json.dumps(node["text"]), dialogue_index, node_index,
                len(node["text_glyphs"]), node["text_message"],
                choices_name, len(node["choices"]), node["next"], node["speaker"],
                node["on_end"], node["auto_advance_frames"], node["music_track"],
                node["hold_at_end"], node["music_delay_frames"],
                node["music_fade_out_frames"], node["cutscene_text_mode"],
                node["cutscene_text_x"], node["cutscene_text_y"],
                node["cutscene_text_width"], node["cutscene_text_bottom"],
                node["cutscene_text_rate"], node["cutscene_text_hold"],
                node["cutscene_text_shadow"], node["cutscene_finish_ranges"], node["presentation_mode"],
                f"generated_runtime_dialogue_node_{dialogue_index}_{node_index}_actions" if node["actions"] else "0",
                len(node["actions"]),
                f"generated_runtime_dialogue_node_{dialogue_index}_{node_index}_responses" if node["responses"] else "0",
                len(node["responses"])))
        lines.append("};")
    lines.append("const struct generated_runtime_dialogue generated_runtime_dialogues[] = {")
    for index, dialogue in enumerate(dialogues):
        layers_name = (f"generated_runtime_cutscene_layers_{index}"
                       if dialogue["cutscene_layers"] else "0")
        lines.append(
            "    { generated_runtime_dialogue_speakers_%d, %d, "
            "generated_runtime_dialogue_nodes_%d, %d, "
            "generated_runtime_dialogue_starts_%d, %d, %d, %d, %s, %d, "
            "%d, %d, %d, %d, %d, %d, %u, %d, %s, %d }," % (
                index, len(dialogue["speakers"]), index, len(dialogue["nodes"]),
                index, len(dialogue["starts"]), dialogue["on_end"],
                dialogue["presentation_mode"], layers_name,
                len(dialogue["cutscene_layers"]), dialogue["text_mode"],
                dialogue["text_x"], dialogue["text_y"], dialogue["text_width"],
                dialogue["text_bottom"], dialogue["text_rate"],
                dialogue["background_color"], dialogue["fade_in_frames"],
                f"generated_runtime_dialogue_start_actions_{index}" if dialogue["start_actions"] else "0",
                len(dialogue["start_actions"])))
    lines.append("};")
    lines.append(f"const int generated_runtime_dialogue_count = {len(dialogues)};\n")
    lines.append("const struct generated_runtime_scene generated_runtime_scenes[] = {")
    for index, scene in enumerate(scenes):
        lines.append("    { %s, %d, %d, %d, %d, generated_runtime_background_%d, %d, generated_runtime_collisions_%d, %d, generated_runtime_navigation_blockers_%d, %d, generated_runtime_scenery_%d, %d, %d, generated_runtime_entities_%d, %d, generated_runtime_spawns_%d, %d, generated_runtime_triggers_%d, %d, generated_runtime_hotspots_%d, %d }," % (
            json.dumps(scene["display_name"]), scene["width"], scene["height"],
            scene["tile_size"], scene["entry_dialogue"],
            index, len(scene["background"]), index, len(scene["collisions"]),
            index, len(scene["navigation_blockers"]),
            index, len(scene["scenery"]), scene["stateful_scenery_count"],
            index, len(scene["entities"]), index, len(scene["spawns"]),
            index, len(scene["triggers"]), index, len(scene["hotspots"])))
    lines.append("};")
    lines.append(f"const int generated_runtime_scene_count = {len(scenes)};")
    lines.append(f"const int generated_runtime_initial_scene = {[scene['id'] for scene in scenes].index(initial_scene)};")
    lines.append(f"const int generated_runtime_initial_game_time = {initial_game_time};")
    lines.append(f"const int generated_runtime_new_game_cutscene = {new_game_cutscene};")
    lines.append(f"const int generated_runtime_title_cutscene = {title_cutscene};")
    lines.append(f"const char generated_runtime_game_title[] = {json.dumps(game_title)};")
    lines.append("const char generated_runtime_default_player_name[] = " +
                 json.dumps(localization["default_player_name"]) + ";")
    lines.append(f"const int generated_runtime_title_music = {title_music};")
    lines.append("const struct generated_gameplay_music generated_runtime_gameplay_music = "
                 "{ %d, %d, %d, %d };" % gameplay_music)
    lines.append(f"const unsigned int generated_runtime_previous_save_fingerprint = "
                 f"{previous_save_fingerprint}u;")
    lines.append("const int generated_runtime_save_signature[20] = { " +
                 ", ".join(str(value) for value in save_signature) + " };")
    lines.append(f"const int generated_runtime_save_magic = {save_magic};")
    lines.append("")
    return "\n".join(lines)


def compile_content(project_root: Path) -> None:
    game_root = project_root / "gamedata"
    manifest = expect(load_jsonc(game_root / "manifest.jsonc"), dict, "manifest")
    if manifest.get("format") != "wastesedge-content-v1":
        raise ContentError("manifest format must be 'wastesedge-content-v1'")
    inputs = {category: [relative_input(game_root, item, category) for item in expect(manifest.get(category), list, f"manifest {category}")]
              for category in ("maps", "entities", "audio", "dialogue", "scripts", "schedules")}
    font_definition = relative_input(
        game_root, manifest.get("font"), "manifest font")
    languages = collect_languages(manifest, game_root)
    translation_variables, translation_variants = \
        collect_translation_substitutions(manifest)
    ui_texts = collect_ui_texts(manifest)
    entities = collect_entities(inputs["entities"])
    schedules = collect_schedules(inputs["schedules"], entities)
    music = collect_audio(inputs["audio"], game_root)
    effects = collect_effects(inputs["audio"], game_root)
    music_ids = {str(track["id"]) for track in music}
    effect_ids = {str(effect["id"]) for effect in effects}
    shared_audio_ids = music_ids & effect_ids
    if shared_audio_ids:
        raise ContentError(
            "audio IDs cannot be shared by music and effects: " +
            ", ".join(sorted(shared_audio_ids)))
    dialogue = collect_dialogue(inputs["dialogue"], entities, game_root)
    scripts = collect_scripts(inputs["scripts"], entities, dialogue, music_ids, schedules)
    for path in inputs["dialogue"]:
        document = expect(load_jsonc(path), dict, str(path))
        if "on_end" in document:
            on_end = identifier(document["on_end"], f"{path} on_end")
            if on_end not in scripts:
                raise ContentError(f"{path}: unknown on_end script {on_end!r}")
        for raw_node in expect(document.get("nodes"), list, f"{path}.nodes"):
            node = expect(raw_node, dict, f"{path}.nodes entry")
            if "on_end" not in node:
                continue
            node_id = identifier(node.get("id"), f"{path} node id")
            on_end = identifier(node["on_end"], f"{path} node {node_id} on_end")
            if on_end not in scripts:
                raise ContentError(f"{path}: node {node_id!r} has unknown on_end script {on_end!r}")
    scenes, tilesets = collect_scenes(inputs["maps"], entities, scripts, game_root)
    initial_scene = identifier(manifest.get("initial_scene"), "manifest initial_scene")
    if initial_scene not in scenes:
        raise ContentError(f"manifest initial_scene refers to unknown scene {initial_scene!r}")
    initial_game_time = integer(manifest.get("initial_game_time", 0),
                                "manifest initial_game_time")
    if initial_game_time < 0:
        raise ContentError("manifest initial_game_time must not be negative")
    title_background = manifest_frame(
        game_root, manifest.get("title_background"), "title_background")
    title_logo = manifest_frame(
        game_root, manifest.get("title_logo"), "title_logo", optional=True)
    raw_icons = expect(manifest.get("ui_icons", {}), dict, "manifest ui_icons")
    unknown_icons = set(raw_icons) - {role.lower() for role in UI_ICON_ROLES}
    if unknown_icons:
        raise ContentError("manifest ui_icons has unsupported roles: " + ", ".join(sorted(unknown_icons)))
    ui_icons = [manifest_frame(game_root, raw_icons.get(role.lower()),
                               f"ui_icons.{role.lower()}", optional=True)
                for role in UI_ICON_ROLES]
    nine_patches = manifest_nine_patches(game_root, manifest.get("ui_nine_patches", {}))
    for name in ("conversation", "notice", "system_window"):
        if name not in nine_patches:
            raise ContentError(f"manifest ui_nine_patches is missing {name}")
    achievements, achievement_locked = collect_achievements(manifest, game_root)
    achievement_frames = [entry["frame"] for entry in achievements]
    if achievement_locked is not None:
        achievement_frames.append(achievement_locked)
    cutscene_images: list[dict[str, object]] = []
    cutscene_image_ids: set[str] = set()
    try:
        from PIL import Image
    except ImportError as error:
        raise ContentError(f"cannot load cutscene images: {error}") from error
    for raw_image in expect(manifest.get("cutscene_images", []), list,
                            "manifest cutscene_images"):
        image_entry = expect(raw_image, dict, "manifest cutscene image")
        image_id = identifier(image_entry.get("id"), "manifest cutscene image id")
        if image_id in cutscene_image_ids:
            raise ContentError(f"duplicate cutscene image id: {image_id}")
        cutscene_image_ids.add(image_id)
        image_path = relative_input(game_root, image_entry.get("source"),
                                    f"cutscene image {image_id}")
        try:
            with Image.open(image_path) as source_image:
                image_width, image_height = source_image.size
        except OSError as error:
            raise ContentError(f"cannot load cutscene image {image_path}: {error}") from error
        source_rect = image_entry.get("rect")
        if source_rect is None:
            source_x = source_y = 0
            frame_width, frame_height = image_width, image_height
        else:
            source_rect = expect(source_rect, list, f"cutscene image {image_id} rect")
            if len(source_rect) != 4 or not all(isinstance(value, int) for value in source_rect):
                raise ContentError(f"cutscene image {image_id} rect must be [x, y, width, height]")
            source_x, source_y, frame_width, frame_height = source_rect
            if (source_x < 0 or source_y < 0 or frame_width <= 0 or frame_height <= 0 or
                    source_x + frame_width > image_width or source_y + frame_height > image_height):
                raise ContentError(f"cutscene image {image_id} rect lies outside {image_path}")
        scale_x, scale_y = image_scale(
            image_entry.get("scale"), f"manifest cutscene image {image_id}")
        cutscene_images.append({
            "id": image_id,
            "image": image_path.relative_to(game_root).as_posix(),
            "width": frame_width,
            "height": frame_height,
            "source_x": source_x,
            "source_y": source_y,
            "offset_x": 0,
            "offset_y": 0,
            "scale_x": scale_x,
            "scale_y": scale_y,
        })
    cutscene_images.sort(key=lambda item: str(item["id"]))
    cutscene_image_index = {
        str(image["id"]): index for index, image in enumerate(cutscene_images)
    }
    script_index = {script_id: index for index, script_id in enumerate(sorted(scripts))}
    music_index = {str(track["id"]): index for index, track in enumerate(music)}
    effect_index = {str(effect["id"]): index for index, effect in enumerate(effects)}
    game_title = expect(manifest.get("game_title"), str, "manifest game_title")
    if not game_title:
        raise ContentError("manifest game_title cannot be empty")
    save_signature_text = expect(
        manifest.get("save_signature"), str, "manifest save_signature")
    if not 1 <= len(save_signature_text) <= 19 or not save_signature_text.isascii():
        raise ContentError(
            "manifest save_signature must contain 1 through 19 ASCII characters")
    save_version = integer(manifest.get("save_version"), "manifest save_version")
    save_signature = [ord(character) for character in save_signature_text]
    save_signature.extend([0] * (19 - len(save_signature)))
    save_signature.append(save_version)
    save_magic_text = expect(manifest.get("save_magic"), str, "manifest save_magic")
    if len(save_magic_text) != 4 or not save_magic_text.isascii():
        raise ContentError("manifest save_magic must contain exactly four ASCII characters")
    save_magic = 0
    for character in save_magic_text:
        save_magic = (save_magic << 8) | ord(character)
    title_music_id = manifest.get("title_music")
    if title_music_id is None:
        title_music = -1
    else:
        title_music_id = identifier(title_music_id, "manifest title_music")
        if title_music_id not in music_index:
            raise ContentError(
                f"manifest title_music refers to unknown track {title_music_id!r}")
        title_music = music_index[title_music_id]
    raw_ui_sounds = expect(manifest.get("ui_sounds", {}), dict,
                           "manifest ui_sounds")
    unknown_ui_sounds = set(raw_ui_sounds) - {"move", "confirm", "cancel"}
    if unknown_ui_sounds:
        raise ContentError(
            "manifest ui_sounds has unknown roles: " +
            ", ".join(sorted(unknown_ui_sounds)))
    ui_sounds: list[int] = []
    for role in ("move", "confirm", "cancel"):
        effect_id = raw_ui_sounds.get(role)
        if effect_id is None:
            ui_sounds.append(-1)
            continue
        effect_id = identifier(effect_id, f"manifest ui_sounds {role}")
        if effect_id not in effect_index:
            raise ContentError(
                f"manifest ui_sounds {role} refers to unknown effect {effect_id!r}")
        ui_sounds.append(effect_index[effect_id])
    runtime_dialogue, script_dialogues, runtime_flags = runtime_dialogues(
        inputs["dialogue"], inputs["scripts"], entities, game_root,
        script_index, music_index, cutscene_image_index)
    dialogue_index = {str(item["id"]): index for index, item in enumerate(runtime_dialogue)}
    title_cutscene_id = manifest.get("title_cutscene")
    if title_cutscene_id is None:
        title_cutscene = -1
    else:
        title_cutscene_id = identifier(title_cutscene_id, "manifest title_cutscene")
        if title_cutscene_id not in dialogue_index:
            raise ContentError(
                f"manifest title_cutscene refers to unknown dialogue "
                f"{title_cutscene_id!r}")
        title_cutscene = dialogue_index[title_cutscene_id]
        if runtime_dialogue[title_cutscene]["presentation_mode"] != 2:
            raise ContentError("manifest title_cutscene must use cutscene presentation")
        title_starts = runtime_dialogue[title_cutscene]["starts"]
        if len(title_starts) != 1 or (title_starts[0]["flag"] is not None or title_starts[0]["conditions"]):
            raise ContentError(
                "manifest title_cutscene must have one unconditional start")
        if runtime_dialogue[title_cutscene]["on_end"] >= 0 or any(
                node["on_end"] >= 0 or node["choices"]
                for node in runtime_dialogue[title_cutscene]["nodes"]):
            raise ContentError(
                "manifest title_cutscene cannot use choices or script hooks")
    new_game_cutscene_id = manifest.get("new_game_cutscene")
    if new_game_cutscene_id is None:
        new_game_cutscene = -1
    else:
        new_game_cutscene_id = identifier(
            new_game_cutscene_id, "manifest new_game_cutscene")
        if new_game_cutscene_id not in dialogue_index:
            raise ContentError(
                f"manifest new_game_cutscene refers to unknown dialogue "
                f"{new_game_cutscene_id!r}")
        new_game_cutscene = dialogue_index[new_game_cutscene_id]
        if runtime_dialogue[new_game_cutscene]["presentation_mode"] != 2:
            raise ContentError("manifest new_game_cutscene must use cutscene presentation")
        opening_starts = runtime_dialogue[new_game_cutscene]["starts"]
        if len(opening_starts) != 1 or (opening_starts[0]["flag"] is not None or opening_starts[0]["conditions"]):
            raise ContentError(
                "manifest new_game_cutscene must have one unconditional start")
        if runtime_dialogue[new_game_cutscene]["on_end"] >= 0 or any(
                node["on_end"] >= 0 or node["choices"]
                for node in runtime_dialogue[new_game_cutscene]["nodes"]):
            raise ContentError(
                "manifest new_game_cutscene cannot use choices or script hooks")
    runtime_scenes, runtime_visuals, runtime_object_visuals, runtime_actors, actor_visuals, _ = runtime_scene_data(
        inputs["maps"], entities, game_root, script_dialogues, dialogue_index,
        script_index, {flag: index for index, flag in enumerate(runtime_flags)})
    runtime_schedule_data = runtime_schedules(schedules, entities, runtime_scenes)
    schedule_index = {str(item["id"]): index for index, item in enumerate(runtime_schedule_data)}
    runtime_script_data = runtime_scripts(
        inputs["scripts"], entities, dialogue_index, runtime_scenes, music_index, schedule_index,
        {flag: index for index, flag in enumerate(runtime_flags)}, actor_visuals)
    achievement_events = achievement_event_table(achievements, runtime_dialogue, runtime_script_data)
    for definition in entities.values():
        tilesets.update(str(path) for path in definition["visuals"].values())
    ordered = {"scenes": sorted(scenes), "tilesets": sorted(tilesets),
               "entities": sorted(entities), "music": sorted(music_ids),
               "effects": sorted(effect_ids),
               "achievements": [(entry["id"], entry["expected"], entry["initial"]) for entry in achievements],
               "dialogue": sorted(dialogue), "scripts": sorted(scripts),
               "schedules": sorted(schedules),
               "cutscene_images": sorted(cutscene_image_ids),
               "languages": [str(language["id"]) for language in languages]}
    digest = content_digest(ordered)
    gameplay_music = gameplay_music_settings(manifest.get("gameplay_music"), music, ordered["scenes"])
    appended_music = expect(manifest.get("save_compatible_appended_music", []), list,
                            "manifest save_compatible_appended_music")
    previous_save_fingerprint = 0
    if appended_music:
        # Older saves remain valid only when their track indices are a prefix.
        if ordered["music"][-len(appended_music):] != appended_music:
            raise ContentError("save_compatible_appended_music must be the trailing music IDs in order")
        previous_ids = dict(ordered, music=ordered["music"][:-len(appended_music)])
        previous_save_fingerprint = int(content_digest(previous_ids)[:8], 16)
    output_root = project_root / "generated"
    materialize_audio(music + effects, game_root, output_root)
    materialize_background_chunks(runtime_scenes, game_root, output_root)
    materialize_scenery_strips(runtime_scenes, game_root, output_root)
    materialize_scenery_sheets(runtime_scenes, game_root, output_root)
    materialize_character_sheets(runtime_visuals, game_root, output_root)
    runtime_glyphs, runtime_space_advance, runtime_line_height, localization = \
        materialize_dialogue_glyph_atlas(
            runtime_dialogue, runtime_schedule_data, runtime_script_data,
            game_root, output_root, font_definition, languages,
            translation_variables, translation_variants, ui_texts, achievements)
    background_logical, background_unique, background_atlases = materialize_runtime_atlases(
        background_atlas_references(runtime_scenes), game_root, output_root,
        "background-atlases", "backgrounds")
    runtime_atlas_root = output_root / "runtime-atlases"
    if runtime_atlas_root.is_dir():
        for obsolete in runtime_atlas_root.glob("sprites-*.png"):
            obsolete.unlink()
    actor_logical, actor_unique, actor_atlases = materialize_runtime_atlases(
        actor_atlas_references(runtime_visuals, runtime_dialogue),
        game_root, output_root, "runtime-atlases", "actors", prefer_fewer_pages=True)
    world_logical, world_unique, world_atlases = materialize_runtime_atlases(
        world_atlas_references(runtime_scenes, runtime_object_visuals, runtime_glyphs) +
        [(icon, "image", "source_x", "source_y") for icon in ui_icons if icon is not None] +
        [(patch, "image", "source_x", "source_y") for patch in nine_patches.values()] +
        [(frame, "image", "source_x", "source_y") for frame in achievement_frames],
        game_root, output_root, "runtime-atlases", "world")
    runtime_resources = collect_runtime_resources(runtime_scenes, runtime_visuals,
                                                  runtime_object_visuals,
                                                  runtime_dialogue, runtime_glyphs,
                                                  [str(title_background["image"])] +
                                                  ([] if title_logo is None else
                                                   [str(title_logo["image"])]) +
                                                  [str(image["image"]) for image in cutscene_images] +
                                                  [str(icon["image"]) for icon in ui_icons if icon is not None] +
                                                  [str(patch["image"]) for patch in nine_patches.values()] +
                                                  [str(frame["image"]) for frame in achievement_frames])
    maximum_cartridge_textures = 256
    if len(runtime_resources) > maximum_cartridge_textures:
        raise ContentError(
            f"compiled content needs {len(runtime_resources)} textures, but Vircon32 "
            f"cartridges support at most {maximum_cartridge_textures}; combine related "
            "images into atlases or remove unused visuals"
        )
    manifest_output = json.dumps({"format": "wastesedge-generated-v1", "signature": digest, **ordered}, indent=2, sort_keys=True) + "\n"
    header_lines = ["/* Generated by tools/content_compiler/compile_content.py; do not edit. */", "#ifndef WASTESEDGE_GENERATED_CONTENT_IDS_H", "#define WASTESEDGE_GENERATED_CONTENT_IDS_H", ""]
    for category, prefix in (("scenes", "GENERATED_SCENE"), ("tilesets", "GENERATED_TILESET"),
                             ("entities", "GENERATED_ENTITY"), ("music", "GENERATED_MUSIC"),
                             ("effects", "GENERATED_EFFECT"),
                             ("dialogue", "GENERATED_DIALOGUE"), ("scripts", "GENERATED_SCRIPT"),
                             ("schedules", "GENERATED_SCHEDULE"),
                             ("cutscene_images", "GENERATED_CUTSCENE_IMAGE")):
        header_lines.append(f"enum {prefix.lower()}_id {{")
        header_lines.extend(f"    {enum_name(prefix, value)} = {index}," for index, value in enumerate(ordered[category]))
        header_lines.append(f"    {prefix}_COUNT = {len(ordered[category])}")
        header_lines.append("};\n")
    header_lines.extend(["extern const char generated_content_signature[];", "#endif", ""])
    c_lines = ["/* Generated by tools/content_compiler/compile_content.py; do not edit. */", "#include \"content_ids.h\"", "", f"const char generated_content_signature[] = \"{digest}\";", ""]
    for category in ("scenes", "tilesets", "entities", "music", "effects", "dialogue", "scripts",
                     "schedules", "cutscene_images"):
        c_lines.append(f"const unsigned int generated_{category}_count = {len(ordered[category])};")
    c_lines.append("")
    write_output(output_root / "content_manifest.json", manifest_output)
    write_output(output_root / "achievement_manifest.json", json.dumps([
        {key: entry[key] for key in ("id", "title", "description", "points", "icon")}
        for entry in achievements], indent=2) + "\n")
    write_output(output_root / "content_ids.h", "\n".join(header_lines))
    write_output(output_root / "content_data.c", "\n".join(c_lines))
    stateful_scenery_count = sum(int(scene["stateful_scenery_count"])
                                 for scene in runtime_scenes)
    maximum_dialogue_nodes = max((len(dialogue["nodes"]) for dialogue in runtime_dialogue),
                                 default=0)
    write_output(output_root / "content_scene_data.h", runtime_header(
        len(runtime_flags), stateful_scenery_count, len(entities), maximum_dialogue_nodes,
        len(achievements), nine_patches))
    write_output(output_root / "content_scene_data.c", runtime_source(
        runtime_scenes, runtime_visuals, runtime_actors, runtime_object_visuals, runtime_resources,
        initial_scene, initial_game_time, runtime_dialogue, runtime_script_data,
        runtime_glyphs, runtime_space_advance, runtime_line_height, localization,
        music, effects, ui_sounds,
        runtime_schedule_data,
        title_background, title_logo, ui_icons, nine_patches, cutscene_images,
        new_game_cutscene, title_cutscene, game_title,
        title_music, gameplay_music, previous_save_fingerprint,
        save_signature, save_magic, achievements, achievement_locked, achievement_events))
    source_textures = [path for path in runtime_resources if not path.startswith(GENERATED_RESOURCE_PREFIX)]
    generated_textures = [path.removeprefix(GENERATED_RESOURCE_PREFIX) for path in runtime_resources if path.startswith(GENERATED_RESOURCE_PREFIX)]
    cmake_lists = {
        "WASTESEDGE_CONTENT_TEXTURES": ["gamedata/" + path for path in source_textures],
        "WASTESEDGE_GENERATED_TEXTURES": ["generated/" + path for path in generated_textures],
        "WASTESEDGE_GENERATED_SOUNDS": [
            str(entry["generated"]) for entry in music + effects
        ],
    }
    cmake_lines = ["# Generated by tools/content_compiler/compile_content.py; do not edit."]
    for variable, paths in cmake_lists.items():
        cmake_lines.append(f"set({variable}")
        for path in paths:
            escaped = path.replace("\\", "\\\\").replace('"', '\\"')
            cmake_lines.append(f'  "{escaped}"')
        cmake_lines.append(")")
    cmake_lines.append("")
    write_output(output_root / "content_assets.cmake", "\n".join(cmake_lines))
    print(f"content compiler: {len(scenes)} scenes, {len(tilesets)} tilesets, "
          f"{len(entities)} entities, {len(music)} music, {len(effects)} effects, "
          f"{len(dialogue)} dialogue, "
          f"{len(scripts)} scripts, {len(schedules)} schedules, {len(runtime_resources)}/"
          f"{maximum_cartridge_textures} textures; "
          f"backgrounds {background_logical}->{background_unique}->{background_atlases}, "
          f"actors {actor_logical}->{actor_unique}->{actor_atlases}, "
          f"world {world_logical}->{world_unique}->{world_atlases}; " +
          ", ".join(
              f"{language['id']} {language['matched']}/{language['matched'] + language['fallback']}"
              for language in languages[1:]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    arguments = parser.parse_args()
    try:
        compile_content(arguments.project_root.resolve())
    except ContentError as error:
        print(f"content compiler: error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
