"""生成 PixivDesk 应用图标（可复现，无外部素材依赖）。

设计：蓝色渐变圆角方形（macOS Big Sur 风格）+ 白色打开的书本 + 下载箭头，
不使用 Pixiv 官方 Logo。用 QPainter 矢量绘制各尺寸 PNG，再经系统 iconutil
合成 assets/pixivdesk.icns。

用法：.venv/bin/python packaging/make_icon.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QBrush,
    QColor,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QApplication  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"

# iconutil 要求的 iconset 尺寸（点尺寸 × 倍率）。
ICONSET_SIZES = [
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
]


def render(size: int) -> QImage:
    """按 1024 基准坐标矢量绘制指定尺寸的图标。"""
    img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    s = size / 1024.0
    p.scale(s, s)
    p.translate(0, 18)  # 视觉重心微调

    # ---- 背景：圆角方形 + 蓝色渐变 ----
    bg = QPainterPath()
    bg.addRoundedRect(QRectF(0, -18, 1024, 1024), 224, 224)
    grad = QLinearGradient(0, 0, 1024, 1024)
    grad.setColorAt(0.0, QColor("#5CB8FF"))
    grad.setColorAt(1.0, QColor("#1565D8"))
    p.fillPath(bg, QBrush(grad))

    # 顶部柔和高光，增加层次。
    highlight = QLinearGradient(0, 0, 0, 520)
    highlight.setColorAt(0.0, QColor(255, 255, 255, 46))
    highlight.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.fillPath(bg, QBrush(highlight))

    # ---- 书本封面（深蓝色衬底，制造厚度） ----
    def page_path(left: bool) -> QPainterPath:
        path = QPainterPath()
        if left:
            path.moveTo(512, 500)
            path.cubicTo(440, 455, 310, 445, 215, 470)
            path.lineTo(215, 720)
            path.cubicTo(310, 695, 440, 705, 512, 750)
            path.closeSubpath()
        else:
            path.moveTo(512, 500)
            path.cubicTo(584, 455, 714, 445, 809, 470)
            path.lineTo(809, 720)
            path.cubicTo(714, 695, 584, 705, 512, 750)
            path.closeSubpath()
        return path

    cover = QPainterPath()
    cover.addPath(page_path(True))
    cover.addPath(page_path(False))
    p.save()
    p.translate(0, 16)
    p.fillPath(cover, QColor("#0B4FB8"))
    p.restore()

    # ---- 白色书页 ----
    pages = QPainterPath()
    pages.addPath(page_path(True))
    pages.addPath(page_path(False))
    p.fillPath(pages, QColor("#FFFFFF"))

    # 书脊与页面文字线。
    pen = QPen(QColor("#C9E2FF"), 7, Qt.SolidLine, Qt.RoundCap)
    p.setPen(pen)
    p.drawLine(QPointF(512, 502), QPointF(512, 748))

    pen = QPen(QColor("#B9D9FF"), 15, Qt.SolidLine, Qt.RoundCap)
    p.setPen(pen)
    for dy in (0, 46, 92):
        p.drawLine(QPointF(268, 552 + dy), QPointF(458, 536 + dy))
        p.drawLine(QPointF(566, 536 + dy), QPointF(756, 552 + dy))

    # ---- 下载箭头（白色，落入书脊） ----
    white = QColor("#FFFFFF")
    shaft = QPainterPath()
    shaft.addRoundedRect(QRectF(484, 185, 56, 210), 16, 16)
    p.fillPath(shaft, white)

    head = QPolygonF(
        [QPointF(412, 372), QPointF(612, 372), QPointF(512, 490)]
    )
    p.setPen(QPen(white, 20, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(white)
    p.drawPolygon(head)

    p.end()
    return img


def main() -> int:
    QApplication([])  # offscreen 平台，仅用于字体/绘图子系统初始化
    ASSETS.mkdir(parents=True, exist_ok=True)

    render(1024).save(str(ASSETS / "icon_1024.png"))

    with tempfile.TemporaryDirectory(prefix="pixivdesk-iconset-") as tmp:
        iconset = Path(tmp) / "pixivdesk.iconset"
        iconset.mkdir()
        for name, px in ICONSET_SIZES:
            render(px).save(str(iconset / name))
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(ASSETS / "pixivdesk.icns")],
            check=True,
        )
    print(f"图标已生成：{ASSETS / 'pixivdesk.icns'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
