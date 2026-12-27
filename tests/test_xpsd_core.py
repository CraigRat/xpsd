"""Unit test suite for XPSD core utilities, runtime bridge helpers, and corruption robustness.

Covers:
- Legacy v1 and v2 profile normalization and visual state resolution
- Atomic persistence, timestamped backups, pruning, and safe restore
- Corrupted profile, settings, dataref cache, backup, and image recovery/handling
- Animated GIF building, inspection, frame loading, and resizing import
- X-Plane 12 Web API v2/v1 sync, pagination, offline DataRefs.txt import, and filtering
- X-Plane UDP `RREF` 413-byte packet layout and key canvas composition
"""

from __future__ import annotations

import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image

import xpsd
import xpsd_core as core


class TestProfileNormalization(unittest.TestCase):
    """Tests for profile loading, legacy v1 migration, visual resolution, and conflict checks."""

    def test_load_existing_profiles(self):
        """Verify all bundled repository profiles normalize cleanly into the v2 schema."""
        root = core.PROJECT_ROOT
        for rel in ("layout.json", "profiles/c172.json", "profiles/c208.json"):
            profilePath = root / rel
            profile = core.load_profile(profilePath)
            self.assertEqual(profile["schema_version"], core.SCHEMA_VERSION)
            self.assertIn("MAIN", profile["pages"])
            self.assertIn("COMMS", profile["pages"])
            self.assertEqual(profile["category"], "X-Plane")

    def test_legacy_toggle_image_dict_converted_to_states(self):
        """Verify legacy v1 `image: {'on': ..., 'off': ...}` dicts convert to stateful entries."""
        legacyRaw = {
            "aircraft": "Legacy C172",
            "current_page": "MAIN",
            "pages": {
                "MAIN": {
                    "0": {
                        "label": "AP",
                        "type": "toggle",
                        "dataref": "sim/cockpit/autopilot/autopilot_mode",
                        "vjoy": "BTN_0",
                        "image": {
                            "on": "assets/ap_connected.png",
                            "off": "assets/ap_disconnected.png",
                        },
                    }
                }
            },
        }
        profile = core.normalize_profile(legacyRaw)
        apBtn = profile["pages"]["MAIN"]["0"]
        self.assertEqual(apBtn["mode"], "stateful")
        self.assertIn("on", apBtn["states"])
        self.assertIn("off", apBtn["states"])
        self.assertEqual(apBtn["states"]["on"]["image"], "assets/ap_connected.png")
        self.assertEqual(apBtn["states"]["off"]["image"], "assets/ap_disconnected.png")
        self.assertEqual(core.resolve_button_visual(apBtn, 2.0)["image"], "assets/ap_connected.png")
        self.assertEqual(core.resolve_button_visual(apBtn, 0.0)["image"], "assets/ap_disconnected.png")

    def test_numeric_states_match_float_telemetry(self):
        """Verify numeric string state keys ('0', '1', '2') match float telemetry values."""
        numericRaw = {
            "aircraft": "Cessna C208 Caravan",
            "current_page": "MAIN",
            "pages": {
                "MAIN": {
                    "0": {
                        "label": "AP",
                        "type": "toggle",
                        "dataref": "sim/cockpit/autopilot/autopilot_mode",
                        "vjoy": "BTN_0",
                        "image": {
                            "2": "assets/ap_connected.png",
                            "1": "assets/ap_connected.png",
                            "0": "assets/ap_disconnected.png",
                        },
                    }
                }
            },
        }
        profile = core.normalize_profile(numericRaw)
        apBtn = profile["pages"]["MAIN"]["0"]
        visOn = core.resolve_button_visual(apBtn, 2.0)
        visOff = core.resolve_button_visual(apBtn, 0.0)
        self.assertEqual(visOn["image"], "assets/ap_connected.png")
        self.assertEqual(visOff["image"], "assets/ap_disconnected.png")

    def test_resolve_read_only_and_toggle_led(self):
        """Verify `read_only` format interpolation and `toggle_led` active-state evaluation."""
        readOnlyBtn = core.normalize_button({
            "mode": "read_only",
            "dataref": "sim/cockpit2/controls/elevator_trim",
            "label_format": "TRIM {val:+.2f}",
        })
        vis = core.resolve_button_visual(readOnlyBtn, -0.25)
        self.assertEqual(vis["label"], "TRIM -0.25")

        # Scaled COM1 25kHz frequency (12700 -> 127.00) and 8.33kHz (127025 -> 127.025)
        com1Btn = core.normalize_button({
            "mode": "read_only",
            "dataref": "sim/cockpit2/radios/actuators/com1_frequency_hz",
            "dataref_scale": "/100",
            "label_format": "COM1\n{val:.2f}",
            "states": {"121.5": {"label": "GUARD", "bg": [180, 30, 30]}},
        })
        self.assertAlmostEqual(com1Btn["dataref_scale"], 0.01, places=6)
        self.assertEqual(core.resolve_button_visual(com1Btn, 12700)["label"], "COM1\n127.00")
        self.assertEqual(core.resolve_button_visual(com1Btn, 12150)["bg"], (180, 30, 30))

        com833Btn = core.normalize_button({
            "mode": "read_only",
            "dataref": "sim/cockpit2/radios/actuators/com1_frequency_hz_833",
            "dataref_scale": "1/1000",
            "label_format": "{val:.3f}",
        })
        self.assertEqual(core.resolve_button_visual(com833Btn, 127025)["label"], "127.025")

        # Scale + offset transform and invalid expression fallback
        offsetBtn = core.normalize_button({
            "mode": "read_only",
            "dataref_scale": 1.8,
            "dataref_offset": 32.0,
            "label_format": "{val:.0f}F",
        })
        self.assertEqual(core.resolve_button_visual(offsetBtn, 20.0)["label"], "68F")
        self.assertEqual(core.parse_scale_expression("/0", fallback=1.0), 1.0)
        self.assertEqual(core.parse_scale_expression("bad", fallback=1.0), 1.0)

        ledBtn = core.normalize_button({
            "mode": "toggle_led",
            "label": "AP ENG",
            "dataref": "sim/cockpit/autopilot/autopilot_mode",
            "led": {"position": "bottom", "height": 10, "on_value": "2.0"},
        })
        self.assertFalse(core.resolve_button_visual(ledBtn, 0.0)["led_active"])
        self.assertTrue(core.resolve_button_visual(ledBtn, 2.0)["led_active"])

    def test_multi_state_led_values_and_colors(self):
        """Verify comma-separated `on_value` matching and per-state `state_colors` LED resolution."""
        # 1. Comma-separated on_value matches multiple values with color_on
        multiOnBtn = core.normalize_button({
            "mode": "toggle_led",
            "dataref": "sim/cockpit/autopilot/autopilot_mode",
            "led": {
                "enabled": True,
                "on_value": "1.0, 2.0",
                "color_on": [46, 204, 113],
                "color_off": [60, 60, 68],
            },
        })
        vis0 = core.resolve_button_visual(multiOnBtn, 0.0)
        vis1 = core.resolve_button_visual(multiOnBtn, 1.0)
        vis2 = core.resolve_button_visual(multiOnBtn, 2.0)
        self.assertFalse(vis0["led_active"])
        self.assertEqual(vis0["led_color"], (60, 60, 68))
        self.assertTrue(vis1["led_active"])
        self.assertEqual(vis1["led_color"], (46, 204, 113))
        self.assertTrue(vis2["led_active"])
        self.assertEqual(vis2["led_color"], (46, 204, 113))

        # 2. Per-state LED colors (amber for FD=1.0, green for ENG=2.0, red fallback when disconnected)
        multiColorBtn = core.normalize_button({
            "mode": "toggle_led",
            "dataref": "sim/cockpit/autopilot/autopilot_mode",
            "led": {
                "enabled": True,
                "on_value": "2.0",
                "color_on": [46, 204, 113],
                "color_off": [60, 60, 68],
                "state_colors": {
                    "0.0": [60, 60, 68],
                    "1.0": [243, 156, 18],
                    "2.0, 3.0": [46, 204, 113],
                    "fallback": [200, 40, 40],
                },
            },
        })
        self.assertEqual(core.resolve_button_visual(multiColorBtn, 0.0)["led_color"], (60, 60, 68))
        self.assertFalse(core.resolve_button_visual(multiColorBtn, 0.0)["led_active"])
        self.assertEqual(core.resolve_button_visual(multiColorBtn, 1.0)["led_color"], (243, 156, 18))
        self.assertTrue(core.resolve_button_visual(multiColorBtn, 1.0)["led_active"])
        self.assertEqual(core.resolve_button_visual(multiColorBtn, 3.0)["led_color"], (46, 204, 113))
        self.assertEqual(core.resolve_button_visual(multiColorBtn, None)["led_color"], (200, 40, 40))

        # 3. Verify xpsd._compose_pil_key paints the explicit multi-state LED color
        rendered = xpsd._compose_pil_key(
            72,
            72,
            label="AP",
            bgColor=(20, 20, 20),
            ledConfig=multiColorBtn["led"],
            ledEnabled=True,
            ledActive=True,
            ledColor=(243, 156, 18),
        )
        # Pixel inside bottom LED bar (x=36, y=64) should match amber (243, 156, 18)
        self.assertEqual(rendered.getpixel((36, 64)), (243, 156, 18))

        # 4. Verify custom LED width & edge offset (both top and bottom) and default values
        self.assertEqual(multiColorBtn["led"]["width"], 60)
        self.assertEqual(multiColorBtn["led"]["offset"], 4)

        customTopBtn = core.normalize_button({
            "mode": "toggle_led",
            "led": {"enabled": True, "position": "top", "width": 30, "height": 6, "offset": 10},
        })
        self.assertEqual(customTopBtn["led"]["width"], 30)
        self.assertEqual(customTopBtn["led"]["offset"], 10)
        topImg = xpsd._compose_pil_key(
            72,
            72,
            label="",
            bgColor=(20, 20, 20),
            ledConfig=customTopBtn["led"],
            ledEnabled=True,
            ledActive=True,
            ledColor=(0, 200, 255),
        )
        # Centered 30px wide -> x in [21..50], top offset 10, height 6 -> y in [10..15]
        self.assertEqual(topImg.getpixel((36, 12)), (0, 200, 255))
        self.assertEqual(topImg.getpixel((10, 12)), (20, 20, 20))  # Outside custom width
        self.assertEqual(topImg.getpixel((36, 5)), (20, 20, 20))   # Above custom top offset

    def test_templates_and_conflicts(self):
        """Verify all starter templates normalize cleanly and duplicate bindings are flagged."""
        for tpl, cat in (("xplane", "X-Plane"), ("game", "Game"), ("desktop", "Desktop Tool"), ("blank", "Other")):
            prof = core.create_template_profile("Test", category=cat, template=tpl)
            self.assertIn("xp_api_port", prof["telemetry"])
            norm = core.normalize_profile(prof)
            self.assertEqual(norm["name"], "Test")
            self.assertIn("MAIN", norm["pages"])

        gameProf = core.create_template_profile("Game", category="Game", template="game")
        self.assertFalse(gameProf["telemetry"]["enabled"])

        # Duplicate hotkey conflict detection
        gameProf["pages"]["MAIN"]["1"]["action"]["hotkey"] = "KEY_M"
        conflicts = core.find_binding_conflicts(gameProf)
        self.assertTrue(any("KEY_M" in k for k in conflicts))


class TestBackupsAndPersistence(unittest.TestCase):
    """Tests for atomic saves, timestamped backup pruning, deletion, and restore workflows."""

    def test_save_backup_prune_and_restore(self):
        """Verify save rotation, pruning to `maxBackups`, safe restore, and delete backups."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            profileFile = tmpDir / "demo.json"
            backupsDir = tmpDir / "backups"

            prof1 = core.create_template_profile("First", category="Game", template="game")
            core.save_profile(profileFile, prof1, backupsDir=backupsDir, maxBackups=3)
            self.assertTrue(profileFile.exists())
            self.assertEqual(len(core.list_backups(profileFile, backupsDir=backupsDir)), 0)

            for revIdx in range(2, 7):
                profRev = core.create_template_profile(f"Rev {revIdx}", category="Game", template="game")
                core.save_profile(profileFile, profRev, backupsDir=backupsDir, maxBackups=3)

            backups = core.list_backups(profileFile, backupsDir=backupsDir)
            self.assertEqual(len(backups), 3)

            # Restore oldest kept backup and ensure pre_restore backup is created
            oldest = backups[-1]
            expectedName = json.loads(oldest["path"].read_text(encoding="utf-8"))["name"]
            restored, preBackup = core.restore_backup(oldest["path"], profileFile, backupsDir=backupsDir, maxBackups=10)
            self.assertIsNotNone(preBackup)
            self.assertEqual(restored["name"], expectedName)
            self.assertEqual(core.load_profile(profileFile)["name"], expectedName)

            # Delete creates a delete backup
            delBackup = core.delete_profile(profileFile, backupsDir=backupsDir, maxBackups=10)
            self.assertIsNotNone(delBackup)
            self.assertFalse(profileFile.exists())
            self.assertIn("__delete", delBackup.name)

    def test_settings_round_trip(self):
        """Verify settings save, load, and backup creation on subsequent saves."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            settingsPath = tmpDir / "settings.json"
            backupsDir = tmpDir / "backups"
            core.save_settings({"xp_port": 49111, "max_backups": 10}, settingsPath=settingsPath, backupsDir=backupsDir)
            loaded = core.load_settings(settingsPath, backupsDir=backupsDir)
            self.assertEqual(loaded["xp_port"], 49111)
            self.assertEqual(loaded["max_backups"], 10)
            # Second save backs up first
            backupPath = core.save_settings({"xp_port": 49222}, settingsPath=settingsPath, backupsDir=backupsDir)
            self.assertIsNotNone(backupPath)

    def test_restore_json_backup_for_settings(self):
        """Verify `restore_json_backup` restores non-profile JSON backups safely."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            settingsPath = tmpDir / "settings.json"
            backupsDir = tmpDir / "backups"
            core.save_settings({"xp_port": 49100}, settingsPath=settingsPath, backupsDir=backupsDir)
            backupPath = core.save_settings({"xp_port": 49200}, settingsPath=settingsPath, backupsDir=backupsDir)
            self.assertIsNotNone(backupPath)

            restored, preBackup = core.restore_json_backup(backupPath, settingsPath, backupsDir=backupsDir)
            self.assertIsNotNone(preBackup)
            self.assertEqual(restored["xp_port"], 49100)
            self.assertEqual(core.load_settings(settingsPath, backupsDir=backupsDir)["xp_port"], 49100)


class TestCorruptionRobustness(unittest.TestCase):
    """Tests ensuring corrupted configs, settings, caches, backups, and images fail safely or recover."""

    def test_corrupted_profile_variants_raise_config_corrupted_error(self):
        """Verify invalid JSON, empty files, bad UTF-8, and non-object roots raise `ConfigCorruptedError`."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            cases = {
                "truncated.json": b'{"name": "C172", "pages": {',
                "empty.json": b"   \n\t  ",
                "bad_utf8.json": b"\xff\xfe\x00\x80invalid",
                "array_root.json": b"[1, 2, 3]",
                "null_root.json": b"null",
                "string_root.json": b'"not an object"',
            }
            for fname, payload in cases.items():
                badPath = tmpDir / fname
                badPath.write_bytes(payload)
                with self.assertRaises(core.ConfigCorruptedError, msg=f"Failed for {fname}"):
                    core.load_profile(badPath)

    def test_corrupted_profile_auto_recovery_and_quarantine(self):
        """Verify corrupted profile recovery quarantines the broken file and skips broken backups."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            profileFile = tmpDir / "aircraft.json"
            backupsDir = tmpDir / "backups"

            goodProf = core.create_template_profile("Good Revision", category="X-Plane", template="xplane")
            core.save_profile(profileFile, goodProf, backupsDir=backupsDir)
            # Trigger a valid backup on second save
            goodProf2 = core.create_template_profile("Good Revision 2", category="X-Plane", template="xplane")
            core.save_profile(profileFile, goodProf2, backupsDir=backupsDir)

            # Corrupt the active file
            profileFile.write_text("{broken json!!!", encoding="utf-8")

            # Also drop a newer corrupted backup to ensure recovery skips it and finds the valid one
            badBackup = backupsDir / "aircraft__20991231_235959_999__save.json"
            badBackup.write_text("{corrupt backup", encoding="utf-8")

            # Without autoRecover, ConfigCorruptedError reports the valid backup path
            with self.assertRaises(core.ConfigCorruptedError) as ctx:
                core.load_profile_with_recovery(profileFile, backupsDir=backupsDir, autoRecover=False)
            self.assertIsNotNone(ctx.exception.latestBackup)
            self.assertNotEqual(ctx.exception.latestBackup.name, badBackup.name)

            # With autoRecover, the file is quarantined and restored atomically
            recovered, info = core.load_profile_with_recovery(profileFile, backupsDir=backupsDir, autoRecover=True)
            self.assertIsNotNone(info)
            self.assertEqual(recovered["name"], "Good Revision")
            self.assertIsNotNone(info["quarantined_to"])
            self.assertIn("__corrupted", info["quarantined_to"].name)
            # Active file on disk is now valid again
            self.assertEqual(core.load_profile(profileFile)["name"], "Good Revision")

    def test_restore_backup_rejects_corrupted_backup_without_touching_target(self):
        """Verify attempting to restore a corrupted backup leaves the existing destination file intact."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            targetPath = tmpDir / "c172.json"
            badBackup = tmpDir / "c172__bad__save.json"
            backupsDir = tmpDir / "backups"

            origProf = core.create_template_profile("Intact", category="X-Plane", template="xplane")
            core.save_profile(targetPath, origProf, backupsDir=backupsDir)
            badBackup.write_text("{{{not valid json", encoding="utf-8")

            with self.assertRaises(core.ConfigCorruptedError):
                core.restore_backup(badBackup, targetPath, backupsDir=backupsDir)
            self.assertEqual(core.load_profile(targetPath)["name"], "Intact")

    def test_corrupted_and_malformed_settings_fall_back_safely(self):
        """Verify corrupted `settings.json` and invalid field types never crash `load_settings`."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            backupsDir = tmpDir / "backups"

            # Corrupted syntax -> quarantined + defaults returned
            badSettings = tmpDir / "settings.json"
            badSettings.write_text("{bad settings json", encoding="utf-8")
            loaded = core.load_settings(badSettings, backupsDir=backupsDir)
            self.assertEqual(loaded["xp_port"], 49000)
            self.assertEqual(loaded["max_backups"], 25)
            quarantined = list(backupsDir.glob("settings__*__corrupted.json"))
            self.assertEqual(len(quarantined), 1)

            # Valid JSON with invalid field types/bounds -> sanitized safely
            malformedSettings = tmpDir / "settings_bad_types.json"
            malformedSettings.write_text(
                json.dumps({
                    "xp_ip": None,
                    "xp_port": "not-a-port",
                    "listen_port": 999999,
                    "xp_api_port": 0,
                    "telemetry_freq": True,
                    "max_backups": -50,
                    "backups_dir": ["bad"],
                    "play_animations": "false",
                    "show_bindings_overlay": "yes",
                }),
                encoding="utf-8",
            )
            norm = core.load_settings(malformedSettings, backupsDir=backupsDir)
            self.assertEqual(norm["xp_ip"], "127.0.0.1")
            self.assertEqual(norm["xp_port"], 49000)
            self.assertEqual(norm["listen_port"], 49005)
            self.assertEqual(norm["xp_api_port"], 8086)
            self.assertEqual(norm["telemetry_freq"], 10)
            self.assertEqual(norm["max_backups"], 1)
            self.assertEqual(norm["backups_dir"], "backups")
            self.assertFalse(norm["play_animations"])
            self.assertTrue(norm["show_bindings_overlay"])

    def test_corrupted_dataref_cache_falls_back_safely(self):
        """Verify corrupted JSON or non-list fields in `datarefs_cache.json` fall back to built-ins."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            cache1 = tmpDir / "bad_syntax.json"
            cache1.write_text("not json at all", encoding="utf-8")
            cat1 = core.load_dataref_cache(cache1)
            self.assertGreater(len(cat1["datarefs"]), 0)

            cache2 = tmpDir / "wrong_types.json"
            cache2.write_text(json.dumps({"datarefs": 12345, "commands": None}), encoding="utf-8")
            cat2 = core.load_dataref_cache(cache2)
            self.assertGreater(len(cat2["datarefs"]), 0)
            self.assertEqual(cat2["commands"], [])

    def test_malformed_profile_and_button_fields_normalize_safely(self):
        """Verify malformed colors, ports, key indices, non-string datarefs, and bad format strings don't crash."""
        malformed = {
            "name": ["bad"],
            "telemetry": {
                "enabled": "false",
                "xp_ip": None,
                "xp_port": -1,
                "listen_port": "abc",
                "xp_api_port": 70000,
                "freq": 999,
            },
            "pages": {
                "MAIN": {
                    "-1": {"label": "Out of range low"},
                    "99": {"label": "Out of range high"},
                    "abc": {"label": "Non-numeric key"},
                    "0": {
                        "mode": "read_only",
                        "label": None,
                        "label_format": "{bad_format",
                        "bg": [True, "bad", 999],
                        "dataref": ["not", "a", "string"],
                        "led": {"height": "tall", "on_value": None, "position": "left"},
                        "states": {"1.0": None},
                    },
                },
                "BROKEN_PAGE": "not a dict",
            },
        }
        profile = core.normalize_profile(malformed, defaultName="FallbackName")
        self.assertEqual(profile["name"], "FallbackName")
        self.assertFalse(profile["telemetry"]["enabled"])
        self.assertEqual(profile["telemetry"]["xp_ip"], "127.0.0.1")
        self.assertEqual(profile["telemetry"]["xp_port"], 49000)
        self.assertEqual(profile["telemetry"]["listen_port"], 49005)
        self.assertEqual(profile["telemetry"]["xp_api_port"], 8086)
        self.assertEqual(profile["telemetry"]["freq"], 60)

        # Only key 0 should survive key-index validation
        self.assertEqual(list(profile["pages"]["MAIN"].keys()), ["0"])
        self.assertEqual(profile["pages"]["BROKEN_PAGE"], {})

        btn0 = profile["pages"]["MAIN"]["0"]
        self.assertEqual(btn0["dataref"], "")
        self.assertEqual(btn0["led"]["on_value"], "1.0")
        self.assertEqual(btn0["led"]["position"], "bottom")
        self.assertEqual(btn0["led"]["height"], 8)
        # Rendering a broken format string falls back gracefully
        vis = core.resolve_button_visual(btn0, 1.25)
        self.assertEqual(vis["label"], "1.25")

    def test_corrupted_image_raises_clean_value_error(self):
        """Verify corrupted or truncated image files raise a descriptive `ValueError`."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            badImg = tmpDir / "corrupt.png"
            badImg.write_bytes(b"not a real png image")
            with self.assertRaises(ValueError):
                core.inspect_image(badImg)
            with self.assertRaises(ValueError):
                core.load_image_frames(badImg)
            with self.assertRaises(ValueError):
                core.import_asset(badImg, assetsDir=tmpDir / "assets")


class TestAnimatedAssets(unittest.TestCase):
    """Tests for animated GIF assembly, metadata inspection, frame loading, and resizing import."""

    def test_build_inspect_import_and_load_gif(self):
        """Verify building a 3-frame GIF, inspecting metadata, loading frames, and resizing on import."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            assetsDir = tmpDir / "assets"
            f1 = tmpDir / "f1.png"
            f2 = tmpDir / "f2.png"
            f3 = tmpDir / "f3.png"
            Image.new("RGBA", (64, 64), (255, 0, 0, 255)).save(f1)
            Image.new("RGBA", (64, 64), (0, 255, 0, 255)).save(f2)
            Image.new("RGBA", (64, 64), (0, 0, 255, 255)).save(f3)

            rel = core.build_animated_gif([f1, f2, f3], "pulse_ap", assetsDir=assetsDir, fps=10, size=(72, 72))
            gifPath = assetsDir / "pulse_ap.gif"
            self.assertTrue(gifPath.exists())
            self.assertTrue(rel.endswith("pulse_ap.gif"))

            info = core.inspect_image(gifPath)
            self.assertTrue(info["is_animated"])
            self.assertEqual(info["n_frames"], 3)
            self.assertEqual((info["width"], info["height"]), (72, 72))

            frames, durs = core.load_image_frames(gifPath, size=(96, 96))
            self.assertEqual(len(frames), 3)
            self.assertEqual(frames[0].size, (96, 96))
            self.assertTrue(all(d >= 30 for d in durs))

            # Resize-preserving import
            imported = core.import_asset(gifPath, destName="pulse_resized.gif", assetsDir=assetsDir, resizeTo=(48, 48))
            self.assertTrue(imported.endswith("pulse_resized.gif"))
            resizedInfo = core.inspect_image(assetsDir / "pulse_resized.gif")
            self.assertTrue(resizedInfo["is_animated"])
            self.assertEqual(resizedInfo["n_frames"], 3)
            self.assertEqual((resizedInfo["width"], resizedInfo["height"]), (48, 48))


class TestHelpersAndRuntime(unittest.TestCase):
    """Tests for hotkey parsing, badges, PIL key composition, and X-Plane UDP `RREF` packet format."""

    def test_hotkey_parsing_and_badges(self):
        """Verify hotkey alias expansion and compact emulator badge formatting."""
        self.assertEqual(core.parse_hotkey("ctrl+shift+m"), ["KEY_LEFTCTRL", "KEY_LEFTSHIFT", "KEY_M"])
        btn = core.normalize_button({"action": {"type": "hotkey", "hotkey": "KEY_LEFTCTRL+KEY_M"}})
        self.assertEqual(core.format_binding_badge(btn), "Ctrl+M")

        navBtn = core.normalize_button({"type": "nav", "target": "COMMS"})
        self.assertEqual(core.format_binding_badge(navBtn), "-> COMMS")

        xpCmdBtn = core.normalize_button({"action": {"type": "xp_command", "xp_command": "sim/autopilot/servos_toggle"}})
        self.assertEqual(core.format_binding_badge(xpCmdBtn), "XP CMD")

        xpDrefSet = core.normalize_button({
            "action": {"type": "xp_dataref", "xp_dataref": "sim/cockpit2/switches/landing_lights_on", "dref_mode": "set", "dref_value": 1.0}
        })
        self.assertEqual(core.format_binding_badge(xpDrefSet), "DREF=1")

        xpDrefToggle = core.normalize_button({
            "action": {"type": "xp_dataref", "xp_dataref": "sim/cockpit2/switches/landing_lights_on", "dref_mode": "toggle", "dref_value": 1.0, "dref_off_value": 0.0}
        })
        self.assertEqual(core.format_binding_badge(xpDrefToggle), "DREF TGL")

        xpDrefHold = core.normalize_button({
            "action": {"type": "xp_dataref", "xp_dataref": "sim/test/hold", "dref_mode": "momentary", "dref_value": 1.0, "dref_off_value": 0.0}
        })
        self.assertEqual(core.format_binding_badge(xpDrefHold), "DREF HLD")

        # Malformed dref fields fall back safely
        xpDrefBad = core.normalize_button({
            "action": {"type": "xp_dataref", "xp_dataref": "sim/test/val", "dref_mode": "invalid", "dref_value": "bad", "dref_off_value": True}
        })
        self.assertEqual(xpDrefBad["action"]["dref_mode"], "set")
        self.assertEqual(xpDrefBad["action"]["dref_value"], 1.0)
        self.assertEqual(xpDrefBad["action"]["dref_off_value"], 0.0)

        # Repeat-while-held badge & bounds clamping
        repBtn = core.normalize_button({
            "action": {
                "type": "xp_command",
                "xp_command": "sim/autopilot/heading_up",
                "repeat": True,
                "repeat_delay_ms": -50,
                "repeat_interval_ms": 5,
            }
        })
        self.assertTrue(repBtn["action"]["repeat"])
        self.assertEqual(repBtn["action"]["repeat_delay_ms"], 0)
        self.assertEqual(repBtn["action"]["repeat_interval_ms"], 20)
        self.assertEqual(core.format_binding_badge(repBtn), "XP CMD ↻")

    def test_xpsd_compose_pil_key(self):
        """Verify `_compose_pil_key` renders an RGB image with the requested dimensions."""
        img = xpsd._compose_pil_key(
            72,
            72,
            label="AP\nENG",
            bgColor=(0, 120, 40),
            fgColor=(255, 255, 255),
            ledConfig={"position": "bottom", "height": 8, "color_on": [0, 255, 0], "color_off": [40, 40, 40]},
            ledEnabled=True,
            ledActive=True,
            fontSize=16,
            fontBold=True,
            fontItalic=True,
            fontUnderline=True,
        )
        self.assertEqual(img.size, (72, 72))
        self.assertEqual(img.mode, "RGB")

        styledBtn = core.normalize_button({
            "label": "COM1",
            "font_size": 22,
            "font_bold": False,
            "font_italic": True,
            "font_underline": True,
        })
        vis = core.resolve_button_visual(styledBtn)
        self.assertEqual(vis["font_size"], 22)
        self.assertFalse(vis["font_bold"])
        self.assertTrue(vis["font_italic"])
        self.assertTrue(vis["font_underline"])

    def test_xplane_rref_packet_layout(self):
        """Verify X-Plane `RREF` packets are 413 bytes with a 5-byte `RREF\\0` header."""
        pkt = xpsd.XPlaneUDP.build_rref_packet("sim/cockpit/autopilot/autopilot_mode", index=7, freq=10)
        self.assertEqual(len(pkt), 413)
        header, freq, index, rawStr = struct.unpack("<5sii400s", pkt)
        self.assertEqual(header, b"RREF\x00")
        self.assertEqual(freq, 10)
        self.assertEqual(index, 7)
        self.assertEqual(rawStr.split(b"\x00", 1)[0], b"sim/cockpit/autopilot/autopilot_mode")

        # Overly long dataref paths are rejected cleanly
        with self.assertRaises(ValueError):
            xpsd.XPlaneUDP.build_rref_packet("a" * 400, index=0, freq=10)

    def test_xplane_cmnd_and_dref_packet_layouts(self):
        """Verify X-Plane `CMND` and 509-byte `DREF` UDP packet binary formats."""
        cmndPkt = xpsd.XPlaneUDP.build_cmnd_packet("sim/autopilot/servos_toggle")
        self.assertEqual(cmndPkt, b"CMND\x00sim/autopilot/servos_toggle\x00")
        with self.assertRaises(ValueError):
            xpsd.XPlaneUDP.build_cmnd_packet("   ")
        with self.assertRaises(ValueError):
            xpsd.XPlaneUDP.build_cmnd_packet("x" * 500)

        drefPkt = xpsd.XPlaneUDP.build_dref_packet("sim/cockpit2/switches/landing_lights_on", 1.5)
        self.assertEqual(len(drefPkt), 509)
        header, val, rawPath = struct.unpack("<5sf500s", drefPkt)
        self.assertEqual(header, b"DREF\x00")
        self.assertAlmostEqual(val, 1.5, places=5)
        self.assertEqual(rawPath.split(b"\x00", 1)[0], b"sim/cockpit2/switches/landing_lights_on")
        with self.assertRaises(ValueError):
            xpsd.XPlaneUDP.build_dref_packet("", 1.0)
        with self.assertRaises(ValueError):
            xpsd.XPlaneUDP.build_dref_packet("d" * 500, 1.0)

    def test_key_callback_sends_udp_cmnd_and_dref(self):
        """Verify `key_change_callback` transmits UDP `CMND` and `DREF` (set/toggle/momentary) packets."""
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1.0)
        recvPort = receiver.getsockname()[1]

        prevProfile = xpsd.activeProfile
        prevPages = xpsd.pagesMap
        prevPage = xpsd.currentPage
        prevXpNet = xpsd.xpNet
        try:
            testProfile = core.normalize_profile({
                "name": "UDP Write Test",
                "telemetry": {"enabled": True, "xp_ip": "127.0.0.1", "xp_port": recvPort},
                "current_page": "MAIN",
                "pages": {
                    "MAIN": {
                        "0": {"action": {"type": "xp_command", "xp_command": "sim/autopilot/servos_toggle"}},
                        "1": {
                            "dataref": "sim/cockpit2/switches/landing_lights_on",
                            "action": {"type": "xp_dataref", "dref_mode": "toggle", "dref_value": 1.0, "dref_off_value": 0.0},
                        },
                        "2": {
                            "action": {"type": "xp_dataref", "xp_dataref": "sim/test/hold_btn", "dref_mode": "momentary", "dref_value": 2.0, "dref_off_value": 0.0}
                        },
                    }
                },
            })
            with xpsd.stateLock:
                xpsd.activeProfile = testProfile
                xpsd.pagesMap = testProfile["pages"]
                xpsd.currentPage = "MAIN"
                xpsd.datarefCache.clear()
                xpsd.writtenDrefCache.clear()
            xpsd.xpNet = None

            # Key 0: X-Plane CMND on press (ignored on release)
            xpsd.key_change_callback(None, 0, True)
            pkt, _ = receiver.recvfrom(1024)
            self.assertEqual(pkt, b"CMND\x00sim/autopilot/servos_toggle\x00")

            # Key 1: X-Plane DREF toggle (0.0 -> 1.0, then 1.0 -> 0.0) using fallback to button dataref
            xpsd.key_change_callback(None, 1, True)
            pkt1, _ = receiver.recvfrom(1024)
            _, val1, path1 = struct.unpack("<5sf500s", pkt1)
            self.assertAlmostEqual(val1, 1.0, places=5)
            self.assertEqual(path1.split(b"\x00", 1)[0], b"sim/cockpit2/switches/landing_lights_on")

            xpsd.key_change_callback(None, 1, True)
            pkt2, _ = receiver.recvfrom(1024)
            _, val2, _ = struct.unpack("<5sf500s", pkt2)
            self.assertAlmostEqual(val2, 0.0, places=5)

            # Key 2: X-Plane DREF momentary (press=2.0, release=0.0)
            xpsd.key_change_callback(None, 2, True)
            pktDown, _ = receiver.recvfrom(1024)
            self.assertAlmostEqual(struct.unpack("<5sf500s", pktDown)[1], 2.0, places=5)

            xpsd.key_change_callback(None, 2, False)
            pktUp, _ = receiver.recvfrom(1024)
            self.assertAlmostEqual(struct.unpack("<5sf500s", pktUp)[1], 0.0, places=5)
        finally:
            receiver.close()
            with xpsd.stateLock:
                xpsd.activeProfile = prevProfile
                xpsd.pagesMap = prevPages
                xpsd.currentPage = prevPage
            xpsd.xpNet = prevXpNet

    def test_bridge_ipc_and_live_reload(self):
        """Verify bridge state/reload IPC helpers and `xpsd.reload_live_configuration` behavior."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            stateFile = tmpDir / ".xpsd_bridge.json"
            reloadFile = tmpDir / ".xpsd_reload.json"
            profA = tmpDir / "profile_a.json"
            profB = tmpDir / "profile_b.json"

            # Create two valid profiles using only X-Plane UDP actions (no /dev/uinput needed)
            dataA = core.normalize_profile({
                "name": "Alpha",
                "telemetry": {"enabled": False},
                "current_page": "MAIN",
                "pages": {
                    "MAIN": {"0": {"label": "A1", "action": {"type": "xp_command", "xp_command": "sim/test/a"}}},
                    "COMMS": {"0": {"label": "COM1", "action": {"type": "xp_command", "xp_command": "sim/test/c"}}},
                },
            })
            dataB = core.normalize_profile({
                "name": "Beta",
                "telemetry": {"enabled": False},
                "current_page": "MAIN",
                "pages": {
                    "MAIN": {"0": {"label": "B1", "action": {"type": "xp_command", "xp_command": "sim/test/b"}}},
                },
            })
            core.atomic_write_json(profA, dataA)
            core.atomic_write_json(profB, dataB)

            # Bridge state write & stale PID cleanup
            core.write_bridge_state(99999999, profA, statePath=stateFile)
            self.assertIsNone(core.find_running_bridge(statePath=stateFile))
            self.assertFalse(stateFile.exists())

            # Reload handoff write & consume
            core.write_reload_request(profB, reloadPath=reloadFile)
            consumed = core.consume_reload_request(reloadPath=reloadFile)
            self.assertEqual(consumed, str(profB.resolve()))
            self.assertFalse(reloadFile.exists())
            self.assertIsNone(core.consume_reload_request(reloadPath=reloadFile))

            # Test xpsd.reload_live_configuration (same file preserves page, new file switches, broken keeps old)
            prevProfile = xpsd.activeProfile
            prevPages = xpsd.pagesMap
            prevPage = xpsd.currentPage
            prevPath = xpsd.configPath
            prevDeck = xpsd.deckDevice
            try:
                xpsd.deckDevice = None
                xpsd.load_external_configuration(str(profA))
                with xpsd.stateLock:
                    xpsd.currentPage = "COMMS"

                # Reload same profile -> preserves COMMS page
                dataA["pages"]["COMMS"]["0"]["label"] = "COM1 UPDATED"
                core.atomic_write_json(profA, dataA)
                self.assertTrue(xpsd.reload_live_configuration(str(profA)))
                self.assertEqual(xpsd.currentPage, "COMMS")
                self.assertEqual(xpsd.pagesMap["COMMS"]["0"]["label"], "COM1 UPDATED")

                # Switch to profile B -> switches to Beta's MAIN page
                self.assertTrue(xpsd.reload_live_configuration(str(profB)))
                self.assertEqual(xpsd.activeProfile["name"], "Beta")
                self.assertEqual(xpsd.currentPage, "MAIN")

                # Corrupt profile B and attempt reload -> fails safely and keeps Beta active
                profB.write_text("{corrupted!", encoding="utf-8")
                self.assertFalse(xpsd.reload_live_configuration(str(profB)))
                self.assertEqual(xpsd.activeProfile["name"], "Beta")
            finally:
                xpsd._stop_telemetry_thread()
                core.clear_bridge_state()
                with xpsd.stateLock:
                    xpsd.activeProfile = prevProfile
                    xpsd.pagesMap = prevPages
                    xpsd.currentPage = prevPage
                xpsd.configPath = prevPath
                xpsd.deckDevice = prevDeck

    def test_repeat_while_held_fires_until_released(self):
        """Verify holding a key with `repeat=True` repeatedly sends UDP CMND packets and stops on release."""
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(0.25)
        recvPort = receiver.getsockname()[1]

        prevProfile = xpsd.activeProfile
        prevPages = xpsd.pagesMap
        prevPage = xpsd.currentPage
        prevXpNet = xpsd.xpNet
        try:
            testProfile = core.normalize_profile({
                "name": "Repeat Test",
                "telemetry": {"enabled": True, "xp_ip": "127.0.0.1", "xp_port": recvPort},
                "current_page": "MAIN",
                "pages": {
                    "MAIN": {
                        "0": {
                            "action": {
                                "type": "xp_command",
                                "xp_command": "sim/autopilot/heading_up",
                                "repeat": True,
                                "repeat_delay_ms": 40,
                                "repeat_interval_ms": 30,
                            }
                        }
                    }
                },
            })
            with xpsd.stateLock:
                xpsd.activeProfile = testProfile
                xpsd.pagesMap = testProfile["pages"]
                xpsd.currentPage = "MAIN"
            xpsd.xpNet = None

            # Press and hold for ~160ms, then release
            xpsd.key_change_callback(None, 0, True)
            time.sleep(0.16)
            xpsd.key_change_callback(None, 0, False)

            received = []
            while True:
                try:
                    pkt, _ = receiver.recvfrom(1024)
                    received.append(pkt)
                except socket.timeout:
                    break

            # Initial press + at least 2 repeat ticks should have arrived
            self.assertGreaterEqual(len(received), 3)
            self.assertTrue(all(p == b"CMND\x00sim/autopilot/heading_up\x00" for p in received))

            # Wait briefly after release and confirm no further packets arrive
            time.sleep(0.08)
            with self.assertRaises(socket.timeout):
                receiver.recvfrom(1024)
        finally:
            xpsd._stop_all_repeats()
            receiver.close()
            with xpsd.stateLock:
                xpsd.activeProfile = prevProfile
                xpsd.pagesMap = prevPages
                xpsd.currentPage = prevPage
            xpsd.xpNet = prevXpNet


class TestXPlaneDatarefCatalog(unittest.TestCase):
    """Tests for X-Plane 12 Web API sync (v2 pagination, v1 fallback) and offline DataRefs.txt import."""

    def _start_mock_server(self, handlerCls):
        """Start an ephemeral localhost HTTP server on a random port in a daemon thread."""
        server = HTTPServer(("127.0.0.1", 0), handlerCls)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, port

    def test_sync_from_v2_api_with_pagination_and_backup(self):
        """Verify v2 API pagination, command syncing, backup creation, and filtering helpers."""
        allRefs = [
            {"id": 1, "name": "sim/cockpit/autopilot/autopilot_mode", "value_type": "int"},
            {"id": 2, "name": "sim/cockpit2/controls/elevator_trim", "value_type": "float"},
            {"id": 3, "name": "custom/aircraft/fuel_pump", "value_type": "int", "is_writable": True},
        ]
        allCmds = [
            {"id": 10, "name": "sim/autopilot/servos_toggle", "description": "Toggle AP servos"},
        ]

        class Handler(BaseHTTPRequestHandler):
            """Mock X-Plane 12 Web API v2 HTTP handler."""

            def log_message(self, format, *args):
                """Suppress default stderr request logging during tests."""
                pass

            def do_GET(self):
                """Serve paginated `/api/v2/datarefs` and `/api/v2/commands` responses."""
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/api/v2/datarefs":
                    start = int(qs.get("start", ["0"])[0])
                    limit = int(qs.get("limit", ["2"])[0])
                    chunk = allRefs[start : start + limit]
                    body = {"data": chunk, "meta": {"total": len(allRefs)}}
                    self._send_json(200, body)
                elif parsed.path == "/api/v2/commands":
                    self._send_json(200, {"data": allCmds})
                else:
                    self._send_json(404, {"error": "not found"})

            def _send_json(self, code, data):
                """Encode and send a JSON HTTP response."""
                raw = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server, port = self._start_mock_server(Handler)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmpDir = Path(tmp)
                cachePath = tmpDir / "datarefs_cache.json"
                backupsDir = tmpDir / "backups"

                catalog, backup1 = core.sync_xplane_api_catalog(
                    baseUrl=f"http://127.0.0.1:{port}",
                    cachePath=cachePath,
                    backupsDir=backupsDir,
                )
                self.assertIsNone(backup1)
                self.assertEqual(len(catalog["datarefs"]), 3)
                self.assertEqual(len(catalog["commands"]), 1)
                self.assertIn("/api/v2/datarefs", catalog["source"])

                # Built-in description should be merged automatically
                apRef = next(r for r in catalog["datarefs"] if r["name"] == "sim/cockpit/autopilot/autopilot_mode")
                self.assertIn("Autopilot", apRef["description"])

                # Second sync creates a backup
                _, backup2 = core.sync_xplane_api_catalog(
                    baseUrl=f"http://127.0.0.1:{port}",
                    cachePath=cachePath,
                    backupsDir=backupsDir,
                )
                self.assertIsNotNone(backup2)

                # Filter & namespace helpers
                namespaces = core.extract_dataref_namespaces(catalog["datarefs"])
                self.assertIn("sim/cockpit", namespaces)
                self.assertIn("sim/cockpit2", namespaces)
                self.assertIn("Custom / 3rd Party", namespaces)

                self.assertEqual(
                    len(core.filter_datarefs(catalog["datarefs"], query="trim elevator")),
                    1,
                )
                self.assertEqual(
                    len(core.filter_datarefs(catalog["datarefs"], namespace="Custom / 3rd Party", writableOnly=True)),
                    1,
                )
                self.assertEqual(
                    len(core.filter_datarefs(catalog["datarefs"], valueType="int")),
                    2,
                )
        finally:
            server.shutdown()
            server.server_close()

    def test_v1_api_fallback(self):
        """Verify API client falls back cleanly to `/api/v1/datarefs` when v2 returns 404."""
        class V1Handler(BaseHTTPRequestHandler):
            """Mock X-Plane Web API v1 HTTP handler."""

            def log_message(self, format, *args):
                """Suppress request logging."""
                pass

            def do_GET(self):
                """Serve `/api/v1/datarefs` and 404 all other paths."""
                if self.path == "/api/v1/datarefs":
                    raw = json.dumps({"data": [{"id": 1, "name": "sim/test/val", "value_type": "float"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.send_response(404)
                    self.end_headers()

        server, port = self._start_mock_server(V1Handler)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmpDir = Path(tmp)
                catalog, _ = core.sync_xplane_api_catalog(
                    baseUrl=f"http://127.0.0.1:{port}",
                    cachePath=tmpDir / "datarefs_cache.json",
                    backupsDir=tmpDir / "backups",
                )
                self.assertEqual(len(catalog["datarefs"]), 1)
                self.assertIn("/api/v1/datarefs", catalog["source"])
        finally:
            server.shutdown()
            server.server_close()

    def test_import_datarefs_txt_and_sibling_commands(self):
        """Verify offline `DataRefs.txt` import also parses a sibling `Commands.txt` file."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpDir = Path(tmp)
            drTxt = tmpDir / "DataRefs.txt"
            cmdTxt = tmpDir / "Commands.txt"
            drTxt.write_text(
                "2 1200\n"
                "sim/cockpit2/switches/landing_lights_on\tint\ty\tboolean\tLanding lights switch\n"
                "sim/flightmodel/position/indicated_airspeed\tfloat\tn\tkias\tIndicated airspeed\n",
                encoding="utf-8",
            )
            cmdTxt.write_text(
                "sim/lights/landing_lights_toggle   Toggle landing lights\n",
                encoding="utf-8",
            )

            catalog, _ = core.import_datarefs_txt(
                drTxt,
                cachePath=tmpDir / "datarefs_cache.json",
                backupsDir=tmpDir / "backups",
            )
            self.assertEqual(len(catalog["datarefs"]), 2)
            self.assertEqual(len(catalog["commands"]), 1)
            landingLights = next(r for r in catalog["datarefs"] if r["name"].endswith("landing_lights_on"))
            self.assertTrue(landingLights["writable"])
            self.assertEqual(landingLights["units"], "boolean")
            self.assertEqual(landingLights["description"], "Landing lights switch")


if __name__ == "__main__":
    unittest.main()
