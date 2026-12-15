"""Draw the app icon (an LTO cartridge) and write tapegui/assets/tapegui.ico + .png.

Run from the repo root:  uv run python tools/make_icon.py
The .ico holds PNG images at every size Windows asks for (Vista and later read those).
Small sizes are drawn with less detail so they stay crisp.
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPen

SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
OUT = Path(__file__).resolve().parent.parent / "tapegui" / "assets"


def draw(size: int) -> QImage:
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 256, size / 256)          # design on a 256 grid
    small = size <= 24

    # cartridge shell
    body = QRectF(14, 30, 228, 204)
    grad = QLinearGradient(0, 30, 0, 234)
    grad.setColorAt(0, QColor("#3a4658"))
    grad.setColorAt(1, QColor("#1c2330"))
    p.setPen(QPen(QColor("#10151d"), 6 if not small else 10))
    p.setBrush(grad)
    p.drawRoundedRect(body, 26, 26)

    # write-protect / door notch, bottom right
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#5b8def"))
    p.drawRoundedRect(QRectF(176, 196, 46, 22), 6, 6)

    # label
    label = QRectF(38, 50, 180, 70)
    p.setBrush(QColor("#f4f6fa"))
    p.drawRoundedRect(label, 10, 10)
    if not small:
        p.setBrush(QColor("#1c2330"))
        bars = [3, 1, 2, 1, 3, 2, 1, 1, 3, 1, 2, 3, 1, 2, 1, 3, 2, 1, 2]
        x = 52.0
        for i, w in enumerate(bars):
            if i % 2 == 0:
                p.drawRect(QRectF(x, 62, w * 3.2, 46))
            x += w * 3.2 + 1.6
            if x > 204:
                break
    else:
        p.setBrush(QColor("#1c2330"))
        p.drawRect(QRectF(60, 74, 136, 22))

    # reel window with tape pack
    p.setBrush(QColor("#0d1117"))
    p.drawEllipse(QRectF(80, 130, 96, 96))
    p.setBrush(QColor("#6b4a2b"))                 # brown oxide tape pack
    p.drawEllipse(QRectF(88, 138, 80, 80))
    p.setBrush(QColor("#c9ced8"))                 # hub
    p.drawEllipse(QRectF(112, 162, 32, 32))
    if not small:
        p.setBrush(QColor("#0d1117"))
        p.drawEllipse(QRectF(123, 173, 10, 10))
    p.end()
    return img


def png_bytes(img: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    return bytes(ba)


def write_ico(path: Path, images: dict[int, bytes]) -> None:
    head = struct.pack("<HHH", 0, 1, len(images))
    entries, blobs = b"", b""
    offset = 6 + 16 * len(images)
    for size, data in sorted(images.items()):
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset + len(blobs))
        blobs += data
    path.write_bytes(head + entries + blobs)


def main() -> int:
    QGuiApplication.instance() or QGuiApplication(sys.argv)
    OUT.mkdir(parents=True, exist_ok=True)
    images = {s: png_bytes(draw(s)) for s in SIZES}
    write_ico(OUT / "tapegui.ico", images)
    (OUT / "tapegui.png").write_bytes(images[256])
    print(f"wrote {OUT / 'tapegui.ico'} and tapegui.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
