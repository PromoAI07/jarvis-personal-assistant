"""One-shot: generate jarvis.ico (arc-reactor style) for the desktop shortcut."""
import math

from PIL import Image, ImageDraw

S = 256
img = Image.new("RGBA", (S, S), (0, 6, 10, 255))
d = ImageDraw.Draw(img)
cx = cy = S // 2

for r, w, a in [(108, 6, 70), (92, 4, 110), (74, 8, 160), (52, 5, 210)]:
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(0, 212, 255, a), width=w)

d.ellipse([cx - 30, cy - 30, cx + 30, cy + 30], fill=(120, 235, 255, 255))
d.ellipse([cx - 18, cy - 18, cx + 18, cy + 18], fill=(220, 250, 255, 255))

for k in range(8):
    ang = k * math.pi / 4
    x1, y1 = cx + 36 * math.cos(ang), cy + 36 * math.sin(ang)
    x2, y2 = cx + 66 * math.cos(ang), cy + 66 * math.sin(ang)
    d.line([x1, y1, x2, y2], fill=(0, 212, 255, 200), width=7)

img.save("jarvis.ico", sizes=[(256, 256), (64, 64), (48, 48), (32, 32), (16, 16)])
print("icon OK")
