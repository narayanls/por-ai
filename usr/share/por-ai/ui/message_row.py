"""
Bolha de mensagem do chat.

Mensagens do usuário ficam alinhadas à direita e exibem texto puro.
Mensagens do assistente ficam à esquerda, renderizam Markdown básico
(negrito, itálico, código, títulos) e links clicáveis via Pango markup.
Durante o streaming, o texto é acumulado em texto puro e convertido a
cada chunk — o Label usa set_markup, então a conversão precisa ser
válida a cada atualização.
"""

from __future__ import annotations

import gi
import logging
import os
import re

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from ui.markup import (
    CODE_LINK_SCHEME,
    escape_plain,
    extract_code_blocks,
    extract_file_links,
    md_to_pango,
)
from typing import Dict, List, Optional
from urllib.parse import urlparse
from core.i18n import _, ngettext

logger = logging.getLogger(__name__)


class MessageRow(Gtk.Box):
    def __init__(self, role: str, text: str = "") -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.role = role
        self._text = text          # sempre texto puro (Markdown)
        self._is_assistant = role == "assistant"

        self.set_margin_start(12)
        self.set_margin_end(12)
        self.set_margin_top(4)
        self.set_margin_bottom(4)

        # A bolha vai direto nesta caixa vertical, alinhada pelo halign.
        # NÃO a coloque dentro de uma caixa HORIZONTAL (era assim antes): para
        # alinhar, a caixa horizontal pergunta "qual a largura para esta
        # altura?" ao label com quebra de linha, e o GTK responde com uma
        # busca binária que refaz o layout do Pango do texto inteiro a cada
        # passo. Com respostas longas, abrir a conversa ficava ~5x mais lento
        # e a interface travava por segundos.
        bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        bubble.add_css_class("message-bubble")
        bubble.add_css_class(
            "message-assistant" if self._is_assistant else "message-user"
        )
        bubble.set_hexpand(False)
        bubble.set_halign(
            Gtk.Align.START if self._is_assistant else Gtk.Align.END
        )
        self.append(bubble)

        if self._is_assistant:
            # Cabeçalho da bolha: "Assistente" à esquerda, botão de copiar
            # à direita — fica no topo pra ser fácil de achar em respostas
            # longas (ex.: scripts), sem precisar rolar até o fim.
            header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

            sender = Gtk.Label(label=_("Assistente"))
            sender.add_css_class("caption")
            sender.add_css_class("dim-label")
            sender.set_halign(Gtk.Align.START)
            sender.set_hexpand(True)
            header.append(sender)

            copy_button = Gtk.Button()
            copy_button.set_icon_name("edit-copy-symbolic")
            copy_button.add_css_class("flat")
            copy_button.add_css_class("circular")
            copy_button.set_tooltip_text(_("Copiar resposta"))
            copy_button.set_valign(Gtk.Align.START)
            copy_button.set_halign(Gtk.Align.END)
            copy_button.connect("clicked", self._on_copy)
            header.append(copy_button)
            self._copy_button = copy_button

            bubble.append(header)
        else:
            sender = Gtk.Label(label=_("Você"))
            sender.add_css_class("caption")
            sender.add_css_class("dim-label")
            sender.set_halign(Gtk.Align.START)
            bubble.append(sender)
            self._copy_button = None

        self._label = Gtk.Label()
        self._label.set_wrap(True)
        self._label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._label.set_xalign(0.0)
        self._label.set_halign(Gtk.Align.START)
        self._label.set_max_width_chars(80)

        if self._is_assistant:
            self._label.set_selectable(True)
            self._label.set_focus_on_click(False)
            self._label.set_can_focus(True)
            self._label.set_use_markup(True)
            self._label.connect("activate-link", self._on_link_activated)
            self._set_markup(text)
        else:
            self._label.set_selectable(True)
            self._label.set_text(text)

        bubble.append(self._label)

        # Arquivos gerados na resposta (planilhas, apresentações, imagens,
        # scripts): uma linha por arquivo, com "Abrir" e "Abrir na pasta".
        # O link no texto continua abrindo o arquivo direto; a barra existe
        # para quem quer achar o arquivo no disco (mover, anexar em outro
        # programa, enviar por e-mail). Ver _refresh_file_actions.
        self._file_uris: List[str] = []
        if self._is_assistant:
            self._files_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            self._files_box.add_css_class("message-files")
            self._files_box.set_visible(False)
            bubble.append(self._files_box)
        else:
            self._files_box = None

        # Fontes da pesquisa na web (ver set_sources). Fica num label à
        # parte, separado da resposta por uma linha, para não se misturar
        # ao texto do modelo nem à busca dentro da conversa.
        self._sources: List[Dict[str, str]] = []
        if self._is_assistant:
            self._sources_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            self._sources_box.set_visible(False)
            self._sources_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            self._sources_label = Gtk.Label()
            self._sources_label.set_wrap(True)
            self._sources_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self._sources_label.set_xalign(0.0)
            self._sources_label.set_halign(Gtk.Align.START)
            self._sources_label.set_max_width_chars(80)
            self._sources_label.set_selectable(True)
            self._sources_label.set_focus_on_click(False)
            self._sources_label.add_css_class("caption")
            self._sources_label.connect("activate-link", self._on_link_activated)
            self._sources_box.append(self._sources_label)
            bubble.append(self._sources_box)
        else:
            self._sources_box = None
            self._sources_label = None

        if self._is_assistant:
            self._meta_label = Gtk.Label()
            self._meta_label.add_css_class("caption")
            self._meta_label.add_css_class("dim-label")
            self._meta_label.set_halign(Gtk.Align.START)
            self._meta_label.set_visible(False)
            bubble.append(self._meta_label)
        else:
            self._meta_label = None

        self._refresh_file_actions()

    # ------------------------------------------------------------------ #
    # API pública                                                          #
    # ------------------------------------------------------------------ #

    def set_text(self, text: str) -> None:
        self._text = text
        # Os destaques da busca usam posições do texto antigo; com o texto
        # trocado eles cairiam no lugar errado.
        self.clear_search_highlights()
        if self._is_assistant:
            self._set_markup(text)
            self._refresh_file_actions()
        else:
            self._label.set_text(text)

    def append_text(self, chunk: str) -> None:
        self._text += chunk
        self.clear_search_highlights()
        if self._is_assistant:
            self._set_markup(self._text)
            self._refresh_file_actions()
        else:
            self._label.set_text(self._text)

    def get_text(self) -> str:
        return self._text

    def set_sources(self, sources: List[Dict[str, str]]) -> None:
        """Mostra, abaixo da resposta, a lista numerada de páginas que a
        pesquisa na web consultou — cada uma com link clicável."""
        if self._sources_box is None or self._sources_label is None:
            return
        self._sources = [
            s for s in sources
            if isinstance(s, dict) and isinstance(s.get("url"), str)
        ]
        if not self._sources:
            self._sources_box.set_visible(False)
            return
        lines = ["<b>🌐 " + GLib.markup_escape_text(_("Fontes")) + "</b>"]
        for index, source in enumerate(self._sources, start=1):
            url = source["url"]
            title = (source.get("title") or "").strip() or self._host(url)
            lines.append(
                f'{index}. <a href="{GLib.markup_escape_text(url)}">'
                f"{GLib.markup_escape_text(title)}</a>"
                f' <span alpha="60%">— {GLib.markup_escape_text(self._host(url))}</span>'
            )
        self._sources_label.set_markup("\n".join(lines))
        self._sources_box.set_visible(True)

    @staticmethod
    def _host(url: str) -> str:
        """Domínio da URL sem "www." (ex.: "g1.globo.com")."""
        host = urlparse(url).netloc
        return host[4:] if host.startswith("www.") else host or url

    def _sources_as_markdown(self) -> str:
        if not self._sources:
            return ""
        lines = ["**Fontes:**"]
        for index, source in enumerate(self._sources, start=1):
            title = (source.get("title") or "").strip() or self._host(source["url"])
            lines.append(f"{index}. [{title}]({source['url']})")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # Busca na conversa                                                    #
    # ------------------------------------------------------------------ #

    # Cores dos destaques (Pango usa 16 bits por canal). Texto sempre
    # preto por cima, para ficar legível tanto no tema claro quanto no
    # escuro e também na bolha do usuário (fundo com a cor de destaque).
    _HL_MATCH = (0xF6F6, 0xD3D3, 0x2D2D)    # amarelo: todas as ocorrências
    _HL_CURRENT = (0xFFFF, 0x7878, 0x0000)  # laranja: ocorrência atual

    def get_display_text(self) -> str:
        """Texto como aparece na tela (sem Markdown nem markup) — é nele
        que a busca procura, para que as posições batam com o que o usuário
        vê. ``Gtk.Label.get_text()`` já devolve o texto sem o markup."""
        return self._label.get_text()

    def set_search_highlights(
        self, ranges: List[tuple], current: Optional[int] = None
    ) -> None:
        """Destaca as ocorrências ``ranges`` ([(início, fim), ...] em
        caracteres do texto exibido). ``current`` é o índice, dentro de
        ``ranges``, da ocorrência selecionada agora."""
        if not ranges:
            self.clear_search_highlights()
            return
        # Recomeça de um layout limpo antes de aplicar os destaques novos
        # (ver clear_search_highlights).
        self.clear_search_highlights()
        text = self._label.get_text()
        attrs = Pango.AttrList()
        for index, (start, end) in enumerate(ranges):
            # Pango trabalha com posições em BYTES de UTF-8, não caracteres.
            byte_start = len(text[:start].encode("utf-8"))
            byte_end = byte_start + len(text[start:end].encode("utf-8"))
            color = self._HL_CURRENT if index == current else self._HL_MATCH
            background = Pango.attr_background_new(*color)
            background.start_index = byte_start
            background.end_index = byte_end
            attrs.insert(background)
            foreground = Pango.attr_foreground_new(0, 0, 0)
            foreground.start_index = byte_start
            foreground.end_index = byte_end
            attrs.insert(foreground)
        # Os atributos são aplicados por cima do markup já existente.
        self._label.set_attributes(attrs)
        self._has_search_highlights = True

    def clear_search_highlights(self) -> None:
        """Remove os destaques da busca.

        Só ``set_attributes(None)`` não basta: em labels com markup, o GTK
        mescla os atributos manuais com os do markup, e os destaques
        continuavam na tela (e se acumulavam a cada tecla digitada na
        busca) até a bolha ser recriada. É preciso obrigar o label a
        refazer o markup do zero.

        NÃO REMOVA o ``set_markup("")``: o GTK ignora ``set_markup`` quando
        o texto é idêntico ao atual, então reaplicar o mesmo markup direto
        não refaz nada — foi exatamente o que falhou na primeira correção.
        Esvaziar antes garante que o texto "mudou" e o markup é reprocessado.
        """
        if not getattr(self, "_has_search_highlights", False):
            return
        self._has_search_highlights = False
        self._label.set_attributes(None)
        if self._is_assistant:
            self._label.set_markup("")
            self._set_markup(self._text)
        else:
            self._label.set_text("")
            self._label.set_text(self._text)

    def search_match_point(self, start: int) -> Optional[tuple]:
        """Devolve ``(widget, y)``: a posição vertical da ocorrência que
        começa no caractere ``start``, em coordenadas do label — usada pela
        janela para rolar até a linha exata, não só até o topo da bolha."""
        text = self._label.get_text()
        index = len(text[:start].encode("utf-8"))
        try:
            rect = self._label.get_layout().index_to_pos(index)
            _x, offset_y = self._label.get_layout_offsets()
            return self._label, offset_y + rect.y / Pango.SCALE
        except Exception:  # pylint: disable=broad-except
            return self._label, 0.0

    # ------------------------------------------------------------------ #
    # Internos                                                             #
    # ------------------------------------------------------------------ #

    def _set_markup(self, text: str) -> None:
        """Converte Markdown → Pango markup e aplica no label com fallback.

        ``Gtk.Label.set_markup()`` NÃO levanta exceção em Python quando o
        markup é inválido — ele só registra um aviso (g_critical) e mantém
        o conteúdo anterior do label, fazendo a UI "travar" silenciosamente
        no meio do streaming mesmo com o texto completo acumulado em
        ``self._text``. Por isso validamos o markup nós mesmos com
        ``Pango.parse_markup`` (que sim levanta ``GLib.Error``) antes de
        aplicar, e caímos para texto puro escapado em caso de falha — assim
        o texto sempre continua aparecendo por inteiro, mesmo que sem
        formatação em algum chunk intermediário.
        """
        if not text:
            self._label.set_markup("")
            return
        markup = md_to_pango(text)
        if self._is_valid_markup(markup):
            self._label.set_markup(markup)
        else:
            self._label.set_markup(escape_plain(text))

    _RE_A_TAG = re.compile(r"</?a\b[^>]*>")

    @staticmethod
    def _is_valid_markup(markup: str) -> bool:
        """Valida o markup, ignorando as tags de link.

        NÃO REMOVA o ``sub()`` abaixo. A tag ``<a href>`` é uma extensão do
        GTK, implementada no ``gtk_label_set_markup`` — o parser do Pango
        não a conhece e ``Pango.parse_markup`` responde "Unknown tag 'a'".
        Validar o markup completo reprova toda mensagem que contenha um
        link (planilha gerada, imagem gerada, URL citada pelo modelo), a
        bolha cai no ``escape_plain`` e o link aparece como texto cru.

        A contrapartida é que um href malformado não seria detectado aqui.
        Isso é coberto na origem: ``md_to_pango`` extrai os links para
        placeholder antes das regras de inline e escapa a URL ao montar o
        anchor, então o href não tem como chegar corrompido.
        """
        stripped = MessageRow._RE_A_TAG.sub("", markup)
        try:
            Pango.parse_markup(stripped, -1, "\0")
            return True
        except GLib.Error:
            return False

    def _on_link_activated(self, label: Gtk.Label, uri: str) -> bool:
        """Abre o link: código recolhido na janela de código; arquivos
        locais (planilhas, apresentações, arquivos gerados, imagens) pelo
        programa padrão; o resto no navegador."""
        if uri.startswith(CODE_LINK_SCHEME):
            self._open_code_block(label, uri[len(CODE_LINK_SCHEME):])
            return True
        if uri.startswith("file://"):
            MessageRow._open_local_file(label, uri)
            return True
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as exc:
            logger.warning("Não foi possível abrir %s: %s", uri, exc.message)
        return True  # True = GTK não tenta abrir o link por conta própria

    def _open_code_block(self, label: Gtk.Label, index_text: str) -> None:
        """Mostra um bloco de código recolhido (ver ui/markup.py) inteiro."""
        try:
            index = int(index_text)
            language, code = extract_code_blocks(self._text)[index]
        except (ValueError, IndexError):
            logger.warning("Bloco de código %s não encontrado na mensagem", index_text)
            return
        # Importado aqui: só quem abre um bloco paga o GtkSourceView.
        from ui.code_viewer import CodeViewerWindow

        root = label.get_root()
        CodeViewerWindow(
            root if isinstance(root, Gtk.Window) else None, code, language
        ).present()

    # ------------------------------------------------------------------ #
    # Arquivos gerados: abrir e abrir na pasta                             #
    # ------------------------------------------------------------------ #

    def _refresh_file_actions(self, force: bool = False) -> None:
        """Sincroniza a barra de arquivos com os links ``file://`` do texto.

        Roda a cada chunk do streaming, então o caminho comum (resposta sem
        arquivo) para no ``in`` logo abaixo, sem regex. A barra só é
        refeita quando a lista de arquivos muda.
        """
        if self._files_box is None:
            return
        if not self._file_uris and "file://" not in self._text:
            return
        uris = extract_file_links(self._text)
        if uris == self._file_uris and not force:
            return
        self._file_uris = uris
        child = self._files_box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self._files_box.remove(child)
            child = next_child
        for uri in uris:
            self._files_box.append(self._build_file_row(uri))
        self._files_box.set_visible(bool(uris))

    def _build_file_row(self, uri: str) -> Gtk.Widget:
        """Linha ``[ícone] nome.ods   [Abrir] [Abrir na pasta]``.

        Caixa HORIZONTAL aqui é segura (ver o comentário da bolha no
        __init__): o nome não quebra linha — é reticenciado no meio —, então
        o GTK não precisa da busca de largura por altura.
        """
        gfile = Gio.File.new_for_uri(uri)
        path = gfile.get_path()
        name = gfile.get_basename() or uri
        exists = bool(path) and os.path.exists(path)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.add_css_class("message-file")

        content_type, _uncertain = Gio.content_type_guess(name, None)
        icon = Gtk.Image.new_from_gicon(Gio.content_type_get_symbolic_icon(content_type))
        row.append(icon)

        name_label = Gtk.Label(label=name)
        name_label.set_xalign(0.0)
        name_label.set_hexpand(True)
        name_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        name_label.set_max_width_chars(48)
        name_label.set_tooltip_text(path or uri)
        row.append(name_label)

        # Só texto: no Adwaita o "document-open-symbolic" também é uma
        # pasta, e ficaria igual ao botão do lado.
        open_button = Gtk.Button(label=_("Abrir"))
        open_button.add_css_class("flat")
        open_button.set_tooltip_text(_("Abrir arquivo"))
        open_button.set_valign(Gtk.Align.CENTER)
        open_button.connect("clicked", self._on_file_open_clicked, uri)
        row.append(open_button)

        folder_button = Gtk.Button()
        folder_button.set_child(
            Adw.ButtonContent(icon_name="folder-open-symbolic", label=_("Abrir na pasta"))
        )
        folder_button.add_css_class("flat")
        folder_button.set_tooltip_text(
            _("Mostra o arquivo selecionado no gerenciador de arquivos")
        )
        folder_button.set_valign(Gtk.Align.CENTER)
        folder_button.connect("clicked", self._on_file_folder_clicked, uri)
        row.append(folder_button)

        if not exists:
            # Arquivo apagado ou movido depois da resposta (comum ao reabrir
            # uma conversa antiga): a linha fica, mas apagada e sem ação.
            row.add_css_class("dim-label")
            name_label.set_tooltip_text(_("O arquivo não existe mais: {path}").format(path=path or uri))
            open_button.set_sensitive(False)
            folder_button.set_sensitive(False)
        return row

    def _on_file_open_clicked(self, button: Gtk.Button, uri: str) -> None:
        if not self._open_local_file(button, uri):
            self._refresh_file_actions(force=True)

    def _on_file_folder_clicked(self, button: Gtk.Button, uri: str) -> None:
        if not self._open_containing_folder(button, uri):
            self._refresh_file_actions(force=True)

    @staticmethod
    def _parent_window(widget: Gtk.Widget) -> Optional[Gtk.Window]:
        root = widget.get_root()
        return root if isinstance(root, Gtk.Window) else None

    @staticmethod
    def _notify(widget: Gtk.Widget, message: str) -> None:
        """Mostra um toast na janela principal, se ela oferecer um."""
        show_toast = getattr(widget.get_root(), "show_toast", None)
        if callable(show_toast):
            show_toast(message)

    @staticmethod
    def _check_exists(widget: Gtk.Widget, gfile: Gio.File, uri: str) -> bool:
        if gfile.query_exists(None):
            return True
        logger.warning("Arquivo do link não existe mais: %s", gfile.get_path() or uri)
        MessageRow._notify(
            widget,
            _("Arquivo não encontrado: {name}").format(name=gfile.get_basename() or uri),
        )
        return False

    @staticmethod
    def _open_local_file(widget: Gtk.Widget, uri: str) -> bool:
        """Abre um arquivo local; se não der, abre a pasta dele.

        O caso típico de falha é não haver programa padrão para o tipo do
        arquivo — comum com scripts (.py, .sh, .lua) em ambientes como o
        COSMIC, que não registram editor de texto para text/x-python. Antes
        o erro era descartado e o clique simplesmente não fazia nada; agora
        a pasta abre com o arquivo selecionado e o motivo vai para o
        terminal.

        Gtk.FileLauncher (GTK ≥ 4.10) passa pelo portal quando o app roda em
        Flatpak; em GTK mais antigo (Debian 12 tem 4.8) usa o GIO direto.

        Devolve False se o arquivo não existe mais.
        """
        gfile = Gio.File.new_for_uri(uri)
        if not MessageRow._check_exists(widget, gfile, uri):
            return False
        parent = MessageRow._parent_window(widget)

        if hasattr(Gtk, "FileLauncher"):
            def _launch_done(launcher: Gtk.FileLauncher, result: Gio.AsyncResult) -> None:
                try:
                    launcher.launch_finish(result)
                except GLib.Error as exc:
                    # Cancelar o seletor de aplicativos do portal não é erro.
                    if exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                        return
                    logger.warning("Não foi possível abrir %s (%s); abrindo a pasta",
                                   gfile.get_path(), exc.message)
                    MessageRow._open_containing_folder(widget, uri)

            Gtk.FileLauncher.new(gfile).launch(parent, None, _launch_done)
            return True

        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as exc:
            logger.warning("Não foi possível abrir %s (%s); abrindo a pasta",
                           gfile.get_path(), exc.message)
            MessageRow._open_containing_folder(widget, uri)
        return True

    @staticmethod
    def _open_containing_folder(widget: Gtk.Widget, uri: str) -> bool:
        """Abre a pasta do arquivo no gerenciador, com o arquivo selecionado.

        Ordem de tentativas:
          1. Gtk.FileLauncher.open_containing_folder (GTK ≥ 4.10): usa o
             portal no Flatpak e o FileManager1 fora dele;
          2. org.freedesktop.FileManager1.ShowItems direto pelo D-Bus (GTK
             antigo) — Nautilus, Dolphin, Nemo, Thunar, Caja e PCManFM-Qt
             implementam;
          3. a pasta pelo programa padrão de diretórios (sem selecionar o
             arquivo), para gerenciadores que não falam FileManager1.

        Devolve False se o arquivo não existe mais.
        """
        gfile = Gio.File.new_for_uri(uri)
        if not MessageRow._check_exists(widget, gfile, uri):
            return False

        if hasattr(Gtk, "FileLauncher"):
            def _folder_done(launcher: Gtk.FileLauncher, result: Gio.AsyncResult) -> None:
                try:
                    launcher.open_containing_folder_finish(result)
                except GLib.Error as exc:
                    if exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                        return
                    logger.warning("FileLauncher não abriu a pasta de %s (%s); tentando outra forma",
                                   gfile.get_path(), exc.message)
                    MessageRow._show_in_file_manager(widget, gfile)

            Gtk.FileLauncher.new(gfile).open_containing_folder(
                MessageRow._parent_window(widget), None, _folder_done
            )
            return True

        MessageRow._show_in_file_manager(widget, gfile)
        return True

    @staticmethod
    def _show_in_file_manager(widget: Gtk.Widget, gfile: Gio.File) -> None:
        """Passos 2 e 3 de ``_open_containing_folder``."""

        def _open_parent() -> None:
            folder = gfile.get_parent()
            if folder is None:
                return
            try:
                Gio.AppInfo.launch_default_for_uri(folder.get_uri(), None)
            except GLib.Error as exc:
                logger.warning("Também não foi possível abrir a pasta %s: %s",
                               folder.get_path(), exc.message)
                MessageRow._notify(
                    widget,
                    _("Não foi possível abrir a pasta {path}").format(
                        path=folder.get_path() or folder.get_uri()
                    ),
                )

        def _show_items_done(bus: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
            try:
                bus.call_finish(result)
            except GLib.Error as exc:
                logger.info("FileManager1.ShowItems indisponível (%s); abrindo só a pasta",
                            exc.message)
                _open_parent()

        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error:
            _open_parent()
            return
        bus.call(
            "org.freedesktop.FileManager1",
            "/org/freedesktop/FileManager1",
            "org.freedesktop.FileManager1",
            "ShowItems",
            GLib.Variant("(ass)", ([gfile.get_uri()], "")),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
            _show_items_done,
        )

    def _on_copy(self, _button: Gtk.Button) -> None:
        display = Gdk.Display.get_default()
        if display is not None:
            # Copia o texto puro (Markdown), não o markup — com as fontes
            # da pesquisa no fim, quando houver.
            sources = self._sources_as_markdown()
            text = f"{self._text}\n\n{sources}" if sources else self._text
            display.get_clipboard().set(text)
        if self._copy_button is not None:
            self._copy_button.set_icon_name("object-select-symbolic")
            self._copy_button.set_tooltip_text(_("Copiado!"))

            def restore() -> bool:
                if self._copy_button is not None:
                    self._copy_button.set_icon_name("edit-copy-symbolic")
                    self._copy_button.set_tooltip_text(_("Copiar resposta"))
                return False

            GLib.timeout_add_seconds(2, restore)

    def set_usage(
        self,
        total_tokens: Optional[int] = None,
        cost: Optional[float] = None,
        web_searches: Optional[int] = None,
        cached_tokens: Optional[int] = None,
    ) -> None:
        """Mostra tokens/custo (e quantas pesquisas na web foram feitas,
        quando houve) em letra pequena no rodapé da bolha."""
        if not self._is_assistant or self._meta_label is None:
            return
        parts: List[str] = []
        if total_tokens is not None:
            parts.append(ngettext("{n} token", "{n} tokens", total_tokens).format(n=total_tokens))
        if cached_tokens:
            parts.append("⚡ " + _("{n} em cache").format(n=cached_tokens))
        if cost is not None:
            parts.append(self._format_cost(cost))
        if web_searches:
            parts.append("🌐 " + ngettext(
                "{n} pesquisa na web", "{n} pesquisas na web", web_searches
            ).format(n=web_searches))
        if not parts:
            return
        self._meta_label.set_text(" · ".join(parts))
        self._meta_label.set_visible(True)

    @staticmethod
    def _format_cost(cost: float) -> str:
        if cost <= 0:
            return "$0"
        # mantém casas suficientes pra não virar "$0"
        text = f"{cost:.6f}".rstrip("0").rstrip(".")
        return f"${text}"
