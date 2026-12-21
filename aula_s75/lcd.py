"""Convert an image or GIF into S75 Pro screen frames (135x240, RGB565-LE).

Pixel layout matches mui.dll LCDViewList::GetImageRGB565Data: a top-down
135x240 bitmap, row-major from the top-left pixel, each pixel RGB565 stored
little-endian.
"""

from __future__ import annotations

from typing import List, Tuple

from . import protocol as P

FITS = ("cover", "contain", "stretch")


def _place(rgb, fit: str):
    from PIL import Image, ImageOps

    size = (P.LCD_W, P.LCD_H)
    if fit == "cover":  # fill the screen, crop the overflow
        return ImageOps.fit(rgb, size, Image.LANCZOS)
    if fit == "stretch":
        return rgb.resize(size, Image.LANCZOS)
    # "contain": what the Windows app does (mui.dll 0x1003cc30): shrink to fit
    # keeping the aspect ratio, never enlarge, centre on black.
    im = rgb.copy()
    im.thumbnail(size, Image.LANCZOS)
    canvas = Image.new("RGB", size, (0, 0, 0))
    canvas.paste(im, ((size[0] - im.width) // 2, (size[1] - im.height) // 2))
    return canvas


def frame_to_rgb565(rgb) -> bytes:
    """rgb: a 135x240 PIL RGB image -> 64800 bytes."""
    raw = rgb.tobytes()  # R,G,B per pixel, row-major, top row first
    out = bytearray(P.LCD_FRAME_BYTES)
    for i in range(P.LCD_W * P.LCD_H):
        r, g, b = raw[3 * i], raw[3 * i + 1], raw[3 * i + 2]
        v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        out[2 * i] = v & 0xFF
        out[2 * i + 1] = v >> 8
    return bytes(out)


def load_frames(path: str, fit: str = "cover", rotate: int = 0) -> Tuple[List[bytes], List[int]]:
    try:
        from PIL import Image, ImageSequence
    except ImportError as e:
        raise RuntimeError("Pillow is required for screen uploads: pip install pillow") from e
    if fit not in FITS:
        raise ValueError(f"fit must be one of {FITS}")

    frames, delays = [], []
    with Image.open(path) as im:
        for fr in ImageSequence.Iterator(im):
            rgb = fr.convert("RGB")
            if rotate:
                rgb = rgb.rotate(-rotate, expand=True)  # clockwise degrees
            frames.append(frame_to_rgb565(_place(rgb, fit)))
            # GDI+ path in the app: GIF delay (1/100 s) * 10, and 0 -> 10 ms.
            # Pillow already reports milliseconds.
            d = int(fr.info.get("duration", 0) or 0)
            delays.append(d if d > 0 else 10)
            if len(frames) >= P.LCD_MAX_FRAMES:
                break
    if not frames:
        raise ValueError(f"{path}: no frames")
    return frames, delays


def preview(frames: List[bytes], out_path: str) -> None:
    """Decode RGB565 frames back to an image/GIF so the upload can be checked
    on the Mac before sending it."""
    from PIL import Image

    imgs = []
    for f in frames:
        px = bytearray()
        for i in range(0, len(f), 2):
            v = f[i] | f[i + 1] << 8
            px += bytes((((v >> 11) & 0x1F) * 255 // 31, ((v >> 5) & 0x3F) * 255 // 63, (v & 0x1F) * 255 // 31))
        imgs.append(Image.frombytes("RGB", (P.LCD_W, P.LCD_H), bytes(px)))
    if len(imgs) == 1:
        imgs[0].save(out_path)
    else:
        imgs[0].save(out_path, save_all=True, append_images=imgs[1:], loop=0)
