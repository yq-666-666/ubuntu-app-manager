"""应用列表和更新页共享的 GTK 控件。"""
from __future__ import annotations

import os
from collections import OrderedDict
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

HERE = Path(__file__).resolve().parent
ICON = "ubuntu-app-manager"
_ICON_CACHE_MAX = 256
_ICON_CACHE: OrderedDict[tuple[str, int, int], Gdk.Texture | None] = OrderedDict()
_THEME_WATCHED: set[int] = set()


def box(spacing=0, *, vertical=False, css=None):
    widget = Gtk.Box(spacing=spacing, orientation=(
        Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL
    ))
    if css:
        widget.add_css_class(css)
    return widget


def label(text="", css=None, *, expand=False, truncate=False, align=0):
    widget = Gtk.Label(label=text, xalign=align, hexpand=expand)
    if css:
        widget.add_css_class(css)
    if truncate:
        widget.set_ellipsize(Pango.EllipsizeMode.END)
        widget.set_width_chars(1)
    return widget


def accessible(widget, text):
    widget.update_property([Gtk.AccessibleProperty.LABEL], [text])
    widget.set_tooltip_text(text)


def symbol(name: str, size=16):
    if name == "sidebar-hide" and not Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).has_icon("sidebar-hide-symbolic"):
        name = "sidebar-show"
    widget = Gtk.Image.new_from_icon_name(name + "-symbolic")
    widget.set_pixel_size(size)
    return widget


def _display_scale() -> int:
    display = Gdk.Display.get_default()
    if display is None:
        return 1
    monitors = display.get_monitors()
    scale = 1
    for idx in range(monitors.get_n_items()):
        monitor = monitors.get_item(idx)
        if monitor is not None:
            scale = max(scale, monitor.get_scale_factor())
    return max(1, min(scale, 2))


def _clear_icon_cache(*_):
    _ICON_CACHE.clear()


def _icon_theme():
    display = Gdk.Display.get_default()
    theme = Gtk.IconTheme.get_for_display(display)
    key = hash(theme)
    if key not in _THEME_WATCHED:
        _THEME_WATCHED.add(key)
        theme.connect("changed", _clear_icon_cache)
    return theme


def _scaled_texture(path: str, pixels: int) -> Gdk.Texture | None:
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        return None
    key = (path, pixels, mtime)
    if key in _ICON_CACHE:
        _ICON_CACHE.move_to_end(key)
        return _ICON_CACHE[key]
    try:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, pixels, pixels, True)
        texture = Gdk.Texture.new_for_pixbuf(pixbuf)
    except (GLib.Error, OSError):
        texture = None
    _ICON_CACHE[key] = texture
    if len(_ICON_CACHE) > _ICON_CACHE_MAX:
        _ICON_CACHE.popitem(last=False)
    return texture


def image_for(name: str, pixels: int):
    name = name or "application-x-executable"
    if name == ICON:
        name = str(HERE / (ICON + ".svg"))
    is_abs = os.path.isabs(name)
    scale = _display_scale()
    target = pixels * scale
    image = None
    if is_abs:
        if os.path.isfile(name):
            texture = _scaled_texture(name, target)
            if texture is not None:
                image = Gtk.Image.new_from_paintable(texture)
            else:
                image = Gtk.Image.new_from_gicon(Gio.FileIcon.new(Gio.File.new_for_path(name)))
    else:
        theme = _icon_theme()
        # has_icon 会忽略部分 /usr/share/pixmaps 下的程序图标。
        found = theme.lookup_icon(name, None, pixels, scale, Gtk.TextDirection.LTR, Gtk.IconLookupFlags(0))
        icon_name = found.get_icon_name()
        if icon_name != "image-missing":
            if found.is_symbolic() or name.endswith("-symbolic"):
                image = Gtk.Image.new_from_icon_name(icon_name or name)
            else:
                file = found.get_file()
                path = file.get_path() if file else None
                texture = _scaled_texture(path, target) if path and os.path.isfile(path) else None
                if texture is not None:
                    image = Gtk.Image.new_from_paintable(texture)
                else:
                    image = Gtk.Image.new_from_gicon(Gio.ThemedIcon.new(name))
    if image is None:
        image = symbol("application-x-executable", pixels)
    image.set_pixel_size(pixels)
    if is_abs and Path(name).name != ICON + ".svg":
        image.add_css_class("file-icon")
    return image


def app_icon(entry, pixels):
    if not entry.cli:
        return image_for(entry.icon, pixels)
    image = symbol("utilities-terminal", round(pixels * .57))
    image.set_size_request(pixels, pixels)
    image.set_halign(Gtk.Align.CENTER)
    image.set_valign(Gtk.Align.CENTER)
    image.add_css_class("cli-icon")
    if entry.cli.target:
        image.add_css_class("npm")
    elif entry.cli.update_command:
        image.add_css_class("self-updater")
    return image


def action_button(text, func, css="quiet", *, icon=None, tooltip=None):
    button = Gtk.Button(valign=Gtk.Align.CENTER)
    if text and icon:
        content = box(7)
        content.append(symbol(icon))
        content.append(label(text))
        content.set_halign(Gtk.Align.CENTER)
        button.set_child(content)
    elif icon:
        button.set_child(symbol(icon, 17))
    else:
        button.set_label(text)
    if css:
        button.add_css_class(css)
    if tooltip:
        accessible(button, tooltip)
    button.connect("clicked", lambda *_: func())
    return button


class WindowMenus:
    """在管家窗口内部显示菜单，避免 X11 下 Gtk.Popover 自动收起时独占键鼠。"""

    def __init__(self, window, overlay):
        self.window = window
        self.overlay = overlay
        self.current = self.anchor = None
        self._blur_timeout = 0
        overlay.connect("get-child-position", self._position)
        # 只观察点击，让菜单外的按钮也能在第一次点击时响应。
        press = Gtk.GestureClick(button=0)
        press.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        press.connect("pressed", self._press)
        window.add_controller(press)
        window.connect("notify::focus-widget", lambda *_: self._dismiss_outside(window.get_focus()))
        window.connect("notify::is-active", self._active_changed)

    def _active_changed(self, window, *_):
        self._cancel_blur()
        if self.current and not window.is_active():
            # 截图快捷键可能只会让窗口短暂失焦。
            self._blur_timeout = GLib.timeout_add(150, self._check_focus)

    def _cancel_blur(self):
        if self._blur_timeout:
            GLib.source_remove(self._blur_timeout)
            self._blur_timeout = 0

    def _check_focus(self):
        self._blur_timeout = 0
        if not self.window.is_active():
            self.close()
        return GLib.SOURCE_REMOVE

    def button(self, child, tooltip, items, css="icon-button"):
        button = Gtk.ToggleButton(valign=Gtk.Align.CENTER, has_frame=False, child=child)
        button.add_css_class(css)
        accessible(button, tooltip)
        button.update_property([Gtk.AccessibleProperty.HAS_POPUP], [True])
        # GTK 4.6 用整数表示可选的展开状态。
        button.update_state([Gtk.AccessibleState.EXPANDED], [0])
        button.connect("toggled", self._toggle, items)
        return button

    def _toggle(self, anchor, items):
        anchor.update_state([Gtk.AccessibleState.EXPANDED], [int(anchor.get_active())])
        if not anchor.get_active():
            if anchor == self.anchor:
                self.close()
            return
        self.close()
        menu = box(2, vertical=True, css="manager-menu")
        menu.set_accessible_role(Gtk.AccessibleRole.MENU)
        for item in items():
            if item is None:
                menu.append(Gtk.Separator())
                continue
            text, icon, action = item
            button = Gtk.Button(accessible_role=Gtk.AccessibleRole.MENU_ITEM)
            button.add_css_class("menu-action")
            button.update_property([Gtk.AccessibleProperty.LABEL], [text])
            row = box(10)
            row.append(symbol(icon))
            row.append(label(text, expand=True))
            button.set_child(row)
            if icon == "user-trash":
                button.add_css_class("danger-text")
            button.connect("clicked", self._activate, action)
            menu.append(button)
        self.current, self.anchor = menu, anchor
        self.overlay.add_overlay(menu)
        menu.child_focus(Gtk.DirectionType.TAB_FORWARD)

    def _position(self, overlay, child, allocation):
        if child != self.current:
            return False
        ok, bounds = self.anchor.compute_bounds(overlay)
        if not ok:
            return False
        _, size = child.get_preferred_size()
        width, height = overlay.get_width(), overlay.get_height()
        left, top = bounds.get_x(), bounds.get_y()
        x = left + bounds.get_width() - size.width
        y = top + bounds.get_height() + 5
        if y + size.height > height - 6:
            y = top - size.height - 5
            if y < 6:  # 矮窗口中避开触发按钮，方便再点一次收起。
                x = left - size.width - 5 if left > size.width + 10 else left + bounds.get_width() + 5
                y = top - size.height / 2
        allocation.x = int(max(6, min(x, width - size.width - 6)))
        allocation.y = int(max(6, min(y, height - size.height - 6)))
        allocation.width, allocation.height = size.width, size.height
        return True

    def _activate(self, button, action):
        if self.current and button.is_ancestor(self.current):
            self.close()
            action()

    def _press(self, _gesture, _count, x, y):
        if self.current:
            self._dismiss_outside(self.window.pick(x, y, Gtk.PickFlags.DEFAULT))

    def _dismiss_outside(self, target):
        if self.current and not any(
            target and (target == area or target.is_ancestor(area))
            for area in (self.current, self.anchor)
        ):
            self.close()

    def close(self):
        if not self.current:
            return False
        self._cancel_blur()
        menu, anchor = self.current, self.anchor
        self.current = self.anchor = None
        focus = self.window.get_focus()
        if focus and focus.is_ancestor(menu):
            anchor.grab_focus()
        self.overlay.remove_overlay(menu)
        anchor.set_active(False)
        return True
