#!/usr/bin/env python3
"""Unit tests for v11.1 10-subagent audit hardening (one-shot reverse-engineering & pipeline guards)."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import batch_deliver as bd
import deliver_prompt as dp
import frustum_preview as fp
import ignite_roll as ir
import lint as lint_mod


def _base_swap_draft(**overrides):
    draft = {
        "width": 960,
        "height": 1440,
        "bbox_coord_space": "abs",
        "bbox_format": "xyxy",
        "summary": {
            "meta": ["sunlit garden close-up", "dappled hat light"],
            "canvas": "collage",
            "caption": "Close-up sunlit garden frame with crisp shadow cutoff across brow and cheek.",
        },
        "items": [
            {
                "label": "character",
                "bbox": [240, 240, 720, 1280],
                "caption": (
                    "Slender teenage proportions, three-quarter view facing viewer's right, "
                    "right arm (viewer's left) resting on the wooden rail; left arm (viewer's right) holding a straw hat, "
                    "boots planted firmly on dry stone paving, crisp shadow edge across cheek and sleeve."
                ),
            }
        ],
    }
    draft.update(overrides)
    return draft


class TestAuditHardening(unittest.TestCase):
    def test_lint_multi_char_in_one_bbox_warns(self):
        d = _base_swap_draft()
        d["items"][0]["caption"] = (
            "Group of three distinct girls with slender teenage proportions, facing viewer's right, "
            "right arm (viewer's left) raised, left arm (viewer's right) resting on bench, boots on dry stone paving."
        )
        rows = lint_mod.lint(d, mode="spatial", intents={"swap"})
        msgs = [m for g, sev, m, _ in rows if g == 14 and sev == lint_mod.WARN]
        self.assertTrue(any("≥3 名不同角色" in m for m in msgs), f"Expected multi-char WARN, got {msgs}")

    def test_lint_style_hijack_on_swap_warns(self):
        d = _base_swap_draft()
        d["summary"]["caption"] = "2D cel-shaded Japanese game key visual close-up with crisp shadow cutoff."
        rows = lint_mod.lint(d, mode="spatial", intents={"swap"})
        msgs = [m for g, sev, m, _ in rows if g == 14 and sev == lint_mod.FAIL]
        self.assertTrue(any("劫持词" in m for m in msgs), f"Expected style-hijack FAIL, got {msgs}")
        rows_keep = lint_mod.lint(d, mode="spatial", intents={"swap", "keep_style"})
        msgs_keep = [m for g, sev, m, _ in rows_keep if g == 14 and sev == lint_mod.FAIL and "劫持词" in m]
        self.assertEqual(msgs_keep, [], f"Expected keep_style to exempt style-hijack FAIL, got {msgs_keep}")

    def test_lint_weak_halo_under_backlight_warns(self):
        d = _base_swap_draft()
        d["summary"]["caption"] = "Strong backlight overexposed sky behind the courtyard with crisp rim light."
        d["items"][0]["caption"] += " A faint halo floats above her head."
        rows = lint_mod.lint(d, mode="spatial", intents={"swap"})
        msgs = [m for g, sev, m, _ in rows if g == 14 and sev == lint_mod.WARN]
        self.assertTrue(any("subtle/faint" in m for m in msgs), f"Expected weak-halo WARN, got {msgs}")

    def test_lint_missing_light_cutoff_warns_on_closeup_swap(self):
        d = _base_swap_draft()
        d["summary"]["canvas"] = "single"
        d["summary"]["caption"] = "Close-up garden scene in bright afternoon daylight."
        d["items"][0]["caption"] = (
            "Slender teenage proportions, three-quarter view facing viewer's right, "
            "right arm (viewer's left) resting on the wooden rail; left arm (viewer's right) holding a straw hat, "
            "boots planted firmly on dry stone paving."
        )
        rows = lint_mod.lint(d, mode="spatial", intents={"swap"})
        msgs = [m for g, sev, m, _ in rows if g == 14 and sev == lint_mod.WARN]
        self.assertTrue(any("明暗截止线" in m for m in msgs), f"Expected light-cutoff WARN, got {msgs}")

    def test_lint_missing_fg_hand_direction_warns(self):
        d = _base_swap_draft()
        d["summary"]["caption"] = "Close-up POV shot with foreground hands gripping a collar and crisp shadow edge."
        rows = lint_mod.lint(d, mode="spatial", intents={"swap"})
        msgs = [m for g, sev, m, _ in rows if g == 14 and sev == lint_mod.WARN]
        self.assertTrue(any("前景手部缺少画边切入方向" in m for m in msgs), f"Expected fg-hand WARN, got {msgs}")

    def test_deliver_prompt_rejects_bool_png_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            img = td_p / "3d.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
            fj = td_p / "layout.json"
            fj.write_text(
                json.dumps(
                    {
                        "generator": "frustum_preview.py",
                        "rendered_png": str(img),
                        "rendered_png_bytes": True,
                        "moss_draft_skeleton": {"items": []},
                    }
                ),
                encoding="utf-8",
            )
            errs, *_ = dp._check_frustum(fj, None, _base_swap_draft(), {}, "spatial", is_swap=True, require_3d=True)
            self.assertTrue(any("校验字节数" in e or "缺少" in e for e in errs), errs)

    def test_batch_deliver_parse_size_enforces_16px(self):
        self.assertEqual(bd._parse_size("1024x1536"), (1024, 1536))
        with self.assertRaises(ValueError):
            bd._parse_size("1000x1500")

    def test_batch_deliver_cjk_near_duplicate_detected(self):
        toks1 = bd._tokenize_for_diversity("雨夜便利店门口短发女孩撕开冰棍包装准备转身离开")
        toks2 = bd._tokenize_for_diversity("雨夜便利店门口短发女孩撕开冰棍包装正准备转身")
        self.assertTrue(len(toks1) > 5 and len(toks2) > 5)
        jaccard = len(toks1 & toks2) / len(toks1 | toks2)
        self.assertGreater(jaccard, 0.70)

    def test_frustum_python_emits_depth_m_and_rejects_non16(self):
        spec = {
            "width": 960,
            "height": 1440,
            "camera": {"pos": [0, 1.5, 4.0], "target": [0, 1.0, 0], "fov": 50},
            "objects": [{"name": "hero", "type": "human", "pos": [0, 0, 0], "size": [0.5, 1.6, 0.35]}],
        }
        compiled, _imgs = fp._render_spec_python(spec, 960, 1440, ["standard"], True, True)
        skel_items = compiled["moss_draft_skeleton"]["items"]
        self.assertEqual(len(skel_items), 1)
        self.assertIn("depth_m", skel_items[0])
        self.assertEqual(skel_items[0]["depth_m"], skel_items[0]["depth"])

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "bad.json"
            sp.write_text(json.dumps({**spec, "width": 1000, "height": 1500}), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "frustum_preview.py"), "--spec", str(sp), "--out", str(Path(td) / "o.png"), "--renderer", "python"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2)

    def test_ignite_roll_cleaned_atoms(self):
        skel_map = dict(ir.SKELETONS)
        self.assertNotIn("条形码", skel_map["obi_strip"])
        self.assertIn("tactical_hud", skel_map)
        breach_ids = {b[0] for b in ir.BREACHES}
        self.assertTrue({"temporal_aftermath", "forensic_misread", "shadow_betray"}.issubset(breach_ids))
        cards = ir.roll_story(count=5, budget="duo", use_char=False, grid_path=None, seed=42)
        for c in cards:
            self.assertNotIn((c["breach_id"], c["perspective_id"]), ir.BREACH_PERSP_CONFLICTS)


    def test_gate14g_generalized_anti_failure_guards(self):
        import lint as lint_mod
        # 1) Shallow DoF vs crisp background contradiction -> WARN
        dof_bad = {
            "width": 832, "height": 1248,
            "summary": {
                "caption": "85mm f/1.4 shallow depth-of-field twilight portrait with creamy bokeh background and crisp distant skyline.",
                "meta": ["shallow depth of field portrait"], "canvas": "single",
            },
            "items": [{"label": "character", "bbox": [128, 256, 704, 1248], "tags": ["original"], "caption": "Crouched slender teenage figure facing left."}],
            "bbox_coord_space": "abs", "bbox_format": "xyxy",
        }
        msgs_dof = [m for g, s, m, _ in lint_mod.lint(dof_bad, mode="spatial", intents=("swap",)) if g == 14]
        self.assertTrue(any("浅景深" in m for m in msgs_dof))

        # 2) Single-subject patch-bloat > 230 words -> WARN
        long_cap = " ".join(["twilight"] * 240)
        bloat_bad = {
            "width": 832, "height": 1248,
            "summary": {"caption": long_cap, "meta": ["portrait"], "canvas": "single"},
            "items": [{"label": "character", "bbox": [128, 256, 704, 1248], "tags": ["original"], "caption": "Standing slender figure facing camera."}],
            "bbox_coord_space": "abs", "bbox_format": "xyxy",
        }
        msgs_bloat = [m for g, s, m, _ in lint_mod.lint(bloat_bad, mode="spatial", intents=("swap",)) if g == 14]
        self.assertTrue(any("偏长" in m for m in msgs_bloat))

        # 3) IP overhead signature dual-lock deduplicated + silhouette exempt
        ip_miss = {
            "width": 832, "height": 1248,
            "summary": {"caption": "Two girls standing in a white studio under soft light.", "meta": ["studio"], "canvas": "single"},
            "items": [
                {"label": "character", "bbox": [64, 128, 384, 1152], "tags": ["blue archive"], "caption": "Girl A with blue halo."},
                {"label": "character", "bbox": [448, 128, 768, 1152], "tags": ["blue archive"], "caption": "Girl B with red halo."},
            ],
            "bbox_coord_space": "abs", "bbox_format": "xyxy",
        }
        ip_hits = [m for g, s, m, _ in lint_mod.lint(ip_miss, mode="spatial", intents=("swap",)) if g == 14 and "标志性顶部特征" in m]
        self.assertEqual(len(ip_hits), 1)
        self.assertIn("summary.caption", ip_hits[0])

        ip_sil = {
            "width": 1152, "height": 896,
            "summary": {"caption": "Double-exposure dark silhouette side profile against white lace curtain.", "meta": ["silhouette"], "canvas": "single"},
            "items": [{"label": "character", "bbox": [128, 64, 768, 896], "tags": ["blue archive"], "caption": "Dark head silhouette facing right."}],
            "bbox_coord_space": "abs", "bbox_format": "xyxy",
        }
        sil_hits = [m for g, s, m, _ in lint_mod.lint(ip_sil, mode="spatial", intents=("swap",)) if g == 14 and "标志性顶部特征" in m]
        self.assertEqual(len(sil_hits), 0)


    def test_inspect_image_telemetry_and_cli(self):
        import cv2
        import numpy as np
        import inspect_image as ii

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)

            # 1) Shallow bokeh synthetic: sharp checkerboard center, heavily blurred textured border
            rng = np.random.default_rng(7)
            bg = rng.integers(30, 180, (360, 360, 3), dtype=np.uint8)
            bg = cv2.GaussianBlur(bg, (31, 31), 10.0)
            # Add sharp high-contrast center patch
            for y in range(130, 230, 10):
                for x in range(130, 230, 10):
                    if ((x + y) // 10) % 2 == 0:
                        bg[y:y+10, x:x+10] = (235, 220, 200)
                    else:
                        bg[y:y+10, x:x+10] = (20, 25, 35)
            p_bokeh = tdp / "bokeh.png"
            cv2.imwrite(str(p_bokeh), bg)
            r_bokeh = ii.analyze_image(p_bokeh)
            self.assertIn(r_bokeh["dof_sharpness"]["class"], ("shallow_bokeh", "selective_focus"))
            self.assertIn("MC", r_bokeh["dof_sharpness"]["sharpest_cells"])

            # 2) Warm center vs cool outer split
            wc = np.full((300, 300, 3), (180, 110, 50), dtype=np.uint8)  # BGR cool blue outer
            wc[100:200, 100:200] = (50, 170, 235)  # BGR warm amber center
            p_wc = tdp / "warm_cool.png"
            cv2.imwrite(str(p_wc), wc)
            r_wc = ii.analyze_image(p_wc)
            self.assertIn("warm_cool_split", r_wc["color"]["temperature_profile"])

            # 3) High-key white studio backdrop
            hk = np.full((320, 240, 3), (245, 245, 245), dtype=np.uint8)
            hk[110:210, 80:160] = (140, 130, 120)
            p_hk = tdp / "high_key.png"
            cv2.imwrite(str(p_hk), hk)
            r_hk = ii.analyze_image(p_hk)
            self.assertEqual(r_hk["lighting"]["key_style"], "high_key_bright")
            self.assertEqual(r_hk["lighting"]["specular_level"], "high_key_white_backdrop")

            # 4) Low-key dark scene
            lk = np.full((300, 300, 3), (22, 22, 25), dtype=np.uint8)
            p_lk = tdp / "low_key.png"
            cv2.imwrite(str(p_lk), lk)
            r_lk = ii.analyze_image(p_lk)
            self.assertEqual(r_lk["lighting"]["key_style"], "low_key_dark")

            # 4b) Synthetic rectilinear grid (level_0) vs barrel-warped fisheye grid (level_3)
            grid = np.full((360, 480, 3), 240, dtype=np.uint8)
            for y in (45, 95, 265, 315):
                cv2.line(grid, (20, y), (460, y), (20, 20, 20), 4)
            p_rect = tdp / "rect_grid.png"
            cv2.imwrite(str(p_rect), grid)
            r_rect = ii.analyze_image(p_rect)
            self.assertEqual(r_rect["lens_distortion"]["level"], "level_0_normal_telephoto")

            yy, xx = np.mgrid[0:360, 0:480].astype(np.float32)
            nx = (xx - 240.0) / 240.0
            ny = (yy - 180.0) / 180.0
            r2 = nx * nx + ny * ny
            # Barrel remap: sample farther out in source -> lines bow outward from center
            scale_map = 1.0 + 0.55 * r2
            map_x = (nx * scale_map * 240.0 + 240.0).astype(np.float32)
            map_y = (ny * scale_map * 180.0 + 180.0).astype(np.float32)
            fish = cv2.remap(grid, map_x, map_y, cv2.INTER_LINEAR, borderValue=(240, 240, 240))
            p_fish = tdp / "fisheye_grid.png"
            cv2.imwrite(str(p_fish), fish)
            r_fish = ii.analyze_image(p_fish)
            self.assertEqual(r_fish["lens_distortion"]["level"], "level_3_fisheye_barrel")
            self.assertGreater(r_fish["lens_distortion"]["barrel_curve_index"], 5.5)

            # 5) CLI --json success + missing file exit code 2
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "inspect_image.py"), str(p_wc), "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0)
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["file"], "warm_cool.png")

            self.assertIn("camera_prior_3d", parsed)
            self.assertIn("fov_deg", parsed["camera_prior_3d"])

            # 6) --compare closed-loop macro drift detection (high-key vs low-key -> MACRO_DRIFT_REWRITE; self vs self -> MACRO_OK)
            cmp_drift = ii.compare_images(p_hk, p_lk)
            self.assertEqual(cmp_drift["verdict"], "MACRO_DRIFT_REWRITE")
            cmp_ok = ii.compare_images(p_wc, p_wc)
            self.assertEqual(cmp_ok["verdict"], "MACRO_OK_MICRO_EDIT")
            proc_cmp = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "inspect_image.py"), "--compare", str(p_hk), str(p_lk), "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_cmp.returncode, 0)
            self.assertEqual(json.loads(proc_cmp.stdout)["verdict"], "MACRO_DRIFT_REWRITE")

            proc_err = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS_DIR / "inspect_image.py"), str(tdp / "nope.jpg")],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_err.returncode, 2)


if __name__ == "__main__":
    unittest.main()
