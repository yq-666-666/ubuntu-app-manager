"""存储空间页面的矢量图表控件（Cairo + PangoCairo，自适应明暗主题）。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, Gtk, Pango, PangoCairo

from update_view import size_text


# 与应用管家蓝紫主题协调的配色表 (R, G, B 0..1)
RING_COLORS_LIGHT = {
    "home": (0.34, 0.31, 0.85),     # #574fd9 主目录其余
    "safe": (0.09, 0.65, 0.49),     # #17a67d 可放心清理
    "review": (0.89, 0.56, 0.14),   # #e38f24 建议核对
    "system": (0.32, 0.56, 0.88),   # #528fe0 系统与其他
    "track": (0.90, 0.91, 0.95),    # #e5e8f2 可用空间轨道
}
RING_COLORS_DARK = {
    "home": (0.54, 0.51, 0.98),
    "safe": (0.28, 0.82, 0.64),
    "review": (0.95, 0.69, 0.31),
    "system": (0.44, 0.68, 0.96),
    "track": (0.22, 0.23, 0.30),
}

# 空间分布矩形图配色（柔和且有区分度，确保白字/深字对比清晰）
TREEMAP_LIGHT = (
    ("#5752d6", (0.34, 0.32, 0.84)),
    ("#169b78", (0.09, 0.61, 0.47)),
    ("#3b7ddd", (0.23, 0.49, 0.87)),
    ("#d9822b", (0.85, 0.51, 0.17)),
    ("#8c54d0", (0.55, 0.33, 0.82)),
    ("#cf5478", (0.81, 0.33, 0.47)),
    ("#2d93a8", (0.18, 0.58, 0.66)),
    ("#638838", (0.39, 0.53, 0.22)),
    ("#747d96", (0.45, 0.49, 0.59)),
)
TREEMAP_DARK = (
    ("#6660e0", (0.40, 0.38, 0.88)),
    ("#1f8f72", (0.12, 0.56, 0.45)),
    ("#3c73c7", (0.24, 0.45, 0.78)),
    ("#c47829", (0.77, 0.47, 0.16)),
    ("#8253bf", (0.51, 0.33, 0.75)),
    ("#b84b6b", (0.72, 0.29, 0.42)),
    ("#2b8294", (0.17, 0.51, 0.58)),
    ("#597a36", (0.35, 0.48, 0.21)),
    ("#585f75", (0.35, 0.37, 0.46)),
)


def _is_dark(widget: Gtk.Widget) -> bool:
    root = widget.get_root()
    return bool(root and root.has_css_class("night"))


def _rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float):
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def treemap_dot_css_index(index: int) -> int:
    return index % len(TREEMAP_LIGHT)


class DiskRingChart(Gtk.DrawingArea):
    """多段环形磁盘占比图，中心展示已用百分比。"""

    def __init__(self):
        super().__init__()
        self.set_content_width(126)
        self.set_content_height(126)
        self.set_valign(Gtk.Align.CENTER)
        self.set_halign(Gtk.Align.CENTER)
        self._percent = 0.0
        self._segments: list[tuple[str, float]] = []
        self._empty = True
        self.set_draw_func(self._draw)

    def set_data(self, percent: float, segments: list[tuple[str, float]]):
        """segments: [(color_key, fraction_of_total_disk), ...]"""
        self._percent = max(0.0, min(100.0, percent))
        self._segments = [(k, max(0.0, f)) for k, f in segments if f > 0]
        self._empty = False
        self.queue_draw()

    def set_loading(self):
        self._empty = True
        self._segments = []
        self.queue_draw()

    def _draw(self, _area, cr: cairo.Context, width: int, height: int):
        dark = _is_dark(self)
        palette = RING_COLORS_DARK if dark else RING_COLORS_LIGHT
        cx, cy = width / 2.0, height / 2.0
        thickness = 11.5
        radius = min(width, height) / 2.0 - thickness / 2.0 - 4.0

        # 底层圆环轨道
        cr.set_line_width(thickness)
        cr.set_source_rgb(*palette["track"])
        cr.arc(cx, cy, radius, 0, math.tau)
        cr.stroke()

        # 多段占比圆弧（从 12 点钟方向顺时针绘制）
        if not self._empty and self._segments:
            cr.set_line_cap(cairo.LINE_CAP_BUTT)
            start = -math.pi / 2.0
            total_frac = min(1.0, sum(f for _, f in self._segments))
            gap = 0.025 if len(self._segments) > 1 else 0.0
            for idx, (key, frac) in enumerate(self._segments):
                span = frac * math.tau
                if span <= 0.015:
                    continue
                seg_start = start + (gap / 2.0 if gap else 0.0)
                seg_end = start + span - (gap / 2.0 if gap else 0.0)
                if seg_end <= seg_start:
                    seg_end = start + span
                cr.set_source_rgb(*palette.get(key, palette["home"]))
                cr.arc(cx, cy, radius, seg_start, seg_end)
                cr.stroke()
                start += span
            # 如果整体未满 100%，在首尾给圆角质感
            if total_frac < 0.995:
                pass

        # 中心数字与副标题（PangoCairo 确保中文与字体清晰）
        pango_ctx = self.get_pango_context()
        layout = Pango.Layout.new(pango_ctx)
        if self._empty:
            main_text = "—"
            sub_text = "待扫描"
            main_rgb = (0.68, 0.72, 0.80) if dark else (0.38, 0.42, 0.50)
        else:
            main_text = f"{self._percent:.0f}%"
            sub_text = "已用空间"
            if self._percent >= 90:
                main_rgb = (0.98, 0.49, 0.56) if dark else (0.76, 0.19, 0.26)
            elif self._percent >= 80:
                main_rgb = (0.97, 0.73, 0.38) if dark else (0.76, 0.44, 0.05)
            else:
                main_rgb = (0.94, 0.95, 0.98) if dark else (0.11, 0.14, 0.22)

        desc = Pango.FontDescription.from_string("Sans Bold 19")
        layout.set_font_description(desc)
        layout.set_text(main_text, -1)
        mw, mh = layout.get_pixel_size()
        cr.set_source_rgb(*main_rgb)
        cr.move_to(cx - mw / 2.0, cy - mh / 2.0 - 7.0)
        PangoCairo.show_layout(cr, layout)

        sub_layout = Pango.Layout.new(pango_ctx)
        sub_layout.set_font_description(Pango.FontDescription.from_string("Sans 9"))
        sub_layout.set_text(sub_text, -1)
        sw, sh = sub_layout.get_pixel_size()
        cr.set_source_rgb(*(0.68, 0.72, 0.81) if dark else (0.40, 0.44, 0.52))
        cr.move_to(cx - sw / 2.0, cy + mh / 2.0 - 7.0)
        PangoCairo.show_layout(cr, sub_layout)


@dataclass(frozen=True)
class TreemapItem:
    label: str
    size: int
    color_index: int
    payload: object | None = None
    clickable: bool = False


@dataclass(frozen=True)
class _RectBlock:
    item: TreemapItem
    x: float
    y: float
    w: float
    h: float


def _split_treemap(items: list[TreemapItem], x: float, y: float, w: float, h: float) -> list[_RectBlock]:
    """简洁平衡的二分矩形树图布局，避免极窄细条。"""
    if not items or w <= 1 or h <= 1:
        return []
    if len(items) == 1:
        return [_RectBlock(items[0], x, y, w, h)]
    total = sum(i.size for i in items)
    if total <= 0:
        return []

    # 寻找最接近一半面积的切分点
    acc = 0
    split = 1
    half = total / 2.0
    for idx, item in enumerate(items[:-1], start=1):
        acc += item.size
        split = idx
        if acc >= half:
            break
    left_items = items[:split]
    right_items = items[split:]
    left_ratio = sum(i.size for i in left_items) / total

    if w >= h:
        lw = w * left_ratio
        return _split_treemap(left_items, x, y, lw, h) + _split_treemap(right_items, x + lw, y, w - lw, h)
    lh = h * left_ratio
    return _split_treemap(left_items, x, y, w, lh) + _split_treemap(right_items, x, y + lh, w, h - lh)


class TreemapChart(Gtk.DrawingArea):
    """空间分布交互式矩形热力块：直观看出大头在哪，点击直接下钻。"""

    def __init__(self, on_activate):
        super().__init__()
        self._on_activate = on_activate
        self._items: list[TreemapItem] = []
        self._total = 0
        self._blocks: list[_RectBlock] = []
        self._hover_idx: int = -1
        self.set_content_height(124)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

        click = Gtk.GestureClick(button=1)
        click.connect("released", self._on_click)
        self.add_controller(click)

    def set_items(self, items: list[TreemapItem], total_size: int):
        self._items = [i for i in items if i.size > 0]
        self._total = max(total_size, sum(i.size for i in self._items))
        self._hover_idx = -1
        self.set_tooltip_text(None)
        self.queue_draw()

    def _hit_test(self, x: float, y: float) -> int:
        for idx, blk in enumerate(self._blocks):
            if blk.x <= x <= blk.x + blk.w and blk.y <= y <= blk.y + blk.h:
                return idx
        return -1

    def _on_motion(self, _ctrl, x: float, y: float):
        idx = self._hit_test(x, y)
        if idx != self._hover_idx:
            self._hover_idx = idx
            if idx >= 0:
                blk = self._blocks[idx]
                pct = (blk.item.size / self._total * 100.0) if self._total > 0 else 0.0
                hint = "\n点击进入该目录" if blk.item.clickable else ""
                self.set_tooltip_text(f"{blk.item.label}  ·  {size_text(blk.item.size)} ({pct:.1f}%){hint}")
                self.set_cursor(Gdk.Cursor.new_from_name("pointer") if blk.item.clickable else None)
            else:
                self.set_tooltip_text(None)
                self.set_cursor(None)
            self.queue_draw()

    def _on_leave(self, *_):
        if self._hover_idx != -1:
            self._hover_idx = -1
            self.set_tooltip_text(None)
            self.set_cursor(None)
            self.queue_draw()

    def _on_click(self, _gesture, _n_press, x: float, y: float):
        idx = self._hit_test(x, y)
        if idx >= 0:
            item = self._blocks[idx].item
            if item.clickable and item.payload is not None:
                self._on_activate(item.payload)

    def _draw(self, _area, cr: cairo.Context, width: int, height: int):
        dark = _is_dark(self)
        palette = TREEMAP_DARK if dark else TREEMAP_LIGHT
        self._blocks = _split_treemap(self._items, 0.0, 0.0, float(width), float(height))
        if not self._blocks:
            return
        gap = 4.0
        pango_ctx = self.get_pango_context()
        name_font = Pango.FontDescription.from_string("Sans Bold 10")
        size_font = Pango.FontDescription.from_string("Sans 9")

        for idx, blk in enumerate(self._blocks):
            bx = blk.x + gap / 2.0
            by = blk.y + gap / 2.0
            bw = max(0.0, blk.w - gap)
            bh = max(0.0, blk.h - gap)
            if bw < 2 or bh < 2:
                continue

            _, (r, g, b) = palette[blk.item.color_index % len(palette)]
            if idx == self._hover_idx:
                r = min(1.0, r * 1.11 + 0.03)
                g = min(1.0, g * 1.11 + 0.03)
                b = min(1.0, b * 1.11 + 0.03)

            _rounded_rect(cr, bx, by, bw, bh, 9.0)
            cr.set_source_rgb(r, g, b)
            cr.fill()

            # 仅在面积足够的块内绘制标题与大小，避免拥挤溢出
            if bw >= 62 and bh >= 32:
                cr.save()
                _rounded_rect(cr, bx, by, bw, bh, 9.0)
                cr.clip()

                pad_x = 10.0
                pad_y = 8.0
                avail_w = max(10, int(bw - pad_x * 2))

                n_layout = Pango.Layout.new(pango_ctx)
                n_layout.set_font_description(name_font)
                n_layout.set_width(avail_w * Pango.SCALE)
                n_layout.set_ellipsize(Pango.EllipsizeMode.END)
                n_layout.set_text(blk.item.label, -1)
                _, nh = n_layout.get_pixel_size()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.96)
                cr.move_to(bx + pad_x, by + pad_y)
                PangoCairo.show_layout(cr, n_layout)

                if bh >= 48:
                    s_layout = Pango.Layout.new(pango_ctx)
                    s_layout.set_font_description(size_font)
                    s_layout.set_width(avail_w * Pango.SCALE)
                    s_layout.set_ellipsize(Pango.EllipsizeMode.END)
                    s_layout.set_text(size_text(blk.item.size), -1)
                    cr.set_source_rgba(1.0, 1.0, 1.0, 0.80)
                    cr.move_to(bx + pad_x, by + pad_y + nh + 2.0)
                    PangoCairo.show_layout(cr, s_layout)

                cr.restore()


class SplitUsageBar(Gtk.DrawingArea):
    """按应用视图使用的双色迷你构成条（数据与配置 vs 可清缓存）。"""

    def __init__(self, data_size: int, cache_size: int, *, width: int = 168):
        super().__init__()
        self._data = max(0, data_size)
        self._cache = max(0, cache_size)
        self.set_content_width(width)
        self.set_content_height(6)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._draw)

    def _draw(self, _area, cr: cairo.Context, width: int, height: int):
        dark = _is_dark(self)
        palette = RING_COLORS_DARK if dark else RING_COLORS_LIGHT
        total = self._data + self._cache
        _rounded_rect(cr, 0, 0, width, height, height / 2.0)
        cr.set_source_rgb(*palette["track"])
        cr.fill()
        if total <= 0:
            return
        cr.save()
        _rounded_rect(cr, 0, 0, width, height, height / 2.0)
        cr.clip()
        if self._cache > 0 and self._data > 0:
            cache_w = min(float(width), max(4.0, width * (self._cache / total)))
            data_w = max(0.0, width - cache_w)
        elif self._cache > 0:
            data_w = 0.0
            cache_w = float(width)
        else:
            data_w = float(width)
            cache_w = 0.0
        if data_w > 0:
            cr.set_source_rgb(*palette["home"])
            cr.rectangle(0, 0, data_w, height)
            cr.fill()
        if cache_w > 0:
            cr.set_source_rgb(*palette["safe"])
            cr.rectangle(data_w, 0, cache_w, height)
            cr.fill()
        cr.restore()
