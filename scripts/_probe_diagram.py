from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw

SRC = Path(
    r"C:\Users\yenat\.cursor\projects\c-Users-yenat-OneDrive-Documents-GitHub-Merck-Therapeutic-Potency-Project"
    r"\assets\c__Users_yenat_AppData_Roaming_Cursor_User_workspaceStorage_767bd0e65604f5f2c8cc9182c8acbdf7_images_image-288d4e67-083a-4547-baec-1bd6a903a96d.jpg"
)
OUT = Path(r"c:\Users\yenat\OneDrive\Documents\GitHub\Merck_Therapeutic_Potency_Project\scripts\outputs\_probe.png")

arr = np.asarray(Image.open(SRC).convert("RGB"))
g = arr.mean(axis=2)
ink = g < 240
counts = ink.sum(axis=1)
spans = np.zeros(len(counts), dtype=int)
for i, row in enumerate(ink):
    xs = np.flatnonzero(row)
    if len(xs):
        spans[i] = int(xs[-1] - xs[0] + 1)

print("count percentiles", np.percentile(counts, [50, 75, 90, 95, 99]))
print("span percentiles", np.percentile(spans, [50, 75, 90, 95, 99]))

# classify box-like rows
is_box = (spans > 250) & (counts > 80)
# find bands
bands = []
start = None
for i, v in enumerate(is_box):
    if v and start is None:
        start = i
    elif not v and start is not None:
        if i - start > 10:
            bands.append((start, i, i - start, int(spans[start:i].mean()), int(counts[start:i].mean())))
        start = None
if start is not None:
    bands.append((start, len(is_box), len(is_box) - start, int(spans[start:].mean()), int(counts[start:].mean())))
print("bands", bands)

# also try gap detection: rows with low count = gap/arrow
is_gap = counts < 40
gap_bands = []
start = None
for i, v in enumerate(is_gap):
    if v and start is None:
        start = i
    elif not v and start is not None:
        if i - start > 5:
            gap_bands.append((start, i, i - start))
        start = None
print("gap-ish", gap_bands)

im = Image.open(SRC).convert("RGB")
d = ImageDraw.Draw(im)
for a, b, *_ in bands:
    d.rectangle([0, a, im.width - 1, b], outline=(220, 38, 38), width=2)
for a, b, _ in gap_bands:
    d.rectangle([0, a, im.width - 1, b], outline=(34, 197, 94), width=1)
OUT.parent.mkdir(parents=True, exist_ok=True)
im.save(OUT)
print("wrote", OUT)
