"""生成程序图标 packaging/app.ico。只用标准库，不用装 Pillow。

运行：.venv\\Scripts\\python.exe packaging\\make_icon.py
图案：深蓝圆角底（与界面顶栏同色），上面一块浅色地块，绿色边界。
"""

import struct
import zlib
from pathlib import Path

NAVY = (16, 56, 95)
GREEN = (67, 160, 71)
FILL = (232, 245, 233)
PARCEL = [(0.22, 0.34), (0.60, 0.18), (0.83, 0.55), (0.55, 0.84), (0.17, 0.68)]   # 地块形状（相对坐标）
SIZES = (16, 32, 48, 256)
SUPERSAMPLE = {16: 8, 32: 8, 48: 8, 256: 4}   # 每个像素细分成几乘几个点取样，让边缘平滑；大图取疏一点也够平滑


def _cross(a, b, point):
    return (b[0] - a[0]) * (point[1] - a[1]) - (b[1] - a[1]) * (point[0] - a[0])


def _in_convex(point, polygon):
    return all(_cross(polygon[i], polygon[(i + 1) % len(polygon)], point) >= 0 for i in range(len(polygon)))


def _in_rounded(point, radius):
    """整个图标是圆角方形：point 是 0–1 的相对坐标。"""
    x, y = point
    cx = min(max(x, radius), 1 - radius)
    cy = min(max(y, radius), 1 - radius)
    return (x - cx) ** 2 + (y - cy) ** 2 <= radius ** 2


def _distance_to_edges(point):
    best = 1.0
    for i in range(len(PARCEL)):
        a, b = PARCEL[i], PARCEL[(i + 1) % len(PARCEL)]
        dx, dy = b[0] - a[0], b[1] - a[1]
        t = max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / (dx * dx + dy * dy)))
        best = min(best, ((point[0] - a[0] - t * dx) ** 2 + (point[1] - a[1] - t * dy) ** 2) ** 0.5)
    return best


def _color(point, stroke):
    if not _in_rounded(point, 0.2):
        return (0, 0, 0, 0)
    if _distance_to_edges(point) <= stroke / 2:
        return (*GREEN, 1)
    if _in_convex(point, PARCEL):
        return (*FILL, 1)
    return (*NAVY, 1)


def _render(size):
    """画一张 size×size 的图，返回每行的 RGBA 字节。"""
    stroke = max(0.08, 1.2 / size)    # 小图上边界至少一个多像素宽，看得清
    grid = SUPERSAMPLE[size]
    samples = [(i / grid, j / grid) for j in range(grid) for i in range(grid)]
    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            red = green = blue = alpha = 0
            for ox, oy in samples:
                r, g, b, a = _color(((px + (ox + 0.5) / grid) / size, (py + (oy + 0.5) / grid) / size), stroke)
                red, green, blue, alpha = red + r * a, green + g * a, blue + b * a, alpha + a
            count = len(samples)
            if alpha == 0:
                row += bytes((0, 0, 0, 0))
            else:
                row += bytes((round(red / alpha), round(green / alpha), round(blue / alpha), round(255 * alpha / count)))
        rows.append(bytes(row))
    return rows


def _png(size, rows):
    raw = b"".join(b"\x00" + row for row in rows)     # 每行前面一个字节是 PNG 的过滤方式（0 表示不过滤）

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def _ico(images):
    """images 是 [(边长, PNG 内容)]。Windows Vista 起支持 ICO 里直接放 PNG。"""
    offset = 6 + 16 * len(images)
    entries = b""
    for size, data in images:
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return struct.pack("<HHH", 0, 1, len(images)) + entries + b"".join(data for _, data in images)


if __name__ == "__main__":
    target = Path(__file__).with_name("app.ico")
    target.write_bytes(_ico([(size, _png(size, _render(size))) for size in SIZES]))
    print(f"已生成 {target}（{', '.join(str(size) for size in SIZES)} 像素，{target.stat().st_size} 字节）")
