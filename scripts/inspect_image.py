#!/usr/bin/env python3
"""Lightweight OpenCV + NumPy visual telemetry analyzer for reverse-engineering (--swap).

Extracts objective physical cues in <0.5s/image (zero GPU / zero model weights):
  1. Canvas dimensions & 32px-aligned S-tier MOSS target size
  2. 3x3 sharpness / depth-of-field map (shallow bokeh vs selective vs deep focus)
  3. 3x3 luminance, contrast span, key-light side & specular/highlight intensity
  4. 3x3 Lab warm/cool color-temperature split & top-4 dominant palette ratios
  5. Length-weighted line geometry (horizon/frame tilt, diagonals, converging verticals) & visual centroid
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np

CELL_NAMES = [
    ["TL", "TC", "TR"],
    ["ML", "MC", "MR"],
    ["BL", "BC", "BR"],
]


def _recommend_moss_32px(w: int, h: int, target_area: int = 1_048_576) -> Tuple[int, int]:
    """Recommend S-tier 32px-aligned MOSS canvas preserving aspect ratio."""
    ratio = w / max(h, 1)
    rw = math.sqrt(target_area * ratio)
    rh = target_area / max(rw, 1.0)
    mw = max(512, int(round(rw / 32.0)) * 32)
    mh = max(512, int(round(rh / 32.0)) * 32)
    return mw, mh


def _load_bgr(path: Path) -> np.ndarray:
    """Unicode-safe image loader returning 3-channel BGR uint8."""
    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError(f"无法读取图像文件: {path}")
    if img.ndim == 2:
        return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    if img.shape[2] == 4:
        # Composite transparent PNG over neutral white
        alpha = img[:, :, 3:4].astype(np.float32) / 255.0
        bgr = img[:, :, :3].astype(np.float32)
        bg = np.full_like(bgr, 255.0)
        return np.clip(bgr * alpha + bg * (1.0 - alpha), 0, 255).astype(np.uint8)
    return img[:, :, :3]


def _name_rgb(r: int, g: int, b: int) -> str:
    """Perceptual plain-English color label for a dominant RGB swatch."""
    hsv = cv2.cvtColor(np.uint8([[[b, g, r]]]), cv2.COLOR_BGR2HSV)[0, 0]
    h_deg = int(hsv[0]) * 2  # 0..359
    s = int(hsv[1]) / 255.0
    v = int(hsv[2]) / 255.0
    if v < 0.16:
        return "near_black"
    if s < 0.12:
        if v > 0.88:
            return "pure_white"
        if v > 0.68:
            return "pale_grey"
        if v > 0.40:
            return "mid_grey"
        return "charcoal_dark"
    if s < 0.28:
        tone = "pale_" if v > 0.72 else ("dark_" if v < 0.38 else "muted_")
    else:
        tone = "bright_" if v > 0.75 else ("deep_" if v < 0.38 else "")
    if h_deg < 15 or h_deg >= 345:
        hue = "red"
    elif h_deg < 35:
        hue = "amber_orange"
    elif h_deg < 55:
        hue = "warm_gold"
    elif h_deg < 80:
        hue = "olive_yellow"
    elif h_deg < 155:
        hue = "green"
    elif h_deg < 195:
        hue = "teal_cyan"
    elif h_deg < 235:
        hue = "slate_blue"
    elif h_deg < 275:
        hue = "indigo_blue"
    elif h_deg < 315:
        hue = "purple"
    else:
        hue = "rose_magenta"
    return f"{tone}{hue}"


def _grid_3x3_stats(arr: np.ndarray, fn) -> List[List[float]]:
    h, w = arr.shape[:2]
    ys = [0, h // 3, (2 * h) // 3, h]
    xs = [0, w // 3, (2 * w) // 3, w]
    out: List[List[float]] = []
    for r in range(3):
        row = []
        for c in range(3):
            patch = arr[ys[r]:ys[r + 1], xs[c]:xs[c + 1]]
            row.append(float(fn(patch)))
        out.append(row)
    return out


def _estimate_lens_distortion(gray: np.ndarray, lines: np.ndarray | None, vert_spread_deg: float) -> Dict[str, Any]:
    """Estimate 0-3 lens distortion level via peripheral radial-outward barrel curvature + inward line convergence."""
    gh, gw = gray.shape
    cx, cy = gw / 2.0, gh / 2.0
    max_r = math.hypot(cx, cy) or 1.0

    blur = cv2.GaussianBlur(gray, (5, 5), 1.2)
    edges = cv2.Canny(blur, 50, 140)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)

    min_len = min(gh, gw) * 0.16
    barrel_arcs: List[Tuple[float, float]] = []
    for cnt in contours:
        pts = cnt[:, 0, :].astype(np.float32)
        if len(pts) < int(min_len):
            continue
        sub = pts[::max(1, len(pts) // 40)]
        dmat = np.sum((sub[:, None, :] - sub[None, :, :]) ** 2, axis=-1)
        i1, i2 = np.unravel_index(np.argmax(dmat), dmat.shape)
        p1, p2 = sub[i1], sub[i2]
        chord = float(math.hypot(p2[0] - p1[0], p2[1] - p1[1]))
        if chord < min_len:
            continue
        arc_len = float(cv2.arcLength(cnt, False))
        if arc_len > chord * 2.2:
            continue
        mid = 0.5 * (p1 + p2)
        r_norm = math.hypot(mid[0] - cx, mid[1] - cy) / max_r
        if r_norm < 0.22:
            continue
        v = (p2 - p1) / chord
        n = np.array([-v[1], v[0]], dtype=np.float32)
        if float(np.dot(n, mid - np.array([cx, cy], dtype=np.float32))) < 0:
            n = -n
        rel = pts - p1
        proj = rel @ v
        in_span = (proj >= 0.1 * chord) & (proj <= 0.9 * chord)
        if int(np.sum(in_span)) < 10:
            continue
        signed_d = rel[in_span] @ n
        if float(np.median(signed_d)) <= 0.0:
            continue
        sag_ratio = float(np.percentile(signed_d, 85)) / chord
        if 0.022 <= sag_ratio <= 0.28:
            barrel_arcs.append((sag_ratio, chord / max(gh, gw)))

    barrel_arcs.sort(key=lambda x: -(x[0] * x[1]))
    top_b = barrel_arcs[:6]
    barrel_index = round(sum(s * l for s, l in top_b) * 100.0, 2)
    max_sagitta = round(max((s for s, _ in top_b), default=0.0), 3)

    conv_len, tot_v_len = 0.0, 0.0
    if lines is not None:
        for x1, y1, x2, y2 in lines.reshape(-1, 4):
            dx, dy = float(x2 - x1), float(y2 - y1)
            ln = math.hypot(dx, dy)
            ang = math.degrees(math.atan2(dy, dx))
            if ang >= 90.0:
                ang -= 180.0
            elif ang < -90.0:
                ang += 180.0
            if 45.0 <= abs(ang) <= 88.0:
                tot_v_len += ln
                mx = 0.5 * (x1 + x2) - cx
                if abs(mx) > gw * 0.15 and (90.0 - abs(ang)) >= 6.0:
                    conv_len += ln
    conv_ratio = round(conv_len / max(tot_v_len, 1.0) * 100.0, 1)

    if (max_sagitta >= 0.095 and barrel_index >= 2.5) or (barrel_index >= 5.5 and len(top_b) >= 3 and max_sagitta >= 0.042):
        level = "level_3_fisheye_barrel"
    elif (conv_ratio >= 55.0 and vert_spread_deg >= 10.0) or (max_sagitta >= 0.065 and conv_ratio >= 40.0):
        level = "level_2_ultrawide_converging"
    elif conv_ratio >= 30.0 and vert_spread_deg >= 6.0:
        level = "level_1_mild_wide"
    else:
        level = "level_0_normal_telephoto"

    return {
        "level": level,
        "barrel_curve_index": barrel_index,
        "max_barrel_sagitta": max_sagitta,
        "barrel_arc_count": len(top_b),
        "peripheral_convergence_pct": conv_ratio,
    }


def analyze_image(image_path: str | Path) -> Dict[str, Any]:
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在: {path}")

    bgr_orig = _load_bgr(path)
    orig_h, orig_w = bgr_orig.shape[:2]
    moss_w, moss_h = _recommend_moss_32px(orig_w, orig_h)
    orient = "square" if abs(orig_w - orig_h) / max(orig_w, orig_h) < 0.08 else ("portrait" if orig_h > orig_w else "landscape")

    # Normalize working resolution (max side 768) for resolution-invariant sharpness & Hough metrics
    scale = min(1.0, 768.0 / max(orig_w, orig_h))
    bgr = cv2.resize(bgr_orig, (max(32, int(orig_w * scale)), max(32, int(orig_h * scale))), interpolation=cv2.INTER_AREA) if scale < 1.0 else bgr_orig
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)

    # 1. Sharpness / DoF 3x3 map (Tenengrad + Laplacian hybrid)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad_mag = np.sqrt(gx * gx + gy * gy)
    lap_abs = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))
    sharp_field = 0.65 * grad_mag + 0.35 * lap_abs

    # Compute per-cell sharpness AND low-frequency tonal variation (to separate flat empty sky/backdrop from optical bokeh)
    sharp_raw = _grid_3x3_stats(sharp_field, lambda p: float(np.percentile(p, 85)))
    gray_blur = cv2.GaussianBlur(gray.astype(np.float32), (0, 0), 6.0)
    lowfreq_std = _grid_3x3_stats(gray_blur, lambda p: float(np.std(p)))
    flat_sharp = [(sharp_raw[r][c], CELL_NAMES[r][c], lowfreq_std[r][c]) for r in range(3) for c in range(3)]
    flat_sharp.sort(key=lambda x: x[0])
    max_s = max(v for v, _, _ in flat_sharp) or 1.0
    sharp_norm = [[round(sharp_raw[r][c] / max_s * 100.0, 1) for c in range(3)] for r in range(3)]

    # Exclude featureless flat-empty cells (e.g. uniform white studio or blank overcast sky: lowfreq_std < 9.5)
    non_empty = [x for x in flat_sharp if x[2] >= 9.5]
    pool = non_empty if len(non_empty) >= 4 else flat_sharp
    blur_bg_med = float(np.median([v for v, _, _ in pool[:max(2, min(3, len(pool) // 2))]]))
    focus_peak = float(np.mean([v for v, _, _ in pool[-2:]]))
    dof_ratio = round(focus_peak / max(blur_bg_med, 1.0), 2)
    top_avg = float(np.mean(sharp_raw[0]))
    center_avg = float(np.mean([sharp_raw[1][0], sharp_raw[1][1], sharp_raw[1][2]]))

    if dof_ratio >= 3.2 and blur_bg_med < 26.0:
        dof_class = "shallow_bokeh"
    elif dof_ratio >= 2.0 and (blur_bg_med < 36.0 or center_avg / max(top_avg, 1.0) >= 2.0):
        dof_class = "selective_focus"
    else:
        dof_class = "deep_focus"

    # 2. Lighting, luminance, specular & key-light direction (CIE Lab)
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    L = lab[:, :, 0] * (100.0 / 255.0)
    b_ch = lab[:, :, 2] - 128.0  # >0 warm yellow/amber, <0 cool blue/cyan

    L_grid = [[round(v, 1) for v in row] for row in _grid_3x3_stats(L, np.mean)]
    mean_L = round(float(np.mean(L)), 1)
    p5_L, p95_L = float(np.percentile(L, 5)), float(np.percentile(L, 95))
    contrast_span = round(p95_L - p5_L, 1)
    shadow_pct = round(float(np.mean(L < 25.0) * 100.0), 1)
    highlight_pct = round(float(np.mean(L > 85.0) * 100.0), 1)
    specular_pct = round(float(np.mean(L > 95.0) * 100.0), 1)

    if mean_L >= 72.0 and shadow_pct < 16.0:
        key_style = "high_key_bright"
    elif mean_L <= 35.0 or shadow_pct >= 50.0:
        key_style = "low_key_dark"
    elif contrast_span >= 72.0:
        key_style = "high_contrast_dramatic"
    else:
        key_style = "balanced_midtone"

    if key_style == "high_key_bright" and highlight_pct >= 30.0:
        specular_level = "high_key_white_backdrop"
    elif specular_pct >= 3.0 or highlight_pct >= 15.0:
        specular_level = "strong_specular_or_blown"
    elif highlight_pct >= 4.0:
        specular_level = "moderate_highlights"
    else:
        specular_level = "matte_low_specular"

    left_L = float(np.mean([L_grid[r][0] for r in range(3)]))
    right_L = float(np.mean([L_grid[r][2] for r in range(3)]))
    top_L = float(np.mean(L_grid[0]))
    bot_L = float(np.mean(L_grid[2]))
    h_dir = "viewer_left" if left_L - right_L >= 6.0 else ("viewer_right" if right_L - left_L >= 6.0 else "horizontal_even")
    v_dir = "top_lit" if top_L - bot_L >= 8.0 else ("bottom_lit" if bot_L - top_L >= 8.0 else "vertical_even")
    brightest_cell = max(((L_grid[r][c], CELL_NAMES[r][c]) for r in range(3) for c in range(3)), key=lambda x: x[0])[1]
    darkest_cell = min(((L_grid[r][c], CELL_NAMES[r][c]) for r in range(3) for c in range(3)), key=lambda x: x[0])[1]

    # 3. Color temperature split (3x3 b* grid) & top-4 dominant palette
    b_grid = [[round(v, 1) for v in row] for row in _grid_3x3_stats(b_ch, np.mean)]
    b_vals = [(b_grid[r][c], CELL_NAMES[r][c]) for r in range(3) for c in range(3)]
    warmest_val, warmest_cell = max(b_vals, key=lambda x: x[0])
    coolest_val, coolest_cell = min(b_vals, key=lambda x: x[0])
    temp_spread = round(warmest_val - coolest_val, 1)
    mean_b = round(float(np.mean(b_ch)), 1)

    if temp_spread >= 10.0 and (warmest_val >= 4.0 and coolest_val <= 1.0):
        temp_profile = f"warm_cool_split (warm@{warmest_cell}:{warmest_val:+.1f} vs cool@{coolest_cell}:{coolest_val:+.1f})"
    elif temp_spread >= 14.0:
        temp_profile = f"strong_temp_gradient (warmest@{warmest_cell}:{warmest_val:+.1f} vs coolest@{coolest_cell}:{coolest_val:+.1f})"
    elif mean_b >= 6.0:
        temp_profile = f"unified_warm (mean_b={mean_b:+.1f})"
    elif mean_b <= -5.0:
        temp_profile = f"unified_cool (mean_b={mean_b:+.1f})"
    else:
        temp_profile = f"neutral_balanced (mean_b={mean_b:+.1f})"

    # Fast k-means palette on 128px thumbnail
    small = cv2.resize(bgr, (128, max(32, int(128 * bgr.shape[0] / bgr.shape[1]))), interpolation=cv2.INTER_AREA)
    pixels = small.reshape(-1, 3).astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 12, 1.5)
    cv2.setRNGSeed(42)
    _, labels, centers = cv2.kmeans(pixels, 4, None, criteria, 2, cv2.KMEANS_PP_CENTERS)
    counts = np.bincount(labels.flatten(), minlength=4)
    total_px = float(len(pixels))
    merged_pal: Dict[str, Dict[str, Any]] = {}
    for idx in np.argsort(-counts):
        b_c, g_c, r_c = [int(round(v)) for v in centers[idx]]
        cname = _name_rgb(r_c, g_c, b_c)
        pct_val = counts[idx] / total_px * 100.0
        if cname in merged_pal:
            merged_pal[cname]["pct"] = round(merged_pal[cname]["pct"] + pct_val, 1)
        else:
            merged_pal[cname] = {"name": cname, "hex": f"#{r_c:02X}{g_c:02X}{b_c:02X}", "pct": round(pct_val, 1)}
    palette = sorted(merged_pal.values(), key=lambda x: -x["pct"])

    # 4. Line geometry, horizon/vertical tilt & visual weight centroid
    edges = cv2.Canny(gray, 60, 150)
    min_len = max(24, int(min(gray.shape) * 0.08))
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180.0, threshold=45, minLineLength=min_len, maxLineGap=10)
    buckets = {"horizontal": 0.0, "vertical": 0.0, "diag_up_right": 0.0, "diag_up_left": 0.0}
    horiz_angles: List[Tuple[float, float]] = []
    horiz_ys: List[Tuple[float, float]] = []
    vert_deviations: List[float] = []
    if lines is not None:
        for x1, y1, x2, y2 in lines.reshape(-1, 4):
            dx, dy = float(x2 - x1), float(y2 - y1)
            length = math.hypot(dx, dy)
            if length < min_len:
                continue
            # Normalize direction to [-90, 90) degrees (image y-down: dy>0 is slope down-right)
            ang = math.degrees(math.atan2(dy, dx))
            if ang >= 90.0:
                ang -= 180.0
            elif ang < -90.0:
                ang += 180.0
            abs_a = abs(ang)
            if abs_a <= 15.0:
                buckets["horizontal"] += length
                horiz_angles.append((ang, length))
                horiz_ys.append(((y1 + y2) * 0.5 / max(gray.shape[0], 1) * 100.0, length))
            elif abs_a >= 75.0:
                buckets["vertical"] += length
                vert_deviations.append(90.0 - abs_a)
            elif ang < 0:
                buckets["diag_up_right"] += length
            else:
                buckets["diag_up_left"] += length

    tot_len = sum(buckets.values())
    if tot_len > 0:
        line_ratios = {k: round(v / tot_len * 100.0, 1) for k, v in buckets.items()}
        dom_flow = max(line_ratios.items(), key=lambda x: x[1])[0]
    else:
        line_ratios = {k: 0.0 for k in buckets}
        dom_flow = "organic_soft_no_hard_lines"

    horizon_tilt_deg = 0.0
    if horiz_angles:
        # Length-weighted median angle
        horiz_angles.sort(key=lambda x: x[0])
        half_w = sum(w for _, w in horiz_angles) / 2.0
        acc = 0.0
        for a, w in horiz_angles:
            acc += w
            if acc >= half_w:
                horizon_tilt_deg = round(a, 1)
                break
    vert_spread_deg = round(float(np.percentile(vert_deviations, 75)), 1) if len(vert_deviations) >= 3 else 0.0

    # Visual weight centroid from gradient energy
    gh, gw = grad_mag.shape
    w_sum = float(np.sum(grad_mag)) or 1.0
    xs_idx = np.arange(gw, dtype=np.float32)[None, :]
    ys_idx = np.arange(gh, dtype=np.float32)[:, None]
    cx_pct = round(float(np.sum(grad_mag * xs_idx) / w_sum / gw * 100.0), 1)
    cy_pct = round(float(np.sum(grad_mag * ys_idx) / w_sum / gh * 100.0), 1)
    h_bal = "left_heavy" if cx_pct < 44.0 else ("right_heavy" if cx_pct > 56.0 else "horizontally_centered")
    v_bal = "top_heavy" if cy_pct < 44.0 else ("bottom_heavy" if cy_pct > 56.0 else "vertically_centered")

    # 5. Closed-loop 3D camera prior (for frustum_preview.py) & anti-blunder prompt hints
    lens_dist = _estimate_lens_distortion(gray, lines, vert_spread_deg)
    d_lvl = lens_dist["level"]
    if d_lvl == "level_3_fisheye_barrel":
        est_fov, equiv_mm = 108, "8-12mm"
    elif d_lvl == "level_2_ultrawide_converging":
        est_fov, equiv_mm = 86, "14-20mm"
    elif d_lvl == "level_1_mild_wide":
        est_fov, equiv_mm = 60, "28-35mm"
    else:
        est_fov, equiv_mm = (34, "70-85mm") if dof_class == "shallow_bokeh" else (48, "45-55mm")

    if horiz_ys:
        horiz_ys.sort(key=lambda x: x[0])
        half_hy = sum(w for _, w in horiz_ys) / 2.0
        acc_hy, horizon_y_pct = 0.0, 50.0
        for yv, wv in horiz_ys:
            acc_hy += wv
            if acc_hy >= half_hy:
                horizon_y_pct = round(yv, 1)
                break
    else:
        horizon_y_pct = 50.0
    pitch_hint = (
        "high_horizon_downward_pitch" if horizon_y_pct < 38.0
        else ("low_horizon_upward_pitch" if horizon_y_pct > 62.0 else "eye_level_mid_horizon")
    )
    camera_prior = {
        "fov_deg": est_fov,
        "equiv_mm": equiv_mm,
        "roll_deg": horizon_tilt_deg,
        "horizon_y_pct": horizon_y_pct,
        "pitch_hint": pitch_hint,
    }

    hints: List[str] = []
    if dof_class == "shallow_bokeh":
        hints.append(f"浅景深奶油虚化：焦点锁 {','.join(n for _, n, _ in flat_sharp[-2:][::-1])}，禁写背景清晰纹理与锐利倒影")
    if d_lvl == "level_3_fisheye_barrel":
        hints.append("鱼眼桶形畸变：禁写死 N-head，须写可见球面弧弯与贴镜前景放大")
    elif d_lvl == "level_2_ultrawide_converging":
        hints.append("强超广角汇聚：写明建筑/竖线向心斜倒与近大远小拉伸")
    if temp_profile.startswith("warm_cool_split"):
        hints.append(f"冷暖对撞光：分开写死暖区@{warmest_cell}与冷区@{coolest_cell}，禁写成统一平逆光")
    if key_style == "low_key_dark":
        hints.append("暗调压光：保大面积暗部与局部聚光，禁把环境补亮成均匀平光")

    return {
        "file": path.name,
        "canvas": {
            "width": orig_w,
            "height": orig_h,
            "aspect_ratio": round(orig_w / max(orig_h, 1), 3),
            "orientation": orient,
            "recommended_moss_s_32px": f"{moss_w}x{moss_h}",
        },
        "dof_sharpness": {
            "class": dof_class,
            "peak_to_bg_ratio": dof_ratio,
            "sharpest_cells": [name for _, name, _ in flat_sharp[-2:][::-1]],
            "blurriest_cells": [name for _, name, _ in pool[:3]],
            "grid_3x3_norm": sharp_norm,
        },
        "lighting": {
            "key_style": key_style,
            "specular_level": specular_level,
            "mean_L": mean_L,
            "contrast_span": contrast_span,
            "shadow_pct": shadow_pct,
            "highlight_pct": highlight_pct,
            "specular_clip_pct": specular_pct,
            "key_light_bias": f"{h_dir} / {v_dir}",
            "brightest_cell": brightest_cell,
            "darkest_cell": darkest_cell,
            "grid_3x3_L": L_grid,
        },
        "color": {
            "temperature_profile": temp_profile,
            "temp_spread_b": temp_spread,
            "grid_3x3_b": b_grid,
            "dominant_palette": palette,
        },
        "lens_distortion": lens_dist,
        "camera_prior_3d": camera_prior,
        "prompt_guard_hints": hints,
        "geometry_flow": {
            "dominant_line_flow": dom_flow,
            "line_ratios_pct": line_ratios,
            "horizon_tilt_deg": horizon_tilt_deg,
            "vertical_tilt_spread_deg": vert_spread_deg,
            "visual_centroid_pct": [cx_pct, cy_pct],
            "visual_balance": f"{h_bal}, {v_bal}",
        },
    }


def format_compact(report: Dict[str, Any]) -> str:
    cv = report["canvas"]
    df = report["dof_sharpness"]
    lg = report["lighting"]
    cl = report["color"]
    ld = report["lens_distortion"]
    gm = report["geometry_flow"]
    pal_str = ", ".join(f"{p['name']} {p['pct']}%" for p in cl["dominant_palette"])
    lines = [
        f"=== {report['file']} ({cv['width']}x{cv['height']} {cv['orientation']} -> MOSS S: {cv['recommended_moss_s_32px']}) ===",
        f"  DoF/清晰度 : {df['class']} (峰/背比={df['peak_to_bg_ratio']}x) | 最锐={','.join(df['sharpest_cells'])} | 最糊={','.join(df['blurriest_cells'])}",
        f"  镜头畸变   : {ld['level']} (桶形弧弯={ld['barrel_curve_index']}, 最大弓高={ld['max_barrel_sagitta']}, 外缘汇聚={ld['peripheral_convergence_pct']}%)",
        f"  光照/反光  : {lg['key_style']} | 反光={lg['specular_level']} (均亮L={lg['mean_L']}, 光比={lg['contrast_span']}, 暗部={lg['shadow_pct']}%, 高光={lg['highlight_pct']}%, 过曝={lg['specular_clip_pct']}%)",
        f"  主光方位   : {lg['key_light_bias']} (最亮@{lg['brightest_cell']}, 最暗@{lg['darkest_cell']})",
        f"  冷暖/色盘  : {cl['temperature_profile']} | 色块: {pal_str}",
        f"  线条/重心  : 主走向={gm['dominant_line_flow']} (水平倾角={gm['horizon_tilt_deg']:+.1f}°, 竖线斜度={gm['vertical_tilt_spread_deg']}°) | 重心=({gm['visual_centroid_pct'][0]}%, {gm['visual_centroid_pct'][1]}%) [{gm['visual_balance']}]",
        f"  3D相机建议 : fov={report['camera_prior_3d']['fov_deg']}° ({report['camera_prior_3d']['equiv_mm']}) | roll={report['camera_prior_3d']['roll_deg']:+.1f}° | 地平线y={report['camera_prior_3d']['horizon_y_pct']}% ({report['camera_prior_3d']['pitch_hint']})",
    ]
    if report["prompt_guard_hints"]:
        lines.append("  防呆提示   : " + "；".join(report["prompt_guard_hints"]))
    return "\n".join(lines)


def compare_images(ref_path: str | Path, gen_path: str | Path) -> Dict[str, Any]:
    """Compare reference vs generated image across the 3 macro pillars (DoF, Lighting/Temp, Geometry/Distortion)."""
    ref = analyze_image(ref_path)
    gen = analyze_image(gen_path)
    drifts: List[str] = []

    # 1) DoF drift
    rd, gd = ref["dof_sharpness"]["class"], gen["dof_sharpness"]["class"]
    if rd == "shallow_bokeh" and gd == "deep_focus":
        drifts.append(f"[大梁漂移·景深] 原图为浅景深虚化({ref['dof_sharpness']['peak_to_bg_ratio']}x)，出图退化成全景深锐利({gen['dof_sharpness']['peak_to_bg_ratio']}x)")
    elif rd == "deep_focus" and gd == "shallow_bokeh":
        drifts.append(f"[大梁漂移·景深] 原图为全景深，出图过度虚化({gen['dof_sharpness']['peak_to_bg_ratio']}x)")

    # 2) Lighting & contrast drift
    dL = round(gen["lighting"]["mean_L"] - ref["lighting"]["mean_L"], 1)
    dC = round(gen["lighting"]["contrast_span"] - ref["lighting"]["contrast_span"], 1)
    if abs(dL) >= 16.0:
        drifts.append(f"[大梁漂移·亮度] 平均亮度偏移 {dL:+.1f} (原图 {ref['lighting']['mean_L']} vs 出图 {gen['lighting']['mean_L']})")
    if abs(dC) >= 22.0:
        drifts.append(f"[大梁漂移·光比] 光比跨度偏移 {dC:+.1f} (原图 {ref['lighting']['contrast_span']} vs 出图 {gen['lighting']['contrast_span']})")

    # 3) Color temperature drift
    r_b = float(np.mean(ref["color"]["grid_3x3_b"]))
    g_b = float(np.mean(gen["color"]["grid_3x3_b"]))
    db = round(g_b - r_b, 1)
    if abs(db) >= 9.0:
        drifts.append(f"[大梁漂移·冷暖] 全局色温偏移 b*={db:+.1f} (原图 {r_b:+.1f} vs 出图 {g_b:+.1f})")

    # 4) Distortion & composition centroid drift
    r_lv, g_lv = ref["lens_distortion"]["level"], gen["lens_distortion"]["level"]
    if r_lv == "level_3_fisheye_barrel" and g_lv != "level_3_fisheye_barrel":
        drifts.append(f"[大梁漂移·畸变] 原图为鱼眼桶形({ref['lens_distortion']['max_barrel_sagitta']})，出图未还原鱼眼弧弯({g_lv})")
    rc, gc = ref["geometry_flow"]["visual_centroid_pct"], gen["geometry_flow"]["visual_centroid_pct"]
    cdist = round(math.hypot(gc[0] - rc[0], gc[1] - rc[1]), 1)
    if cdist >= 14.0:
        drifts.append(f"[大梁漂移·重心] 视觉重心偏移 {cdist}% (原图 {rc} vs 出图 {gc})")

    verdict = "MACRO_DRIFT_REWRITE" if drifts else "MACRO_OK_MICRO_EDIT"
    return {
        "verdict": verdict,
        "drifts": drifts,
        "delta": {"mean_L": dL, "contrast_span": dC, "mean_b": db, "centroid_shift_pct": cdist},
        "ref": ref,
        "gen": gen,
    }


def format_compare(cmp_res: Dict[str, Any]) -> str:
    tag = "🚨 大梁错位（建议直接归零重写）" if cmp_res["verdict"] == "MACRO_DRIFT_REWRITE" else "✅ 宏观大梁基本对齐（可做局部微创）"
    lines = [
        f"=== 返修闭环体检：{cmp_res['ref']['file']} vs {cmp_res['gen']['file']} ===",
        f"  结论 : {tag}",
        f"  差值 : Δ亮度={cmp_res['delta']['mean_L']:+.1f} | Δ光比={cmp_res['delta']['contrast_span']:+.1f} | Δ冷暖b*={cmp_res['delta']['mean_b']:+.1f} | 重心偏移={cmp_res['delta']['centroid_shift_pct']}%",
    ]
    if cmp_res["drifts"]:
        for d in cmp_res["drifts"]:
            lines.append(f"  - {d}")
    else:
        lines.append("  - 景深、光比、冷暖与畸变大梁均在合理容差内")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="轻量级 OpenCV 识图物理体检工具（零权重 / <0.5s），输出景深/光影/冷暖/畸变/3D相机先验，支持 --compare 返修大梁差分。"
    )
    p.add_argument("images", nargs="+", help="1 张或多张参考图路径（配合 --compare 时传 <原图> <出图>）")
    p.add_argument("--compare", action="store_true", help="对比原图与出图的宏观大梁漂移（需传恰好 2 张图）")
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出完整指标")
    return p


def main(argv: List[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.compare:
        if len(args.images) != 2:
            print("[ERROR] --compare 模式需要恰好 2 张图：<原图> <出图>", file=sys.stderr)
            return 2
        try:
            res = compare_images(args.images[0], args.images[1])
        except Exception as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else format_compare(res))
        return 0
    results = []
    for img in args.images:
        try:
            results.append(analyze_image(img))
        except Exception as exc:
            print(f"[ERROR] {img}: {exc}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps(results[0] if len(results) == 1 else results, ensure_ascii=False, indent=2))
    else:
        print("\n\n".join(format_compact(r) for r in results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
