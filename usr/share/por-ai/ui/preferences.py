"""
Preferências do POR.ai.

Usa ``Adw.PreferencesWindow`` (estável em todas as versões 1.x da libadwaita).
As alterações são gravadas na configuração assim que o usuário fecha a janela
— seja pelo botão "Confirmar" das páginas OpenRouter e Maritaca, por Enter
num dos campos de chave ou pelo botão de fechar da própria janela.

A página "Voz" configura a leitura em voz alta (TTS): o catálogo de modelos
de voz é baixado do OpenRouter quando a página é montada (ver
ui/speech.py), e o botão "Testar voz" usa os valores ainda não salvos.
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from core.config import DEFAULT_SYSTEM_PROMPT, Config
from core.i18n import _, ngettext, resolve_language
from core import tts

# Opções dos seletores: (valor gravado na config, rótulo curto, explicação).
# O rótulo é curto de propósito: o Adw.ComboRow corta com reticências o que
# não cabe ao lado do título. A explicação da opção escolhida vai no
# subtítulo da linha (que quebra linha) e no balão ao passar o mouse.
_PROVIDER_SORT_OPTIONS = [
    ("", _("Padrão"),
     _("Deixa o OpenRouter escolher, priorizando os provedores mais baratos.")),
    ("throughput", _("Velocidade"),
     _("Prioriza o provedor que gera mais tokens por segundo.")),
    ("latency", _("Latência"),
     _("Prioriza o provedor que começa a responder mais rápido.")),
    ("price", _("Preço"),
     _("Sempre o provedor mais barato, sem balanceamento.")),
]


_PRIVACY_OPTIONS = [
    ("", _("Todos"),
     _("Qualquer provedor, inclusive os que retêm e treinam com os prompts "
       "(a política da sua conta no site do OpenRouter continua valendo).")),
    ("no_training", _("Sem treino"),
     _("Só provedores que não treinam com os seus prompts. Alguns ainda podem "
       "retê-los por um tempo (escudos amarelo e verde no site). A lista de "
       "modelos não muda; um modelo sem provedor compatível avisa no envio.")),
    ("zdr", _("Retenção zero"),
     _("Só provedores que não retêm nem treinam com os seus prompts (escudo "
       "verde no site). A lista de modelos passa a mostrar só os compatíveis.")),
]

class PreferencesWindow(Adw.PreferencesWindow):
    def __init__(
        self,
        parent: Gtk.Window,
        config: Config,
        on_saved: Optional[Callable[[], None]] = None,
        speech: Any = None,
        initial_page: Optional[str] = None,
    ) -> None:
        super().__init__()
        self.config = config
        self._on_saved = on_saved
        # SpeechController da janela (None = sem a página Voz).
        self._speech = speech
        self._closed = False
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title(_("Preferências"))
        self.set_search_enabled(True)

        self._build_api_page()
        self._build_maritaca_page()
        self._build_behavior_page()
        self._voice_page = self._build_voice_page() if speech is not None else None
        if initial_page == "voice" and self._voice_page is not None:
            self.set_visible_page(self._voice_page)

        # Grava ao fechar.
        self.connect("close-request", self._on_close)

        # Sem chave ainda (primeira execução): já deixa o cursor no campo, para
        # colar direto. Feito depois que a janela aparece, senão o foco inicial
        # da própria janela sobrescreve este.
        if not self.config.is_configured():
            self.connect("map", lambda *_: GLib.idle_add(self._focus_api_key))

    # ------------------------------------------------------------------ #
    # Página: OpenRouter                                                   #
    # ------------------------------------------------------------------ #

    def _build_api_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("OpenRouter")
        page.set_icon_name("network-transmit-receive-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title(_("Conexão"))
        group.set_description(
            _("Sua chave fica salva localmente em ~/.config/por-ai/config.json "
              "(permissão 0600). O conteúdo das conversas é enviado ao provedor do "
              "modelo escolhido através do OpenRouter. Opcional se você usar só "
              "a Maritaca.")
        )

        self._api_key_row = Adw.PasswordEntryRow()
        self._api_key_row.set_title(_("Chave da API"))
        self._api_key_row.set_text(self.config.api_key)
        group.add(self._api_key_row)

        self._site_name_row = Adw.EntryRow()
        self._site_name_row.set_title(_("Nome do app (X-Title)"))
        self._site_name_row.set_text(self.config.site_name)
        group.add(self._site_name_row)

        #self._site_url_row = Adw.EntryRow()
        #self._site_url_row.set_title("URL do site (HTTP-Referer)")
        #self._site_url_row.set_text(self.config.site_url)
        #group.add(self._site_url_row)

        # Botão explícito para concluir. Sem ele, quem acabou de colar a chave
        # precisa adivinhar que as preferências só são gravadas ao fechar a
        # janela. Fica habilitado apenas quando há uma chave digitada; Enter no
        # campo da chave faz o mesmo.
        self._confirm_button = Gtk.Button(label=_("Confirmar"))
        self._confirm_button.add_css_class("suggested-action")
        self._confirm_button.add_css_class("pill")
        self._confirm_button.set_halign(Gtk.Align.CENTER)
        self._confirm_button.set_margin_top(18)
        self._confirm_button.set_tooltip_text(_("Salvar e fechar as preferências"))
        self._confirm_button.connect("clicked", self._on_confirm)
        group.add(self._confirm_button)

        self._api_key_row.connect("changed", self._sync_confirm_button)
        self._api_key_row.connect("entry-activated", self._on_confirm)
        self._sync_confirm_button()

        page.add(group)

        privacy_group = Adw.PreferencesGroup()
        privacy_group.set_title(_("Privacidade"))
        privacy_group.set_description(
            _("Filtra para quais provedores o OpenRouter pode enviar suas "
              "mensagens. A pesquisa na web usa um serviço de busca à parte, "
              "que não passa por este filtro.")
        )
        self._privacy_row = self._make_combo_row(
            _("Provedores permitidos"),
            _PRIVACY_OPTIONS,
            self.config.privacy_filter,
        )
        privacy_group.add(self._privacy_row)
        page.add(privacy_group)

        models_group = Adw.PreferencesGroup()
        models_group.set_title(_("Modelos favoritos"))
        models_group.set_description(
            _("Um ID por linha (ex.: anthropic/claude-3.5-sonnet). Esses aparecem "
              "no seletor da janela. Use o menu ▸ Atualizar modelos para puxar o "
              "catálogo completo do OpenRouter.")
        )

        self._models_view = Gtk.TextView()
        self._models_view.set_monospace(True)
        self._models_view.set_top_margin(8)
        self._models_view.set_bottom_margin(8)
        self._models_view.set_left_margin(8)
        self._models_view.set_right_margin(8)
        self._models_view.get_buffer().set_text("\n".join(self.config.models))

        models_scroller = Gtk.ScrolledWindow()
        models_scroller.set_min_content_height(140)
        models_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        models_scroller.set_child(self._models_view)
        models_scroller.add_css_class("card")

        self._auto_models_row = Adw.SwitchRow()
        self._auto_models_row.set_title(_("Atualizar modelos automaticamente"))
        self._auto_models_row.set_subtitle(
            _("Puxa o catálogo do OpenRouter ao abrir o app, no máximo uma vez "
              "a cada 24 horas. Substitui a lista abaixo, como o item do menu.")
        )
        self._auto_models_row.set_active(self.config.auto_update_models)
        models_group.add(self._auto_models_row)

        models_scroller.set_margin_top(12)
        models_group.add(models_scroller)
        page.add(models_group)

        self.add(page)

    # ------------------------------------------------------------------ #
    # Página: Maritaca                                                     #
    # ------------------------------------------------------------------ #

    def _build_maritaca_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Maritaca")
        page.set_icon_name("network-server-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title(_("Conexão"))
        group.set_description(
            _("Chave da API da Maritaca AI (modelos Sabiá), criada em "
              "plataforma.maritaca.ai. Fica salva no mesmo arquivo local da "
              "chave do OpenRouter. As conversas com os modelos maritaca/… vão "
              "direto para a Maritaca, sem passar pelo OpenRouter. Opcional se "
              "você usar só o OpenRouter.")
        )

        self._maritaca_key_row = Adw.PasswordEntryRow()
        self._maritaca_key_row.set_title(_("Chave da API"))
        self._maritaca_key_row.set_text(self.config.maritaca_api_key)
        group.add(self._maritaca_key_row)

        self._maritaca_confirm_button = Gtk.Button(label=_("Confirmar"))
        self._maritaca_confirm_button.add_css_class("suggested-action")
        self._maritaca_confirm_button.add_css_class("pill")
        self._maritaca_confirm_button.set_halign(Gtk.Align.CENTER)
        self._maritaca_confirm_button.set_margin_top(18)
        self._maritaca_confirm_button.set_tooltip_text(_("Salvar e fechar as preferências"))
        self._maritaca_confirm_button.connect("clicked", self._on_confirm)
        group.add(self._maritaca_confirm_button)

        self._maritaca_key_row.connect("changed", self._sync_confirm_button)
        self._maritaca_key_row.connect("entry-activated", self._on_confirm)
        self._sync_confirm_button()

        page.add(group)

        models_group = Adw.PreferencesGroup()
        models_group.set_title(_("Modelos"))
        models_group.set_description(
            _("Um ID por linha (ex.: sabia-4). O prefixo maritaca/ é acrescentado "
              "sozinho. Aparecem no seletor quando há chave da Maritaca. O menu ▸ "
              "Atualizar modelos também atualiza esta lista.")
        )

        self._maritaca_models_view = Gtk.TextView()
        self._maritaca_models_view.set_monospace(True)
        self._maritaca_models_view.set_top_margin(8)
        self._maritaca_models_view.set_bottom_margin(8)
        self._maritaca_models_view.set_left_margin(8)
        self._maritaca_models_view.set_right_margin(8)
        self._maritaca_models_view.get_buffer().set_text(
            "\n".join(self.config.maritaca_models)
        )

        scroller = Gtk.ScrolledWindow()
        scroller.set_min_content_height(100)
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(self._maritaca_models_view)
        scroller.add_css_class("card")
        models_group.add(scroller)
        page.add(models_group)

        notes_group = Adw.PreferencesGroup()
        notes_group.set_description(
            _("Nos modelos da Maritaca não há pesquisa na web, filtro de "
              "privacidade nem prioridade do provedor: esses recursos são do "
              "OpenRouter. O esforço de raciocínio (botão 💭) funciona no S5.")
        )
        page.add(notes_group)

        self.add(page)

    def _focus_api_key(self) -> bool:
        self._api_key_row.grab_focus()
        return False  # chamado via GLib.idle_add: não reagendar

    def _has_any_key(self) -> bool:
        return bool(
            self._api_key_row.get_text().strip()
            or self._maritaca_key_row.get_text().strip()
        )

    def _sync_confirm_button(self, *_args) -> None:
        # Os dois botões "Confirmar" são criados em páginas diferentes; o
        # sinal "changed" do primeiro campo pode disparar antes de a página
        # da Maritaca existir.
        if not hasattr(self, "_maritaca_key_row"):
            self._confirm_button.set_sensitive(
                bool(self._api_key_row.get_text().strip())
            )
            return
        has_key = self._has_any_key()
        self._confirm_button.set_sensitive(has_key)
        self._maritaca_confirm_button.set_sensitive(has_key)

    def _on_confirm(self, *_args) -> None:
        """Salva e fecha. A gravação em si acontece em _on_close, disparado
        pelo close-request — o mesmo caminho do botão de fechar da janela."""
        if self._has_any_key():
            self.close()

    # ------------------------------------------------------------------ #
    # Página: Comportamento                                                #
    # ------------------------------------------------------------------ #

    def _build_behavior_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title(_("Comportamento"))
        page.set_icon_name("preferences-system-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title(_("Geração"))

        self._stream_row = Adw.SwitchRow()
        self._stream_row.set_title(_("Streaming"))
        self._stream_row.set_subtitle(_("Mostrar a resposta sendo escrita em tempo real"))
        self._stream_row.set_active(self.config.stream)
        group.add(self._stream_row)

        self._tray_row = Adw.SwitchRow()
        self._tray_row.set_title(_("Ícone na bandeja do sistema"))
        self._tray_row.set_subtitle(
            _("Mantém o app acessível pela área de notificação. "
              "No GNOME, requer a extensão “AppIndicator and KStatusNotifierItem "
              "Support”.")
        )
        self._tray_row.set_active(self.config.show_tray_icon)
        group.add(self._tray_row)

        # Temperatura via slider. Evita o Adw.SpinRow, cujos botões -/+ dependem
        # dos ícones simbólicos value-decrease/increase-symbolic, que podem estar
        # quebrados em alguns pacotes de ícones (ex.: Tela-circle).
        temp_row = Adw.ActionRow()
        temp_row.set_title(_("Temperatura"))
        temp_row.set_subtitle(_("0 = determinístico, 2 = muito criativo"))

        adjustment = Gtk.Adjustment(
            value=self.config.temperature,
            lower=0.0,
            upper=2.0,
            step_increment=0.1,
            page_increment=0.5,
        )
        self._temperature_scale = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL,
            adjustment=adjustment,
        )
        self._temperature_scale.set_digits(1)
        self._temperature_scale.set_draw_value(True)
        self._temperature_scale.set_value_pos(Gtk.PositionType.LEFT)
        self._temperature_scale.set_size_request(220, -1)
        self._temperature_scale.set_valign(Gtk.Align.CENTER)
        temp_row.add_suffix(self._temperature_scale)
        group.add(temp_row)

        page.add(group)
        page.add(self._build_speed_group())

        prompt_group = Adw.PreferencesGroup()
        prompt_group.set_title(_("Prompt de sistema"))
        prompt_group.set_description(
            _("Instrução enviada no início de toda conversa.")
        )

        self._prompt_view = Gtk.TextView()
        self._prompt_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._prompt_view.set_top_margin(8)
        self._prompt_view.set_bottom_margin(8)
        self._prompt_view.set_left_margin(8)
        self._prompt_view.set_right_margin(8)
        self._prompt_view.get_buffer().set_text(self.config.system_prompt)

        # Volta ao prompt padrão da versão instalada (que daí em diante
        # acompanha as atualizações do app). Só fica ativo quando o texto da
        # caixa difere do padrão.
        self._prompt_reset_button = Gtk.Button(label=_("Restaurar padrão"))
        self._prompt_reset_button.add_css_class("flat")
        self._prompt_reset_button.set_valign(Gtk.Align.CENTER)
        self._prompt_reset_button.set_tooltip_text(
            _("Voltar ao prompt de sistema padrão do POR.ai")
        )
        self._prompt_reset_button.connect(
            "clicked",
            lambda *_: self._prompt_view.get_buffer().set_text(DEFAULT_SYSTEM_PROMPT),
        )
        prompt_group.set_header_suffix(self._prompt_reset_button)
        self._prompt_view.get_buffer().connect(
            "changed", self._sync_prompt_reset_button
        )
        self._sync_prompt_reset_button()

        prompt_scroller = Gtk.ScrolledWindow()
        prompt_scroller.set_min_content_height(160)
        prompt_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        prompt_scroller.set_child(self._prompt_view)
        prompt_scroller.add_css_class("card")

        prompt_group.add(prompt_scroller)
        page.add(prompt_group)

        self.add(page)

    def _sync_prompt_reset_button(self, *_args) -> None:
        text = self._buffer_text(self._prompt_view).strip()
        self._prompt_reset_button.set_sensitive(
            text != DEFAULT_SYSTEM_PROMPT.strip()
        )

    def _build_speed_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title(_("Velocidade"))
        # O esforço de raciocínio saiu daqui: agora é o botão 💭 ao lado do
        # campo de mensagem, guardado em cada conversa (ver ui/window.py).
        group.set_description(
            _("Vale só para os modelos que suportam essa função. O esforço de raciocínio "
              "fica no botão 💭, ao lado do campo de mensagem, e é guardado "
              "em cada conversa.")
        )

        self._provider_sort_row = self._make_combo_row(
            _("Prioridade do provedor"),
            _PROVIDER_SORT_OPTIONS,
            self.config.provider_sort,
        )
        group.add(self._provider_sort_row)
        return group

    @staticmethod
    def _make_combo_row(title, options, current) -> Adw.ComboRow:
        row = Adw.ComboRow()
        row.set_title(title)
        row.set_model(Gtk.StringList.new([label for _value, label, _help in options]))
        # 0 = sem limite de linhas: o subtítulo quebra em vez de ganhar "…".
        if hasattr(row, "set_subtitle_lines"):
            row.set_subtitle_lines(0)

        def describe(*_args) -> None:
            index = row.get_selected()
            if not 0 <= index < len(options):
                index = 0
            _value, label, help_text = options[index]
            row.set_subtitle(help_text)
            row.set_tooltip_text(f"{title}: {label}\n{help_text}")

        values = [value for value, _label, _help in options]
        row.set_selected(values.index(current) if current in values else 0)
        describe()
        row.connect("notify::selected", describe)
        return row

    @staticmethod
    def _combo_value(row: Adw.ComboRow, options) -> str:
        index = row.get_selected()
        if 0 <= index < len(options):
            return options[index][0]
        return options[0][0]


    # ------------------------------------------------------------------ #
    # Página: Voz (leitura em voz alta)                                    #
    # ------------------------------------------------------------------ #

    _TEST_SENTENCE = _(
        "Olá! Esta é a voz que vai ler as respostas do POR.ai em voz alta."
    )

    def _build_voice_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage()
        page.set_title(_("Voz"))
        page.set_icon_name("audio-volume-high-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title(_("Leitura em voz alta"))
        group.set_description(
            _("Transforma as respostas em fala com os modelos de voz (TTS) do "
              "OpenRouter. Funciona com respostas de qualquer modelo, inclusive "
              "os da Maritaca, mas precisa da chave do OpenRouter. É cobrado por "
              "caractere lido, à parte do chat; blocos de código e links não são "
              "lidos, e o áudio fica em cache — ouvir de novo não custa nada.")
        )

        self._tts_button_row = Adw.SwitchRow()
        self._tts_button_row.set_title(_("Botão “Ouvir” nas respostas"))
        self._tts_button_row.set_subtitle(
            _("Mostra um alto-falante no topo de cada resposta.")
        )
        self._tts_button_row.set_active(self.config.tts_show_button)
        group.add(self._tts_button_row)

        self._tts_auto_row = Adw.SwitchRow()
        self._tts_auto_row.set_title(_("Ler respostas automaticamente"))
        self._tts_auto_row.set_subtitle(
            _("Começa a ler cada resposta assim que ela termina de chegar.")
        )
        self._tts_auto_row.set_active(self.config.tts_auto_read)
        group.add(self._tts_auto_row)
        page.add(group)

        model_group = Adw.PreferencesGroup()
        model_group.set_title(_("Modelo e voz"))
        refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh.add_css_class("flat")
        refresh.set_valign(Gtk.Align.CENTER)
        refresh.set_tooltip_text(_("Atualizar a lista de modelos de voz"))
        refresh.connect("clicked", lambda *_a: self._load_voice_models(force=True))
        model_group.set_header_suffix(refresh)
        self._tts_refresh_button = refresh

        # Estado: lista de modelos exibida e modelo/voz atuais.
        self._tts_models: List[tts.SpeechModel] = []
        self._tts_model_ids: List[str] = [""]
        self._tts_voice_ids: List[str] = [""]
        self._tts_selected_model = self.config.tts_model
        self._tts_selected_voice = self.config.tts_voice
        self._tts_syncing = False

        self._tts_model_row = Adw.ComboRow()
        self._tts_model_row.set_title(_("Modelo de voz"))
        self._make_searchable(self._tts_model_row)
        if hasattr(self._tts_model_row, "set_subtitle_lines"):
            self._tts_model_row.set_subtitle_lines(3)
        self._tts_model_row.connect("notify::selected", self._on_tts_model_selected)
        model_group.add(self._tts_model_row)

        self._tts_voice_row = Adw.ComboRow()
        self._tts_voice_row.set_title(_("Voz"))
        self._make_searchable(self._tts_voice_row)
        self._tts_voice_row.connect("notify::selected", self._on_tts_voice_selected)
        model_group.add(self._tts_voice_row)

        # Modelos sem lista fixa de vozes ("guiados por descrição"): campo livre.
        self._tts_voice_entry = Adw.EntryRow()
        self._tts_voice_entry.set_title(_("Voz (ID ou descrição, opcional)"))
        self._tts_voice_entry.set_visible(False)
        model_group.add(self._tts_voice_entry)

        speed_row = Adw.ActionRow()
        speed_row.set_title(_("Velocidade"))
        self._tts_speed_scale = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL,
            adjustment=Gtk.Adjustment(
                value=self.config.tts_speed, lower=0.5, upper=2.0,
                step_increment=0.05, page_increment=0.25,
            ),
        )
        self._tts_speed_scale.set_digits(2)
        self._tts_speed_scale.set_draw_value(True)
        self._tts_speed_scale.set_value_pos(Gtk.PositionType.LEFT)
        self._tts_speed_scale.set_size_request(220, -1)
        self._tts_speed_scale.set_valign(Gtk.Align.CENTER)
        self._tts_speed_scale.add_mark(1.0, Gtk.PositionType.BOTTOM, None)
        speed_row.add_suffix(self._tts_speed_scale)
        model_group.add(speed_row)
        self._tts_speed_row = speed_row

        self._tts_test_button = Gtk.Button(label=_("Testar voz"))
        self._tts_test_button.add_css_class("pill")
        self._tts_test_button.set_halign(Gtk.Align.CENTER)
        self._tts_test_button.set_margin_top(18)
        self._tts_test_button.connect("clicked", self._on_tts_test)
        model_group.add(self._tts_test_button)
        page.add(model_group)

        self._populate_tts_models()  # mostra o modelo salvo já, antes da lista
        self._load_voice_models()
        self.add(page)
        return page

    @staticmethod
    def _make_searchable(row: Adw.ComboRow) -> None:
        """Busca por digitação no popover (libadwaita ≥ 1.4): os catálogos
        de voz têm dezenas de modelos e algumas centenas de vozes."""
        if hasattr(row, "set_enable_search"):
            row.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
            row.set_enable_search(True)

    def _load_voice_models(self, force: bool = False) -> None:
        self._tts_refresh_button.set_sensitive(False)
        if not self._tts_models:
            self._tts_model_row.set_subtitle(_("Carregando os modelos de voz do OpenRouter…"))
        self._speech.load_models(
            self._on_voice_models_loaded, force=force,
            api_key=self._api_key_row.get_text(),
        )

    def _on_voice_models_loaded(self, models: List[tts.SpeechModel], error: Optional[str]) -> None:
        # A janela pode ter sido fechada enquanto a lista era baixada.
        if self._closed:
            return
        self._tts_refresh_button.set_sensitive(True)
        if models:
            self._tts_models = models
        self._populate_tts_models()
        if error and not models:
            self._tts_model_row.set_subtitle(
                _("Não foi possível baixar a lista: {error}").format(error=error)
            )

    def _populate_tts_models(self) -> None:
        current = self._tts_selected_model
        ids = [""] + [m.id for m in self._tts_models]
        labels = [_("Nenhum (desligado)")] + [m.label for m in self._tts_models]
        if current and current not in ids:
            # Modelo salvo que não veio na lista (catálogo fora do ar, modelo
            # privado/BYOK): continua selecionável.
            ids.append(current)
            labels.append(current)
        self._tts_syncing = True
        self._tts_model_ids = ids
        self._tts_model_row.set_model(Gtk.StringList.new(labels))
        self._tts_model_row.set_selected(ids.index(current) if current in ids else 0)
        self._tts_syncing = False
        self._sync_tts_model_details()

    def _current_tts_model(self) -> Optional[tts.SpeechModel]:
        for model in self._tts_models:
            if model.id == self._tts_selected_model:
                return model
        return None

    def _on_tts_model_selected(self, *_args) -> None:
        if self._tts_syncing:
            return
        index = self._tts_model_row.get_selected()
        if 0 <= index < len(self._tts_model_ids):
            self._tts_selected_model = self._tts_model_ids[index]
        self._sync_tts_model_details()

    def _sync_tts_model_details(self) -> None:
        """Atualiza descrição, lista de vozes e faixa de velocidade conforme
        o modelo escolhido."""
        model = self._current_tts_model()
        model_id = self._tts_selected_model
        has_model = bool(model_id)

        if not has_model:
            self._tts_model_row.set_subtitle(
                _("Escolha um modelo para ativar o botão “Ouvir”.")
            )
        elif model is None:
            self._tts_model_row.set_subtitle(model_id)
        else:
            details = [model.id]
            if model.languages:
                details.append(ngettext(
                    "{n} idioma", "{n} idiomas", len(model.languages)
                ).format(n=len(model.languages)))
            description = model.description
            if len(description) > 180:
                description = description[:177].rstrip() + "…"
            self._tts_model_row.set_subtitle(" · ".join(details) + (f"\n{description}" if description else ""))
            self._tts_model_row.set_tooltip_text(model.description or model.id)

        # Vozes.
        voices = tts.sort_voices(model.voices, resolve_language()) if model else []
        wanted = self._tts_selected_voice
        self._tts_syncing = True
        self._tts_voice_ids = [""] + voices
        labels = [_("Automática")] + voices
        self._tts_voice_row.set_model(Gtk.StringList.new(labels))
        self._tts_voice_row.set_selected(
            self._tts_voice_ids.index(wanted) if wanted in self._tts_voice_ids else 0
        )
        self._tts_syncing = False
        self._tts_voice_row.set_visible(has_model and (model is None or model.has_voice_list))
        self._tts_voice_row.set_subtitle(
            _("Automática = a primeira voz do idioma da interface.") if voices else ""
        )
        free_voice = has_model and (model is None or not model.has_voice_list)
        self._tts_voice_entry.set_visible(free_voice)
        if free_voice:
            # Modelo sem lista: o campo livre guarda a voz (a combo some).
            self._tts_voice_row.set_visible(False)
            if not self._tts_voice_entry.get_text() and wanted:
                self._tts_voice_entry.set_text(wanted)

        # Velocidade.
        if model is not None and model.has_speed:
            adjustment = self._tts_speed_scale.get_adjustment()
            adjustment.set_lower(model.speed_min)
            adjustment.set_upper(model.speed_max)
            self._tts_speed_row.set_sensitive(True)
            self._tts_speed_row.set_subtitle(
                _("De {min} a {max} neste modelo.").format(
                    min=f"{model.speed_min:g}", max=f"{model.speed_max:g}")
            )
        else:
            self._tts_speed_row.set_sensitive(False)
            self._tts_speed_row.set_subtitle(
                _("Este modelo não publica ajuste de velocidade.") if has_model else ""
            )
        self._tts_test_button.set_sensitive(has_model)

    def _on_tts_voice_selected(self, *_args) -> None:
        if self._tts_syncing:
            return
        index = self._tts_voice_row.get_selected()
        if 0 <= index < len(self._tts_voice_ids):
            self._tts_selected_voice = self._tts_voice_ids[index]

    def _tts_voice_value(self) -> str:
        if self._tts_voice_entry.get_visible():
            return self._tts_voice_entry.get_text().strip()
        return self._tts_selected_voice

    def _on_tts_test(self, *_args) -> None:
        if self._speech.is_speaking(self):
            self._speech.stop()
            return
        self._speech.speak_text(
            self._TEST_SENTENCE,
            owner=self,
            model=self._tts_selected_model,
            voice=self._tts_voice_value(),
            speed=round(self._tts_speed_scale.get_value(), 2),
            api_key=self._api_key_row.get_text(),
        )

    def set_speak_state(self, state: str) -> None:
        """Estado do "Testar voz" (chamado pelo SpeechController)."""
        labels = {
            "loading": _("Gerando áudio…"),
            "playing": _("Parar"),
        }
        self._tts_test_button.set_label(labels.get(state, _("Testar voz")))

    # ------------------------------------------------------------------ #
    # Persistência                                                         #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _buffer_text(view: Gtk.TextView) -> str:
        buffer = view.get_buffer()
        start = buffer.get_start_iter()
        end = buffer.get_end_iter()
        return buffer.get_text(start, end, False)

    def _on_close(self, *_args) -> bool:
        self._closed = True
        self.config.api_key = self._api_key_row.get_text()
        self.config.maritaca_api_key = self._maritaca_key_row.get_text()
        self.config.set("site_name", self._site_name_row.get_text().strip())
        #self.config.set("site_url", self._site_url_row.get_text().strip())
        self.config.set("stream", self._stream_row.get_active())
        self.config.set("temperature", round(self._temperature_scale.get_value(), 2))
        # Pelo setter: texto igual ao padrão não é gravado (ver Config).
        self.config.system_prompt = self._buffer_text(self._prompt_view)
        self.config.set("show_tray_icon", self._tray_row.get_active())
        self.config.provider_sort = self._combo_value(
            self._provider_sort_row, _PROVIDER_SORT_OPTIONS
        )

        self.config.privacy_filter = self._combo_value(
            self._privacy_row, _PRIVACY_OPTIONS
        )
        self.config.set("auto_update_models", self._auto_models_row.get_active())

        if self._voice_page is not None:
            self.config.set("tts_show_button", self._tts_button_row.get_active())
            self.config.set("tts_auto_read", self._tts_auto_row.get_active())
            self.config.set("tts_model", self._tts_selected_model)
            self.config.set("tts_voice", self._tts_voice_value())
            self.config.set("tts_speed", round(self._tts_speed_scale.get_value(), 2))
            # Um teste de voz ainda tocando não deve sobreviver à janela.
            if self._speech.is_speaking(self):
                self._speech.stop()

        models_text = self._buffer_text(self._models_view)
        models = [line.strip() for line in models_text.splitlines() if line.strip()]
        if models:
            self.config.models = models

        maritaca_text = self._buffer_text(self._maritaca_models_view)
        maritaca_models = [
            line.strip() for line in maritaca_text.splitlines() if line.strip()
        ]
        if maritaca_models:
            self.config.maritaca_models = maritaca_models

        # O padrão precisa estar entre os modelos que o seletor mostra (os
        # do OpenRouter e os da Maritaca, conforme as chaves configuradas).
        # Lê o valor gravado, não a property, que já corrige sozinha.
        available = self.config.available_models
        stored_default = str(self.config.get("default_model", "") or "").strip()
        if available and stored_default not in available:
            self.config.default_model = available[0]

        self.config.save()
        if self._on_saved is not None:
            self._on_saved()
        return False  # permite o fechamento
