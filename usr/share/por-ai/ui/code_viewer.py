"""
Janela de código completo do POR.ai.

Blocos de código grandes aparecem recolhidos na bolha (ver ui/markup.py):
desenhar centenas de KB num ``Gtk.Label`` com quebra de linha travava a
interface. O link "Ver código completo" abre esta janela, onde o código vai
num ``GtkSource.View`` (com realce de sintaxe e números de linha) — o
``GtkTextView`` só faz o layout das linhas visíveis, então o tamanho do
texto quase não pesa. Sem o GtkSourceView instalado, usa um ``Gtk.TextView``
comum.

Botões: copiar tudo e salvar como arquivo.
"""

from __future__ import annotations

import logging
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

try:
    gi.require_version("GtkSource", "5")
    from gi.repository import GtkSource
except (ValueError, ImportError):
    GtkSource = None

from core import file_gen
from core.i18n import _, ngettext

logger = logging.getLogger(__name__)

# Acima disto (caracteres numa linha) liga a quebra de linha: sem ela, um
# JavaScript minificado viraria uma linha só com quilômetros de rolagem.
_WRAP_IF_LINE_LONGER_THAN = 400


class CodeViewerWindow(Adw.Window):
    def __init__(self, parent: Optional[Gtk.Window], code: str, language: str = "") -> None:
        super().__init__()
        self._code = code
        self._language = (language or "").lower()
        if parent is not None:
            self.set_transient_for(parent)
        self.set_default_size(860, 640)
        self.set_title(_("Código"))

        lines = code.count("\n") + 1
        subtitle = ngettext("{n} linha", "{n} linhas", lines).format(
            n=f"{lines:,}".replace(",", ".")
        )
        if self._language:
            subtitle = f"{self._language} · {subtitle}"

        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title=_("Código completo"), subtitle=subtitle))

        copy_button = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        copy_button.set_tooltip_text(_("Copiar código"))
        copy_button.connect("clicked", self._on_copy)
        header.pack_start(copy_button)

        save_button = Gtk.Button.new_from_icon_name("document-save-symbolic")
        save_button.set_tooltip_text(_("Salvar como arquivo…"))
        save_button.connect("clicked", self._on_save)
        header.pack_start(save_button)

        view = self._make_view()
        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_child(view)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(header)
        box.append(scroller)

        self._toasts = Adw.ToastOverlay()
        self._toasts.set_child(box)
        self.set_content(self._toasts)

        # Esc fecha (Ctrl+W já é tratado pelo app para as janelas).
        shortcuts = Gtk.ShortcutController()
        shortcuts.add_shortcut(Gtk.Shortcut.new(
            Gtk.ShortcutTrigger.parse_string("Escape"),
            Gtk.CallbackAction.new(lambda *_a: self.close() or True),
        ))
        self.add_controller(shortcuts)

    # ------------------------------------------------------------------ #
    # Visualização                                                         #
    # ------------------------------------------------------------------ #

    def _extension(self) -> str:
        return file_gen._LANG_EXT.get(self._language, ".txt")  # pylint: disable=protected-access

    def _make_view(self) -> Gtk.TextView:
        long_lines = any(
            len(line) > _WRAP_IF_LINE_LONGER_THAN for line in self._code.split("\n")
        )
        if GtkSource is not None:
            buffer = GtkSource.Buffer()
            language = GtkSource.LanguageManager.get_default().guess_language(
                f"codigo{self._extension()}", None
            )
            if language is not None:
                buffer.set_language(language)
                buffer.set_highlight_syntax(True)
            self._apply_style_scheme(buffer)
            Adw.StyleManager.get_default().connect(
                "notify::dark", lambda *_a: self._apply_style_scheme(buffer)
            )
            view = GtkSource.View.new_with_buffer(buffer)
            view.set_show_line_numbers(True)
            view.set_highlight_current_line(False)
        else:
            buffer = Gtk.TextBuffer()
            view = Gtk.TextView.new_with_buffer(buffer)
        buffer.set_text(self._code)
        # O cursor ficaria no fim; no começo é onde a leitura começa.
        buffer.place_cursor(buffer.get_start_iter())
        view.set_editable(False)
        view.set_monospace(True)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR if long_lines else Gtk.WrapMode.NONE)
        for setter in (view.set_top_margin, view.set_bottom_margin):
            setter(8)
        view.set_left_margin(8)
        view.set_right_margin(8)
        return view

    @staticmethod
    def _apply_style_scheme(buffer) -> None:
        dark = Adw.StyleManager.get_default().get_dark()
        manager = GtkSource.StyleSchemeManager.get_default()
        names = ("Adwaita-dark", "oblivion") if dark else ("Adwaita", "classic")
        for name in names:
            scheme = manager.get_scheme(name)
            if scheme is not None:
                buffer.set_style_scheme(scheme)
                return

    # ------------------------------------------------------------------ #
    # Ações                                                                #
    # ------------------------------------------------------------------ #

    def _toast(self, message: str) -> None:
        self._toasts.add_toast(Adw.Toast.new(message))

    def _on_copy(self, _button) -> None:
        display = self.get_display() or Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(self._code)
            self._toast(_("Código copiado."))

    def _on_save(self, _button) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Salvar código"))
        dialog.set_initial_name(f"codigo{self._extension()}")
        dialog.save(self, None, self._on_save_chosen)

    def _on_save_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return  # cancelado
        if gfile is None:
            return
        data = self._code if self._code.endswith("\n") else self._code + "\n"
        try:
            gfile.replace_contents(
                data.encode("utf-8"), None, False, Gio.FileCreateFlags.REPLACE_DESTINATION, None
            )
        except GLib.Error as exc:
            logger.warning("Falha ao salvar código: %s", exc.message)
            self._toast(_("Não foi possível salvar: {error}").format(error=exc.message))
            return
        self._toast(_("Salvo em {name}").format(name=gfile.get_basename()))
