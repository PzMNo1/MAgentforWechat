#!/usr/bin/env python3
"""Crop the top toolbar from a WeChat image/video viewer screenshot using Pillow."""
import sys
from PIL import Image

def main():
    if len(sys.argv) < 3:
        raise SystemExit("usage: image_crop.py <src.png> <dst.png> [top_px]")
    src, dst = sys.argv[1], sys.argv[2]
    top = int(sys.argv[3]) if len(sys.argv) > 3 else 40
    image = Image.open(src)
    width, height = image.size
    box = (0, min(top, max(0, height - 1)), width, height)
    image.crop(box).convert("RGB").save(dst, "JPEG", quality=92)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
