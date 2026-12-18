"""Shorten center-stage gaps without damaging the left Feedback Agent column."""
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

SRC = Path(
    r"C:\Users\yenat\.cursor\projects\c-Users-yenat-OneDrive-Documents-GitHub-Merck-Therapeutic-Potency-Project"
    r"\assets\c__Users_yenat_AppData_Roaming_Cursor_User_workspaceStorage_767bd0e65604f5f2c8cc9182c8acbdf7_images_image-288d4e67-083a-4547-baec-1bd6a903a96d.jpg"
)
OUT = Path(r"c:\Users\yenat\OneDrive\Documents\GitHub\Merck_Therapeutic_Potency_Project\Vertical_Alternative.png")
OUT_DIR = Path(r"c:\Users\yenat\OneDrive\Documents\GitHub\Merck_Therapeutic_Potency_Project\scripts\outputs")

# Center-column gaps only (y ranges on original).
GAPS = [
    (95, 168),   # planner -> designers
    (350, 408),  # designers -> validation
    (472, 530),  # validation -> dock
]
KEEP_GAP = 16
LEFT_KEEP_X = 290  # preserve leftmost pixels through gap deletion by resampling


def load_font(size: int) -> ImageFont.ImageFont:
    for path in (
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ):
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            pass
    return ImageFont.load_default()


def compress_center(arr: np.ndarray) -> tuple[np.ndarray, list[tuple[int, int, int]]]:
    """Delete center-gap rows; vertically resample the left strip so Feedback Agent stays intact."""
    h, w = arr.shape[:2]
    left = arr[:, :LEFT_KEEP_X].copy()
    right = arr[:, LEFT_KEEP_X:].copy()

    keep = np.ones(h, dtype=bool)
    gap_meta = []
    for a, b in GAPS:
        a, b = max(0, a), min(h, b)
        if b - a <= KEEP_GAP:
            continue
        mid = (a + b) // 2
        lo = mid - KEEP_GAP // 2
        hi = lo + KEEP_GAP
        keep[a:lo] = False
        keep[hi:b] = False
        gap_meta.append((a, b, int(keep[a:b].sum())))

    right_c = right[keep]
    new_h = right_c.shape[0]
    # Resize left strip to new height with high-quality vertical scale
    left_img = Image.fromarray(left).resize((LEFT_KEEP_X, new_h), Image.Resampling.LANCZOS)
    left_c = np.asarray(left_img)
    out = np.concatenate([left_c, right_c], axis=1)
    return out, gap_meta


def map_gap_mid_y(orig_mid: int, gaps=GAPS, keep=KEEP_GAP, h_orig=682) -> int:
    """Approximate y in compressed image for an original y."""
    y = 0
    deleted_before = 0
    for a, b in gaps:
        if orig_mid < a:
            break
        band = b - a
        drop = max(0, band - keep)
        if orig_mid >= b:
            deleted_before += drop
        else:
            # inside gap: map to kept center
            return a - deleted_before + keep // 2
    return orig_mid - deleted_before


def draw_label(draw, xy, text, font, pad=16):
    x, y = xy
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    rect = [x, y, x + tw + 2 * pad, y + th + 2 * pad]
    draw.rounded_rectangle(
        [rect[0] + 4, rect[1] + 4, rect[2] + 4, rect[3] + 4],
        radius=14,
        fill=(226, 232, 240),
    )
    draw.rounded_rectangle(rect, radius=14, fill=(255, 255, 255), outline=(30, 64, 175), width=5)
    draw.text((x + pad, y + pad - bbox[1]), text, font=font, fill=(15, 23, 42))
    return rect


def main():
    src = Image.open(SRC).convert("RGB")
    arr = np.asarray(src)
    compact, meta = compress_center(arr)
    print("src", src.size, "->", (compact.shape[1], compact.shape[0]), "gaps", meta)

    scale = 4
    hq = Image.fromarray(compact).resize(
        (compact.shape[1] * scale, compact.shape[0] * scale), Image.Resampling.LANCZOS
    )

    pad_l, pad_r, pad_t, pad_b = 30 * scale, 460 * scale, 24 * scale, 24 * scale
    canvas = Image.new("RGB", (hq.width + pad_l + pad_r, hq.height + pad_t + pad_b), (255, 255, 255))
    canvas.paste(hq, (pad_l, pad_t))
    draw = ImageDraw.Draw(canvas)

    font = load_font(56)
    font2 = load_font(48)

    # Label Y at compressed gap midpoints; X clearly to the RIGHT of center shaft
    y30 = map_gap_mid_y((GAPS[1][0] + GAPS[1][1]) // 2)
    y10 = map_gap_mid_y((GAPS[2][0] + GAPS[2][1]) // 2)
    shaft_x = pad_l + int(0.55 * hq.width)

    draw_label(draw, (shaft_x + 70, pad_t + y30 * scale - 45), "30 candidate molecules", font)
    draw_label(draw, (shaft_x + 70, pad_t + y10 * scale - 45), "10 best candidates", font)

    # Left of dock / beside return path, below Feedback Agent
    y2 = map_gap_mid_y(600)
    draw_label(
        draw,
        (pad_l + 20, pad_t + y2 * scale - 30),
        "2 molecules promoted to new-best",
        font2,
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    canvas.resize((canvas.width // 2, canvas.height // 2), Image.Resampling.LANCZOS).save(
        OUT_DIR / "_diagram_compact_preview.png"
    )
    canvas.save(OUT, "PNG", optimize=True)
    print("wrote", OUT, canvas.size, f"{OUT.stat().st_size/1e6:.2f} MB")


if __name__ == "__main__":
    main()
