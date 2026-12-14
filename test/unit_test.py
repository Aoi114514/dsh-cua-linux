import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "helper"))

import desktop_apps  # noqa: E402
import input_uinput  # noqa: E402
from desktop_apps import AppCatalog, IconResolver, clean_exec_command, compute_auth_id  # noqa: E402
from input_uinput import UInputDriver, map_global_to_abs, resolve_key_code, resolve_modifier_code  # noqa: E402
from niri_ipc import calibrate_window_position, compute_window_bounds, desktop_logical_bbox  # noqa: E402


class HelperUnitTests(unittest.TestCase):
    def test_key_and_modifier_resolution(self) -> None:
        code_a, shift_a = resolve_key_code("a")
        code_A, shift_A = resolve_key_code("A")
        self.assertEqual(code_a, code_A)
        self.assertFalse(shift_a)
        self.assertTrue(shift_A)

        _, shift_plus = resolve_key_code("+")
        self.assertTrue(shift_plus)

        ret_code, ret_shift = resolve_key_code("Return")
        enter_code, enter_shift = resolve_key_code("Enter")
        self.assertEqual(ret_code, enter_code)
        self.assertFalse(ret_shift or enter_shift)

        self.assertEqual(resolve_modifier_code("control"), resolve_modifier_code("ctrl"))
        self.assertEqual(resolve_modifier_code("command"), resolve_modifier_code("win"))
        with self.assertRaises(ValueError):
            resolve_key_code("NoSuchKey_123")

    def test_global_to_abs_mapping(self) -> None:
        bbox = (0.0, 0.0, 2560.0, 1440.0)
        self.assertEqual(map_global_to_abs(0.0, 0.0, bbox), (0, 0))
        self.assertEqual(map_global_to_abs(2560.0, 1440.0, bbox), (65535, 65535))
        mid = map_global_to_abs(1280.0, 720.0, bbox)
        self.assertAlmostEqual(mid[0], 32768, delta=1)
        self.assertAlmostEqual(mid[1], 32768, delta=1)

    def test_desktop_bbox_and_bounds(self) -> None:
        outputs = {
            "eDP-1": {"logical": None},
            "HDMI-A-1": {"logical": {"x": 0, "y": 0, "width": 2560, "height": 1440, "scale": 1.0}},
        }
        self.assertEqual(desktop_logical_bbox(outputs), (0.0, 0.0, 2560.0, 1440.0))

        workspaces = {1: {"id": 1, "output": "HDMI-A-1", "is_active": True}}
        win = {
            "id": 9,
            "workspace_id": 1,
            "is_fullscreen": False,
            "is_floating": False,
            "is_minimized": False,
            "layout": {
                "tile_size": [1200.0, 900.0],
                "window_size": [1200, 900],
                "tile_pos_in_workspace_view": None,
                "window_offset_in_tile": [0.0, 0.0],
            },
        }
        bounds, on_screen, on_space = compute_window_bounds(win, workspaces, outputs)
        self.assertTrue(on_screen)
        self.assertTrue(on_space)
        self.assertEqual(bounds["width"], 1200.0)
        self.assertEqual(bounds["height"], 900.0)
        self.assertEqual(bounds["x"], 680.0)
        self.assertEqual(bounds["y"], 12.0)

    def test_template_position_calibration(self) -> None:
        # Synthesize output (800x600) with textured window (300x200) placed at (173, 95)
        rng = np.random.default_rng(42)
        out_arr = rng.integers(20, 60, size=(600, 800, 3), dtype=np.uint8)
        win_img = Image.new("RGB", (300, 200), (40, 80, 120))
        draw = ImageDraw.Draw(win_img)
        draw.rectangle([30, 30, 140, 90], fill=(220, 190, 50))
        draw.rectangle([160, 50, 260, 150], fill=(60, 210, 170))
        draw.ellipse([70, 100, 210, 180], fill=(230, 80, 130))
        win_arr = np.asarray(win_img, dtype=np.uint8)
        out_arr[95:295, 173:473] = win_arr

        out_buf = io.BytesIO()
        Image.fromarray(out_arr).save(out_buf, format="PNG")
        win_buf = io.BytesIO()
        win_img.save(win_buf, format="PNG")

        pos = calibrate_window_position(
            out_buf.getvalue(),
            win_buf.getvalue(),
            {"x": 100, "y": 50, "scale": 1.0},
            (300.0, 200.0),
        )
        self.assertIsNotNone(pos)
        assert pos is not None
        self.assertAlmostEqual(pos[0], 273.0, delta=0.1)
        self.assertAlmostEqual(pos[1], 145.0, delta=0.1)

    def test_exec_cleaning_and_auth_id(self) -> None:
        self.assertEqual(clean_exec_command("/usr/bin/foo --bar %U %i"), ["/usr/bin/foo", "--bar"])
        digest = compute_auth_id("firefox")
        self.assertEqual(len(digest), 64)
        self.assertRegex(digest, r"^[a-f0-9]{64}$")

    def test_desktop_selector_prefers_exact_desktop_id_over_exec_bin(self) -> None:
        class EmptyNiri:
            def windows(self):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "foot-server.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Foot Server\nExec=foot --server\n",
                encoding="utf-8",
            )
            (root / "foot.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Foot\nExec=foot\n",
                encoding="utf-8",
            )
            with mock.patch.object(desktop_apps, "DESKTOP_DIRS", [root]):
                catalog = AppCatalog(EmptyNiri(), IconResolver())
                entries = catalog.desktop.entries()
                self.assertEqual([e.desktop_id for e in entries], ["foot-server", "foot"])

                selected, running, _, _ = catalog.resolve_app("foot")
                self.assertFalse(running)
                self.assertEqual(selected.desktop_id, "foot")
                self.assertEqual(selected.exec_line, "foot")
                self.assertEqual(selected.name, "Foot")

                matched = catalog.desktop.match_window("foot", "/usr/bin/foot")
                self.assertIsNotNone(matched)
                assert matched is not None
                self.assertEqual(matched.desktop_id, "foot")

    def test_type_text_routes_via_paste_when_ime_active(self) -> None:
        driver = UInputDriver()
        pasted: list[tuple[str, str | None]] = []
        restored: list[tuple[bytes, str | None]] = []

        with (
            mock.patch.object(input_uinput.shutil, "which", return_value="/usr/bin/wl-copy"),
            mock.patch.object(input_uinput, "is_ime_active", return_value=True),
            mock.patch.object(input_uinput, "clipboard_save_text", return_value=b"prev-clip"),
            mock.patch.object(
                input_uinput,
                "clipboard_set",
                side_effect=lambda data, mime=None: restored.append((data, mime)),
            ),
            mock.patch.object(driver, "paste", side_effect=lambda text, fmt=None: pasted.append((text, fmt))),
        ):
            driver.type_text("echo hello")

        self.assertEqual(pasted, [("echo hello", "text")])
        self.assertEqual(restored, [(b"prev-clip", "text/plain;charset=utf-8")])


if __name__ == "__main__":
    unittest.main()
