#!/usr/bin/python3
"""Generate a crisp 100x100 RGBA launcher icon for CardputerZero APPLaunch."""

from pathlib import Path
from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent / 'hid-keyboard.png'


def build_icon(size: int = 100) -> Image.Image:
    # Draw in a fixed 400x400 supersampled coordinate system, then downsample cleanly to `size`
    S = 400
    img = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # Outer dark rounded squircle card
    d.rounded_rectangle([16, 16, S - 16, S - 16], radius=76, fill=(18, 24, 36, 255), outline=(56, 72, 102, 255), width=8)

    # Subtle top highlight band
    d.rounded_rectangle([28, 28, S - 28, 128], radius=56, fill=(26, 35, 52, 255))

    # Dual mode badges at top: USB green pill + BLE cyan pill
    d.rounded_rectangle([72, 54, 186, 108], radius=24, fill=(16, 56, 36, 255), outline=(34, 197, 94, 255), width=6)
    d.ellipse([92, 70, 114, 92], fill=(34, 197, 94, 255))
    # Tiny USB bars icon inside green pill
    d.rounded_rectangle([128, 76, 166, 86], radius=4, fill=(210, 250, 224, 255))

    d.rounded_rectangle([214, 54, 328, 108], radius=24, fill=(14, 48, 68, 255), outline=(56, 189, 248, 255), width=6)
    d.ellipse([234, 70, 256, 92], fill=(56, 189, 248, 255))
    # Tiny Bluetooth chevron glyph inside cyan pill
    d.line([(282, 68), (282, 94)], fill=(214, 242, 255, 255), width=6)
    d.line([(282, 68), (298, 76), (272, 88)], fill=(214, 242, 255, 255), width=5)
    d.line([(282, 94), (298, 86), (272, 74)], fill=(214, 242, 255, 255), width=5)

    # Tactile keyboard deck recessed plate
    d.rounded_rectangle([54, 132, S - 54, S - 52], radius=32, fill=(11, 15, 23, 255), outline=(44, 56, 80, 255), width=6)

    # 3 rows of chiclet keycaps
    # Row 1: 6 keys
    row_y = [154, 214, 274]
    key_h = 44

    for col in range(6):
        kx0 = 72 + col * 44
        kx1 = kx0 + 36
        # Highlight key #2 in warm M5Stack orange
        if col == 1:
            fill, out = (245, 158, 11, 255), (255, 212, 128, 255)
        else:
            fill, out = (38, 49, 68, 255), (66, 82, 112, 255)
        d.rounded_rectangle([kx0, row_y[0] + 4, kx1, row_y[0] + key_h + 4], radius=10, fill=(6, 8, 12, 255))
        d.rounded_rectangle([kx0, row_y[0], kx1, row_y[0] + key_h], radius=10, fill=fill, outline=out, width=3)

    # Row 2: 5 keys + Enter key
    for col in range(5):
        kx0 = 72 + col * 44
        kx1 = kx0 + 36
        fill, out = (38, 49, 68, 255), (66, 82, 112, 255)
        d.rounded_rectangle([kx0, row_y[1] + 4, kx1, row_y[1] + key_h + 4], radius=10, fill=(6, 8, 12, 255))
        d.rounded_rectangle([kx0, row_y[1], kx1, row_y[1] + key_h], radius=10, fill=fill, outline=out, width=3)
    # Enter key (cyan accent)
    d.rounded_rectangle([292, row_y[1] + 4, 328, row_y[1] + key_h + 4], radius=10, fill=(6, 8, 12, 255))
    d.rounded_rectangle([292, row_y[1], 328, row_y[1] + key_h], radius=10, fill=(56, 189, 248, 255), outline=(165, 232, 255, 255), width=3)

    # Row 3: Left mod, Spacebar, Right mod
    d.rounded_rectangle([72, row_y[2] + 4, 126, row_y[2] + key_h + 4], radius=10, fill=(6, 8, 12, 255))
    d.rounded_rectangle([72, row_y[2], 126, row_y[2] + key_h], radius=10, fill=(38, 49, 68, 255), outline=(66, 82, 112, 255), width=3)

    d.rounded_rectangle([136, row_y[2] + 4, 264, row_y[2] + key_h + 4], radius=10, fill=(6, 8, 12, 255))
    d.rounded_rectangle([136, row_y[2], 264, row_y[2] + key_h], radius=10, fill=(50, 64, 88, 255), outline=(92, 112, 146, 255), width=3)

    d.rounded_rectangle([274, row_y[2] + 4, 328, row_y[2] + key_h + 4], radius=10, fill=(6, 8, 12, 255))
    d.rounded_rectangle([274, row_y[2], 328, row_y[2] + key_h], radius=10, fill=(38, 49, 68, 255), outline=(66, 82, 112, 255), width=3)

    return img.resize((size, size), Image.Resampling.LANCZOS)


if __name__ == '__main__':
    icon = build_icon(100)
    icon.save(OUT)
    print(f'Saved {OUT} ({icon.size}, {icon.mode})')
