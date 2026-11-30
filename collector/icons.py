"""生成「加到主屏」用的图标，纯标准库，不引入 Pillow。

为什么要这一步：手机上「能用」和「会天天用」的差别，往往就是有没有一个
桌面图标可以一点就开。iOS 的 apple-touch-icon 只认 PNG（不认 SVG），
而为了一个图标在 Actions 里装 Pillow 不划算——所以这里直接写 PNG 字节流。

渲染用解析式抗锯齿（按到线段/圆角矩形的精确距离算覆盖率），
不需要超采样，512×512 一次约 1 秒，之后命中缓存直接跳过。
"""
from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

BG = (217, 72, 15)          # 与看板的「涨」色一致，中式配色里的红
FG = (255, 255, 255)

# 折线（走势）的归一化坐标，画在安全区内，做 maskable 也不会被裁掉
POINTS = [(0.18, 0.70), (0.35, 0.52), (0.49, 0.62), (0.68, 0.33), (0.84, 0.44)]
STROKE = 0.058              # 线宽（相对边长）
RADIUS = 0.22               # 圆角半径（相对边长）


def _png(width: int, height: int, rows: list[bytes]) -> bytes:
    """最小 PNG 编码器：8 位 RGBA、无滤波。"""
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _seg_dist(px, py, ax, ay, bx, by) -> float:
    """点到线段的距离（解析解）。"""
    dx, dy = bx - ax, by - ay
    den = dx * dx + dy * dy
    t = 0.0 if den == 0 else ((px - ax) * dx + (py - ay) * dy) / den
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _rounded_rect_sdf(x, y, half, r) -> float:
    """圆角矩形的有符号距离：负数在内部。中心在 (0,0)。"""
    qx, qy = abs(x) - (half - r), abs(y) - (half - r)
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    inside = min(max(qx, qy), 0.0)
    return outside + inside - r


def render(size: int) -> bytes:
    half = size / 2.0
    r = RADIUS * size
    w = STROKE * size / 2.0
    pts = [(x * size, y * size) for x, y in POINTS]

    rows = []
    for y in range(size):
        row = bytearray()
        py = y + 0.5
        for x in range(size):
            px = x + 0.5
            # 背景覆盖率：距离边界 0.5px 内做线性过渡
            sdf = _rounded_rect_sdf(px - half, py - half, half, r)
            bg_cov = max(0.0, min(1.0, 0.5 - sdf))
            if bg_cov <= 0.0:
                row += b"\x00\x00\x00\x00"
                continue

            d = min(_seg_dist(px, py, *a, *b) for a, b in zip(pts, pts[1:]))
            fg_cov = max(0.0, min(1.0, w + 0.5 - d))
            if fg_cov > 0:
                rgb = tuple(int(round(b * (1 - fg_cov) + f * fg_cov))
                            for b, f in zip(BG, FG))
            else:
                rgb = BG
            alpha = int(round(bg_cov * 255))
            row += bytes(rgb) + bytes([alpha])
        rows.append(bytes(row))
    return _png(size, size, rows)


def write(out_dir, sizes=(180, 192, 512), force: bool = False) -> dict[str, Path]:
    """写图标文件；已存在就跳过（一次生成，之后每次跑 Actions 都不重算）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    made = {}
    for s in sizes:
        path = out_dir / f"icon-{s}.png"
        if force or not path.exists() or path.stat().st_size < 100:
            path.write_bytes(render(s))
        made[str(s)] = path
    return made


# 关于 maskable：只有把图案缩进到直径 80% 的安全圆内才能声明，
# 我们这张图是满幅圆角方块，声明 maskable 会被安卓裁掉四角。
# 所以三档一律 purpose=any，宁可不出自适应图标，也不出一个被裁坏的。
MANIFEST = """{
  "name": "CS 饰品监控",
  "short_name": "饰品监控",
  "description": "个人自用的 CS 饰品价格与预警看板",
  "start_url": "./index.html",
  "scope": "./",
  "display": "standalone",
  "orientation": "portrait",
  "background_color": "#f6f7f9",
  "theme_color": "#d9480f",
  "icons": [
    {"src": "icon-180.png", "sizes": "180x180", "type": "image/png", "purpose": "any"},
    {"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
    {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}
  ]
}
"""


def write_manifest(out_dir) -> Path:
    # 用 .json 而不是 .webmanifest：GitHub Pages 对 .webmanifest 的
    # Content-Type 处理不稳，Chrome 遇到非 application/json 会拒绝解析，
    # 表现是「加到主屏」没图标。.json 在所有静态托管上都是 application/json。
    path = Path(out_dir) / "manifest.json"
    path.write_text(MANIFEST, encoding="utf-8")
    return path
