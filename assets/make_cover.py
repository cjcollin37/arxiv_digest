"""Generate the podcast cover art (3000x3000 PNG): starfield, a planet limb, blocky centered text."""
import random, sys
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

N = 3000
out = sys.argv[1]   # e.g. cover.png, then convert to JPEG (sips -s format jpeg ...)
rng = random.Random(7)

# Deep-space background: radial gradient from indigo to near-black
y, x = np.mgrid[0:N, 0:N]
r = np.hypot(x - N * 0.5, y - N * 0.42) / (N * 0.75)
r = np.clip(r, 0, 1)[..., None]
inner, outer = np.array([38, 30, 92]), np.array([4, 4, 16])
bg = (inner * (1 - r) + outer * r).astype(np.uint8)
img = Image.fromarray(bg, "RGB")

# Stars
stars = Image.new("RGBA", (N, N), (0, 0, 0, 0))
d = ImageDraw.Draw(stars)
for _ in range(900):
    sx, sy = rng.uniform(0, N), rng.uniform(0, N)
    s = rng.choice([2, 2, 3, 3, 4, 5, 7])
    a = rng.randint(110, 255)
    tint = rng.choice([(255, 255, 255), (200, 215, 255), (255, 235, 210)])
    d.ellipse([sx - s, sy - s, sx + s, sy + s], fill=tint + (a,))
glow = stars.filter(ImageFilter.GaussianBlur(4))
img = Image.alpha_composite(img.convert("RGBA"), glow)
img = Image.alpha_composite(img, stars)

# Planet limb rising from the bottom, with an atmospheric glow
planet = Image.new("RGBA", (N, N), (0, 0, 0, 0))
pd = ImageDraw.Draw(planet)
cx, cy, R = N * 0.5, N * 1.72, N * 0.95
pd.ellipse([cx - R - 60, cy - R - 60, cx + R + 60, cy + R + 60], fill=(255, 140, 70, 150))
planet = planet.filter(ImageFilter.GaussianBlur(70))
pd = ImageDraw.Draw(planet)
pd.ellipse([cx - R, cy - R, cx + R, cy + R], fill=(22, 14, 40, 255))
img = Image.alpha_composite(img, planet)

# Big blocky text, one word per line, centered
font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Black.ttf", 560)
words = ["ARXIV", "DAILY", "DIGEST"]
draw = ImageDraw.Draw(img)
line_h = 640
top = N * 0.47 - line_h * len(words) / 2
shadow = Image.new("RGBA", (N, N), (0, 0, 0, 0))
sd = ImageDraw.Draw(shadow)
for i, w in enumerate(words):
    yy = top + i * line_h + line_h / 2
    sd.text((N / 2, yy + 25), w, font=font, anchor="mm", fill=(0, 0, 0, 170))
img = Image.alpha_composite(img, shadow.filter(ImageFilter.GaussianBlur(18)))
draw = ImageDraw.Draw(img)
for i, w in enumerate(words):
    yy = top + i * line_h + line_h / 2
    draw.text((N / 2, yy), w, font=font, anchor="mm", fill=(255, 255, 255, 255))

img.convert("RGB").save(out, optimize=True)
