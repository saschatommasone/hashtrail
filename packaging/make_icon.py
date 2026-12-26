"""Turns icon.svg into hashtrail.icns, the format that macOS wants for the icon of an app.

Only needed after a change of icon.svg:  .venv/bin/python packaging/make_icon.py
"""

from pathlib import Path

from PyQt6.QtCore import QBuffer, QIODevice, Qt
from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtSvg import QSvgRenderer

HERE = Path(__file__).parent

# An .icns file holds the same picture in several sizes, each as a PNG with a name of four letters.
# "@2x" are those for sharp displays, e.g. 32 pixels where 16 points are shown.
PIXELS_BY_NAME = {
    b"icp4": 16,
    b"icp5": 32,
    b"ic07": 128,
    b"ic08": 256,
    b"ic09": 512,
    b"ic10": 1024,  # 512@2x
    b"ic11": 32,  # 16@2x
    b"ic12": 64,  # 32@2x
    b"ic13": 256,  # 128@2x
    b"ic14": 512,  # 256@2x
}


def draw(renderer: QSvgRenderer, pixels: int) -> bytes:
    """The picture as a PNG with this width and height."""
    image = QImage(pixels, pixels, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    renderer.render(painter)
    painter.end()
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return buffer.data().data()


def with_header(name: bytes, content: bytes) -> bytes:
    """Every part of the file, and the file itself, begins with its name and its length, including these 8 bytes."""
    return name + (len(content) + 8).to_bytes(4, "big") + content


def main() -> None:
    renderer = QSvgRenderer(str(HERE / "icon.svg"))
    pictures = [with_header(name, draw(renderer, pixels)) for name, pixels in PIXELS_BY_NAME.items()]
    (HERE / "hashtrail.icns").write_bytes(with_header(b"icns", b"".join(pictures)))


if __name__ == "__main__":
    main()
