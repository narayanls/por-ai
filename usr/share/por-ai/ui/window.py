"""
Janela principal do POR.ai.

Monta a interface de chat: cabeçalho com seletor de modelo e menu, área de
mensagens rolável, campo de entrada multilinha (Enter envia, Shift+Enter quebra
linha), botão de anexar arquivo e botão enviar/parar.

A privacidade aqui significa: o app é seu, roda localmente e não loga suas
conversas em servidores de terceiros além do próprio OpenRouter (que encaminha
ao provedor do modelo) ou da Maritaca, quando o modelo escolhido é um Sabiá. O conteúdo de arquivos anexados é incluído na mensagem
enviada ao modelo — fica claro na interface quando isso acontece.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date
import unicodedata
from typing import Any, Dict, List, Optional
import gi
import re

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

# Corretor ortográfico (opcional). A libspelling desta versão faz o realce
# via GtkSourceView, então precisamos também do GtkSource. Se qualquer um
# faltar, o app segue funcionando sem correção — sem quebrar a importação.
try:
    gi.require_version("GtkSource", "5")
    from gi.repository import GtkSource

    _HAS_SOURCEVIEW = True
except (ValueError, ImportError):
    GtkSource = None
    _HAS_SOURCEVIEW = False

try:
    gi.require_version("Spelling", "1")
    from gi.repository import Spelling

    _HAS_SPELLING = True
except (ValueError, ImportError):
    Spelling = None
    _HAS_SPELLING = False

from core.assistant import ChatAssistant
from core import file_gen
from core.config import REASONING_EFFORT_CHOICES, Config
from core.maritaca import is_maritaca_model, to_api_id
from core.storage import ConversationStore
from ui.message_row import MessageRow
from ui.preferences import PreferencesWindow
from ui import color_schemes
from ui.theme_window import ThemeWindow
from core.i18n import _, ngettext, spellcheck_language


# Níveis do botão 💭 (esforço de raciocínio): (valor gravado, rótulo curto,
# explicação). Vieram de ui/preferences.py com os mesmos textos, então as
# traduções existentes continuam valendo.
_REASONING_OPTIONS = [
    ("auto", _("Automático"),
     _("Cada modelo usa o próprio padrão — o mais parecido com o chat no navegador.")),
    ("none", _("Desligado"),
     _("Responde sem pensar antes. Mais rápido; pode errar mais em tarefas "
       "complexas. Em modelos que sempre pensam, usa o nível mais leve.")),
    ("minimal", _("Mínimo"), _("Pensa o mínimo possível antes de responder.")),
    ("low", _("Baixo"), _("Pensa pouco: bom equilíbrio entre rapidez e qualidade.")),
    ("medium", _("Médio"), _("Pensa moderadamente antes de responder.")),
    ("high", _("Alto"),
     _("Pensa bastante: melhor para problemas difíceis, mas bem mais lento e caro.")),
]
_REASONING_LABELS = {value: (label, desc) for value, label, desc in _REASONING_OPTIONS}


# --- Contraste do campo de entrada (GtkSource.View) ----------------------
# Cores como tuplas (r, g, b) em 0..1.

def _rgba_to_rgb(rgba) -> tuple:
    return (rgba.red, rgba.green, rgba.blue)


def _rgb_to_hex(rgb) -> str:
    return "#{:02x}{:02x}{:02x}".format(
        *(max(0, min(255, round(c * 255))) for c in rgb)
    )


def _blend_over(fg, alpha: float, bg) -> tuple:
    """Cor resultante de `fg` com opacidade `alpha` sobre `bg`."""
    return tuple(f * alpha + b * (1 - alpha) for f, b in zip(fg, bg))


def _luminance(rgb) -> float:
    """Luminância relativa (WCAG 2)."""
    def lin(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _readable_on(bg, fg, minimum: float = 4.5) -> tuple:
    """Mantém `fg` se for legível sobre `bg`; senão, quase-preto ou branco."""
    if _contrast(bg, fg) >= minimum:
        return fg
    dark, light = (0.12, 0.12, 0.12), (1.0, 1.0, 1.0)
    return dark if _contrast(bg, dark) >= _contrast(bg, light) else light

logger = logging.getLogger(__name__)


# --- Style schemes do GtkSource.View (campo de entrada) ---------------------
#
# O XML de cada scheme é gerado pelo app e gravado no cache do usuário. Na
# abertura ele é aplicado pelo menos duas vezes (ao criar o campo e quando o
# campo aparece na tela), e antes cada aplicação regravava o arquivo e
# forçava o GtkSource a reler TODOS os schemes do sistema. Agora o arquivo só
# é regravado e relido quando o conteúdo de fato mudou (troca de tema claro/
# escuro, do tema do sistema ou do esquema de cores do app).

# XML já gravado nesta sessão, por id de scheme: evita até reler o arquivo.
_SOURCE_SCHEME_XML: Dict[str, str] = {}


def _source_schemes_dir() -> str:
    return os.path.join(GLib.get_user_cache_dir(), "por-ai", "gtksourceview-schemes")


def _load_source_scheme(scheme_id: str, xml: str):
    """Grava (se mudou) o scheme ``scheme_id`` e o devolve do StyleSchemeManager."""
    schemes_dir = _source_schemes_dir()
    manager = GtkSource.StyleSchemeManager.get_default()
    changed = False
    if _SOURCE_SCHEME_XML.get(scheme_id) != xml:
        os.makedirs(schemes_dir, exist_ok=True)
        path = os.path.join(schemes_dir, f"{scheme_id}.xml")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                changed = handle.read() != xml
        except OSError:
            changed = True
        if changed:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(xml)
        _SOURCE_SCHEME_XML[scheme_id] = xml
    if schemes_dir not in (manager.get_search_path() or []):
        # Acrescentar a pasta já faz o manager reescanear na próxima consulta.
        manager.append_search_path(schemes_dir)
    elif changed:
        # O manager só enxerga o conteúdo da última varredura: um arquivo
        # novo ou reescrito exige reescanear, senão o campo de entrada cai no
        # scheme padrão até reiniciar o app.
        manager.force_rescan()
    scheme = manager.get_scheme(scheme_id)
    if scheme is None and not changed:
        # Conteúdo igual ao desta sessão, mas o manager não acha o scheme
        # (ex.: o cache foi limpo por fora com o app aberto): grava de novo
        # e reescaneia.
        os.makedirs(schemes_dir, exist_ok=True)
        with open(os.path.join(schemes_dir, f"{scheme_id}.xml"), "w",
                  encoding="utf-8") as handle:
            handle.write(xml)
        manager.force_rescan()
        scheme = manager.get_scheme(scheme_id)
    return scheme


try:
    from core.updater import UpdateChecker
    from ui.update_dialog import UpdateDialog
    _UPDATE_AVAILABLE = True
except Exception as _exc:  # pylint: disable=broad-except
    logger.warning("Recurso de atualização desativado: %s", _exc, exc_info=True)
    _UPDATE_AVAILABLE = False


APP_VERSION = "0.2.1.0"

# Nomes do ícone do app, em ordem de preferência: "por-ai" (pacote .deb/AUR
# e Flatpak) e o ID do app (instalado pelo Flatpak). O último é um ícone
# simbólico genérico, só para nunca mostrar "imagem ausente".
_APP_ICON_NAMES = ("por-ai", "io.github.narayanls.PorAi", "chat-message-new-symbolic")

# Prompts semi-prontos da tela inicial. Cada um: (emoji, título, descrição,
# texto colocado no campo, precisa de anexo). O texto só PREENCHE o campo —
# nada é enviado sem o usuário revisar e apertar Enter.
_PROMPT_SUGGESTIONS = (
    (
        "📄",
        _("Resumo acadêmico"),
        _("Ideias, argumentos e síntese por capítulo"),
        _("Resuma o texto em anexo. Se houver capítulos ou seções, organize "
          "o resumo por eles e, em cada um, apresente:\n"
          "- a ideia central;\n"
          "- o que é contestado ou posto em oposição a ela, se houver;\n"
          "- os principais argumentos que a sustentam;\n"
          "- os autores citados mais relevantes para a argumentação.\n"
          "Indique a página nas citações diretas. No final, faça uma "
          "síntese em tópicos de cada capítulo."),
        True,
    ),
    (
        "📊",
        _("Criar planilha"),
        _("Tabela .ods com gráfico, pronta para editar"),
        _("Crie uma planilha .ods a partir dos dados abaixo (ou do arquivo "
          "em anexo, se houver). Nomeie as colunas de forma objetiva e clara, "
          "trate os números como valores numéricos e, se os dados "
          "permitirem, inclua um gráfico que ajude a comparar os "
          "resultados.\n\n"
          "Dados ou assunto: {cursor}"),
        False,
    ),
    (
        "🖼️",
        _("Montar apresentação"),
        _("Slides .odp com notas do apresentador"),
        _("Monte uma apresentação de slides com capa, divisórias entre as "
          "partes, tópicos curtos e um slide de encerramento. Use tabela ou "
          "gráfico quando houver dados e escreva nas notas do apresentador o "
          "que falar em cada slide. Se houver arquivo em anexo, use-o como "
          "base.\n\n"
          "Cores: {cursor}\n"
          "Público: \n"
          "Texto para conteúdo: \n"
          "Número de slides: "),
        False,
    ),
    (
        "🐧",
        _("Ajustar configuração"),
        _("Hyprland, Noctalia, Niri e outros"),
        _("Preciso ajustar uma configuração no Linux que estou usando. Se "
          "faltar alguma informação essencial, pergunte antes. Entregue o "
          "arquivo completo, com comentários curtos, e explique como aplicar "
          "e como desfazer. Se eu anexar um arquivo de configuração, altere "
          "só o necessário e mantenha o resto igual.\n\n"
          "Distro: {cursor}\n"
          "Compositor: \n"
          "Shell: \n"
          "O que preciso: "),
        False,
    ),
)

# Marca, dentro do texto de um prompt, onde o cursor deve ficar depois do
# clique (o primeiro campo a preencher). Sem a marca, o cursor vai ao fim.
_PROMPT_CURSOR = "{cursor}"

_CSS = b"""
.message-bubble {
    padding: 10px 12px;
    border-radius: 14px;
}
.message-user {
    background-color: @accent_bg_color;
    color: @accent_fg_color;
}
.message-assistant {
    background-color: @card_bg_color;
}
/* Barra de arquivos gerados no rodape da resposta (ver MessageRow). */
.message-files {
    margin-top: 2px;
    padding-top: 6px;
    border-top: 1px solid alpha(currentColor, 0.12);
}
.message-file button {
    min-height: 24px;
    padding: 2px 8px;
}
.attachment-chip {
    padding: 4px 8px;
    border-radius: 999px;
}
.input-area {
    padding: 8px 12px 12px 12px;
}
.input-area.drop-target {
    outline: 2px dashed @accent_bg_color;
    outline-offset: -2px;
    border-radius: 8px;
}
/* Chips de opcao da area de entrada (web, raciocinio, economia). O
   GtkMenuButton tem um botao interno: o estilo vai nele, e nao no externo. */
button.opt-chip,
menubutton.opt-chip > button {
    min-height: 0;
    min-width: 0;
    margin: 0;
    padding: 4px 14px;
    border-radius: 999px;
    border: 1px solid alpha(currentColor, 0.25);
    background: none;
    box-shadow: none;
    font-weight: 500;
    font-size: 0.9em;
}
menubutton.opt-chip {
    padding: 0;
    border: none;
    background: none;
    box-shadow: none;
}
button.opt-chip:hover,
menubutton.opt-chip > button:hover {
    background: alpha(currentColor, 0.08);
}
button.opt-chip.opt-on,
menubutton.opt-chip.opt-on > button {
    color: @accent_color;
    border-color: alpha(@accent_color, 0.6);
    background: alpha(@accent_bg_color, 0.18);
}
button.opt-chip.opt-on:hover,
menubutton.opt-chip.opt-on > button:hover {
    background: alpha(@accent_bg_color, 0.28);
}
/* Caixa de texto arredondada. O conteudo e recortado nos cantos (ver
   set_overflow em _build_input_area), entao o fundo do GtkSource.View
   acompanha a curva. A borda ganha a cor de destaque com o foco. */
.input-box {
    border-radius: 20px;
    border: 1px solid alpha(currentColor, 0.12);
    transition: border-color 150ms ease-out;
}
.input-box:focus-within {
    border-color: alpha(@accent_color, 0.6);
}
/* Botao de anexar: mesmo contorno arredondado dos chips (Web, Economia),
   em formato de circulo do tamanho do botao enviar. */
button.attach-circle {
    min-width: 36px;
    min-height: 36px;
    padding: 0;
    border-radius: 999px;
    border: 1px solid alpha(currentColor, 0.25);
    background: none;
    box-shadow: none;
}
button.attach-circle:hover {
    background: alpha(currentColor, 0.08);
}
button.attach-circle:active {
    background: alpha(currentColor, 0.14);
}
/* Aviso de modelos pagos/gratuitos na tela inicial. */
.notice-card {
    padding: 10px 14px;
    border-radius: 12px;
    background-color: alpha(@warning_color, 0.10);
    border: 1px solid alpha(@warning_color, 0.25);
}
.notice-card image {
    color: @warning_color;
}
/* Seletor de modelo no cabecalho: contorno arredondado, mesmo estilo dos
   chips da area de entrada (Web, Economia). */
menubutton.model-outline > button {
    padding: 4px 14px;
    border-radius: 999px;
    border: 1px solid alpha(currentColor, 0.25);
    background: none;
    box-shadow: none;
}
menubutton.model-outline > button:hover {
    background: alpha(currentColor, 0.08);
}
menubutton.model-outline > button:checked {
    background: alpha(currentColor, 0.12);
}
/* Bolinha na cor de destaque do tema, dentro do seletor de modelo. O brilho
   suave em volta (box-shadow) deixa a cor mais viva sem aumentar o ponto. */
.model-dot {
    min-width: 8px;
    min-height: 8px;
    border-radius: 999px;
    background-color: @accent_bg_color;
    box-shadow: 0 0 0 2px alpha(@accent_bg_color, 0.22),
                0 0 6px alpha(@accent_bg_color, 0.65);
}
/* Busca da barra lateral: campo fixo, preenchido e arredondado, sem
   contorno (fica com a borda de destaque so quando esta em foco). */
entry.sidebar-search {
    min-height: 34px;
    border-radius: 10px;
    background-color: alpha(currentColor, 0.07);
    box-shadow: none;
    outline-color: alpha(@accent_color, 0.5);
}
entry.sidebar-search:hover {
    background-color: alpha(currentColor, 0.10);
}
entry.sidebar-search image {
    opacity: 0.7;
}
/* Cartoes de prompt semi-pronto na tela inicial. */
button.suggestion-card {
    padding: 12px 16px;
    border-radius: 14px;
    background-color: @card_bg_color;
    border: 1px solid alpha(currentColor, 0.10);
    box-shadow: none;
}
button.suggestion-card:hover {
    background-color: mix(@card_bg_color, @accent_bg_color, 0.08);
    border-color: alpha(@accent_color, 0.40);
}
.suggestion-title {
    font-weight: 600;
}
/* Os cartoes ficam num GtkFlowBox (1 ou 2 colunas, conforme a largura):
   tira o recuo e o realce que o tema poe nos itens do FlowBox. */
flowbox.suggestion-cards > flowboxchild {
    padding: 0;
    background: none;
    outline: none;
}
/* Modo compacto (janela estreita ou baixa, ver _build_ui): cartoes e chips
   um pouco mais justos. */
window.compact-layout button.suggestion-card {
    padding: 10px 14px;
}
window.compact-layout button.opt-chip,
window.compact-layout menubutton.opt-chip > button {
    padding: 4px 10px;
}
window.compact-layout .input-area {
    padding: 6px 8px 8px 8px;
}
.suggestion-emoji {
    font-size: 1.35em;
}
/* Barra lateral em cartao arredondado, solto das bordas da janela. O
   painel por tras fica com a cor do conteudo, para o vao nao aparecer. */
overlay-split-view > widget.sidebar-pane,
.sidebar-pane {
    background-color: @window_bg_color;
    border: none;
    box-shadow: none;
}
.floating-sidebar {
    margin: 8px 4px 8px 8px;
    border-radius: 14px;
    background-color: @sidebar_bg_color;
    border: 1px solid alpha(currentColor, 0.08);
}
/* Botao "Nova conversa" no topo da barra lateral. */
button.new-chat-button {
    min-height: 26px;
    border-radius: 12px;
    font-weight: 600;
}
/* Bolinha pulsante na conversa aberta da barra lateral: mesma cor e brilho
   da bolinha do seletor de modelo, com o brilho "respirando". Com a janela
   sem foco (:backdrop) ela para de pulsar e fica acesa, sem redesenhar a
   tela a toa. Com as animacoes do sistema desligadas, o GTK nao anima. */
.conv-active-dot {
    min-width: 8px;
    min-height: 8px;
    border-radius: 999px;
    background-color: @accent_bg_color;
    box-shadow: 0 0 0 2px alpha(@accent_bg_color, 0.22),
                0 0 6px alpha(@accent_bg_color, 0.65);
    animation: conv-active-pulse 1.8s ease-in-out infinite;
}
.conv-active-dot:backdrop {
    animation: none;
}
/* O parser do GTK nao aceita "0%, 100%" num bloco so: um bloco por etapa. */
@keyframes conv-active-pulse {
    0% {
        opacity: 1;
        box-shadow: 0 0 0 2px alpha(@accent_bg_color, 0.22),
                    0 0 6px alpha(@accent_bg_color, 0.65);
    }
    50% {
        opacity: 0.45;
        box-shadow: 0 0 0 4px alpha(@accent_bg_color, 0.0),
                    0 0 2px alpha(@accent_bg_color, 0.20);
    }
    100% {
        opacity: 1;
        box-shadow: 0 0 0 2px alpha(@accent_bg_color, 0.22),
                    0 0 6px alpha(@accent_bg_color, 0.65);
    }
}
/* Titulos dos grupos de data na lista de conversas. */
.conv-group-label {
    font-size: 0.9em;
    font-weight: 700;
    opacity: 0.55;
    margin: 18px 14px 4px 22px;
}
.conv-group-label.first {
    margin-top: 4px;
}
/* Botoes que aparecem com o mouse sobre uma conversa (renomear, exportar,
   excluir): menores que o padrao, para a linha nao mudar de altura. */
button.conv-action {
    min-width: 28px;
    min-height: 28px;
    padding: 0;
}
/* Linha entre a lista de conversas e o rodape, na cor de destaque e
   recuada 12 px de cada lado (mesma largura do botao e da busca). Substitui
   a sombra que o libadwaita desenha no "undershoot" da lista: o GTK so
   mostra esse elemento quando ha conversas abaixo do fim visivel, entao a
   linha aparece apenas nesse caso. */
toolbarview.floating-sidebar scrolledwindow > undershoot.bottom {
    box-shadow: none;
    background-color: transparent;
    background-image: linear-gradient(to right,
        transparent 12px,
        alpha(@accent_bg_color, 0.5) 12px,
        alpha(@accent_bg_color, 0.5) calc(100% - 12px),
        transparent calc(100% - 12px));
    background-size: 100% 1px;
    background-position: center bottom;
    background-repeat: no-repeat;
}
/* Botao "Importar conversa" no rodape da barra lateral. */
button.sidebar-footer-button {
    min-height: 26px;
    border-radius: 12px;
    background-color: alpha(currentColor, 0.07);
    box-shadow: none;
}
button.sidebar-footer-button:hover {
    background-color: alpha(currentColor, 0.12);
}
.send-circle {
    min-width: 36px;
    min-height: 36px;
    padding: 0;
    border-radius: 999px;
}
"""


class PorAiWindow(Adw.ApplicationWindow):
    MAX_ATTACHMENTS = 8

    # Tamanho preferido ao abrir (telas grandes) e o mínimo aceito pela
    # janela. Com breakpoints, o libadwaita NÃO aumenta a janela até caber o
    # conteúdo: o que passar da largura é cortado. Por isso a interface tem
    # modos mais enxutos (ver _build_ui) em vez de um tamanho mínimo grande.
    DEFAULT_SIZE = (720, 720)
    MIN_SIZE = (360, 420)

    # Modos de layout, ligados pelos breakpoints de _build_ui:
    #   compact-layout → janela estreita (ex.: meia tela em 1366x768 ou
    #                    1280x800) ou baixa: ícone menor na tela inicial,
    #                    cartões em uma coluna e chips mais justos;
    #   narrow-layout  → janela muito estreita: os chips mostram só o emoji
    #                    (o texto completo continua na dica de cada um).
    compact_layout = GObject.Property(type=bool, default=False)
    narrow_layout = GObject.Property(type=bool, default=False)

    def __init__(self, application: Adw.Application, config: Config) -> None:
        super().__init__(application=application)
        self.config = config
        self.assistant = ChatAssistant(config)
        self.store = ConversationStore()
        self._updater = UpdateChecker(APP_VERSION) if _UPDATE_AVAILABLE else None

        # Conversa atual: lista de mensagens com role/content/display.
        # 'content' é o que vai à API (inclui texto de anexos); 'display' é o
        # que aparece na bolha. Para o assistente, ambos são iguais.
        self._messages: List[Dict[str, str]] = []
        self._current_conv_id: Optional[str] = None
        self._created_at: Optional[float] = None
        # Esforço de raciocínio da conversa aberta (botão 💭 ao lado do
        # "Enviar"). É guardado em cada conversa; conversas novas começam
        # com o último nível escolhido, que fica na config.
        self._reasoning_effort: str = self.config.reasoning_effort
        self._reasoning_checks: Dict[str, Gtk.CheckButton] = {}
        self._syncing_reasoning = False
        # Economia de tokens: opcional e guardada por conversa (começa
        # desligada). Ligada, o histórico reenviado ao modelo é compactado
        # (anexos antigos viram avisos; specs de planilhas antigas viram link).
        self._token_saving: bool = False
        # Arquivos aguardando envio na próxima mensagem (até MAX_ATTACHMENTS).
        self._pending_attachments: List[str] = []
        # Bolha do assistente em construção durante o streaming.
        self._streaming_row: Optional[MessageRow] = None
        # Mensagens antigas da conversa aberta que ainda não viraram bolha
        # (ver "Renderização sob demanda"), da mais antiga à mais recente, e
        # o botão "Mostrar mensagens anteriores" no topo da conversa.
        self._older_messages: List[Dict[str, Any]] = []
        self._older_button: Optional[Gtk.Widget] = None
        self._pending_usage: Optional[Dict[str, Any]] = None
        # Acumuladores da resposta em construção, usados só pra renderizar o
        # streaming ao vivo (a fonte de verdade final vem de on_done). São
        # dois porque o raciocínio (quando o modelo/provedor expõe) chega
        # antes do conteúdo final, e mostramos os dois juntos na mesma
        # bolha — o raciocínio destacado como bloco de citação.
        self._streaming_reasoning: str = ""
        self._streaming_content: str = ""
        # Renderização do streaming com frequência limitada: os pedaços que
        # chegam só vão para os acumuladores acima, e um timer redesenha a
        # bolha no máximo ~12x por segundo (ver _schedule_stream_render).
        self._render_source_id: int = 0
        # Momentos (time.monotonic) do início e fim do raciocínio, para
        # mostrar "Pensou por N s" na bolha.
        self._reasoning_started_at: Optional[float] = None
        self._reasoning_ended_at: Optional[float] = None
        # Busca dentro da conversa: lista de ocorrências (bolha, índice
        # local), ocorrências por bolha e a ocorrência selecionada.
        self._chat_search_hits: List[tuple] = []
        self._chat_search_ranges: Dict[MessageRow, List[tuple]] = {}
        self._chat_search_index: int = -1
        self._chat_search_current_row: Optional[MessageRow] = None
        # Provider CSS do esquema de cores ativo (None = tema do sistema).
        self._scheme_provider: Optional[Gtk.CssProvider] = None
        # Balão guia de primeira execução aberto no momento (None = fechado).
        # Só existe um por vez — ver "Guia de primeira execução".
        self._hint: Optional[Gtk.Popover] = None
        # True entre o balão do menu (Preferências/Temas) e o do seletor de
        # modelo, que vem logo depois dele.
        self._model_hint_pending = False
        self._models_fetch_running = False
        self._prefs_open = False
        # Preenchimento da barra lateral em lotes (ver _reload_sidebar): id
        # do callback ocioso pendente e "geração" da recarga em andamento.
        self._sidebar_fill_source: int = 0
        self._sidebar_generation: int = 0
        # Linhas da barra lateral por id de conversa, e a linha que está com
        # a bolinha de "conversa aberta" (ver _update_active_conv_dot).
        self._conv_rows: Dict[str, Gtk.ListBoxRow] = {}
        self._active_dot_row: Optional[Gtk.ListBoxRow] = None
        self.connect("close-request", self._on_close_request)


        self.set_title("POR.ai")
        self.set_size_request(*self.MIN_SIZE)
        self.set_default_size(*self._initial_window_size())

        self._install_css()
        self._apply_color_scheme(
            self.config.get("color_scheme", color_schemes.SYSTEM_SCHEME_ID)
        )
        self._install_actions()
        self._build_ui()

        # Foca o campo de entrada assim que a janela aparecer na tela.
        self.connect("map", lambda *_: self._input_view.grab_focus())

        # Baixa o catálogo de modelos em segundo plano, para a primeira
        # mensagem não ter que esperar por ele (ver prewarm_model_cache).
        GLib.timeout_add_seconds(1, self._prewarm_models)

        # Atualização automática do catálogo (se ligada em Preferências):
        # confere ao abrir e depois a cada hora, porque com o ícone na
        # bandeja o app pode ficar dias aberto sem ser "aberto de novo".
        # A regra das 24h fica em Config.models_update_due.
        GLib.timeout_add_seconds(3, self._maybe_auto_update_models)
        GLib.timeout_add_seconds(60 * 60, self._auto_update_models_tick)

        #Verifica atualizações silenciosamente
        if _UPDATE_AVAILABLE:
            GLib.timeout_add_seconds(5, self._check_update_silently)

        if not self.config.is_configured():
            GLib.idle_add(self._prompt_for_api_key)

    # ------------------------------------------------------------------ #
    # Estilo e ações                                                       #
    # ------------------------------------------------------------------ #

    @classmethod
    def _initial_window_size(cls) -> tuple:
        """Tamanho inicial que cabe no monitor.

        Em 1080p continua 720x720. Em telas baixas (768 ou 800 px de altura)
        desconta a barra do painel e as bordas, para a janela flutuante não
        abrir maior que a área útil. Compositores de tiling (Niri, Hyprland,
        Sway) costumam impor o próprio tamanho; aí o que vale são os modos de
        layout de _build_ui."""
        width, height = cls.DEFAULT_SIZE
        min_w, min_h = cls.MIN_SIZE
        display = Gdk.Display.get_default()
        if display is None:
            return width, height
        try:
            monitors = display.get_monitors()
            # Antes de a janela existir não dá para saber em qual monitor ela
            # vai abrir; usa o menor deles, que é o caso mais apertado.
            geometries = [
                monitors.get_item(i).get_geometry()
                for i in range(monitors.get_n_items())
            ]
        except Exception:  # noqa: BLE001 — tamanho padrão é um bom fallback
            return width, height
        if not geometries:
            return width, height
        screen_w = min(g.width for g in geometries)
        screen_h = min(g.height for g in geometries)
        # Folga para painel/barra superior, decorações e "gaps" do compositor.
        width = max(min_w, min(width, screen_w - 80))
        height = max(min_h, min(height, screen_h - 110))
        return width, height

    def _install_css(self) -> None:
        provider = Gtk.CssProvider()
        css_text = _CSS.decode("utf-8")
        # A assinatura de load_from_* mudou entre versões do GTK4; tentamos as
        # variantes mais novas primeiro e caímos para a antiga se necessário.
        if hasattr(provider, "load_from_string"):
            provider.load_from_string(css_text)  # GTK 4.12+
        else:
            try:
                provider.load_from_data(css_text, -1)
            except TypeError:
                provider.load_from_data(_CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _install_actions(self) -> None:
        actions = {
            "new-chat": self._on_new_chat,
            "refresh-models": self._on_refresh_models,
            "preferences": self._on_preferences,
            "color-scheme": self._on_color_scheme,
            "about": self._on_about,
            "check-update": self._on_check_update,
            "search-chat": self._on_search_chat_action,
            "export-chat": self._on_export_chat,
            "import-chat": self._on_import_chat,
        }
        for name, callback in actions.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
        # Só dá para exportar quando há uma conversa com mensagens aberta.
        self._update_export_action()

    # ------------------------------------------------------------------ #
    # Construção da interface                                              #
    # ------------------------------------------------------------------ #

    def _build_ui(self) -> None:
        # Conteúdo (chat) à direita.
        content_view = Adw.ToolbarView()
        content_view.add_top_bar(self._build_header())
        content_view.add_top_bar(self._build_chat_search_bar())
        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content_box.append(self._build_chat_area())
        content_box.append(self._build_input_area())
        content_view.set_content(content_box)

        # Barra lateral (histórico) à esquerda.
        sidebar = self._build_sidebar()

        # Split view: sidebar + conteúdo, recolhível em telas estreitas.
        self._split_view = Adw.OverlaySplitView()
        self._split_view.set_sidebar(sidebar)
        self._split_view.set_content(content_view)
        self._split_view.set_min_sidebar_width(220)
        self._split_view.set_max_sidebar_width(320)
        self._split_view.set_show_sidebar(True)

        # Liga o botão de alternância da barra de título ao estado da sidebar.
        self._split_view.bind_property(
            "show-sidebar",
            self._sidebar_toggle,
            "active",
            GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.BIDIRECTIONAL,
        )

        # Em janelas estreitas a sidebar vira sobreposição. Sem o setter de
        # "show-sidebar" abaixo, a sidebar continuava com show_sidebar=True
        # (valor padrão) mesmo colapsada, então ela ficava flutuando por
        # cima da área de chat assim que a janela ficasse estreita — o
        # primeiro clique numa mensagem acertava essa sobreposição (ativando
        # uma linha da lista de conversas) em vez do conteúdo, e só o
        # segundo clique chegava de fato na bolha de mensagem.
        #
        # Quando mais de um breakpoint casa, o libadwaita aplica só o ÚLTIMO
        # adicionado — por isso cada um repete os setters dos anteriores, e
        # a ordem vai do menos para o mais restritivo.
        #
        # 0) Baixa: até 760 px de altura (tela de 768/800 px descontada a
        #    barra do painel). Só deixa a tela inicial mais baixa; a barra
        #    lateral mantém a largura normal.
        short = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-height: 760px")
        )
        short.add_setter(self, "compact-layout", True)
        self.add_breakpoint(short)

        # 1) Compacto: janela até 860 px de largura (meia tela em 1366x768,
        #    1280x800 e 1440x900). A barra lateral fica, mas mais estreita, e
        #    o conteúdo passa a caber em ~400 px.
        compact = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 860px")
        )
        compact.add_setter(self, "compact-layout", True)
        compact.add_setter(self._split_view, "min-sidebar-width", 200)
        compact.add_setter(self._split_view, "max-sidebar-width", 240)
        self.add_breakpoint(compact)

        # 2) Estreito: a barra lateral vira sobreposição. 1366 / 2 (~660 px)
        #    ainda cabe com a barra; 1280 / 2 (~620 px) recolhe.
        collapse = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 640px")
        )
        collapse.add_setter(self, "compact-layout", True)
        collapse.add_setter(self._split_view, "collapsed", True)
        collapse.add_setter(self._split_view, "show-sidebar", False)
        self.add_breakpoint(collapse)

        # 3) Muito estreito (ex.: coluna de 1/3 da tela): chips só com emoji,
        #    para a linha Web/💭/Economia não alargar a janela.
        narrow = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 500px")
        )
        narrow.add_setter(self, "compact-layout", True)
        narrow.add_setter(self, "narrow-layout", True)
        narrow.add_setter(self._split_view, "collapsed", True)
        narrow.add_setter(self._split_view, "show-sidebar", False)
        self.add_breakpoint(narrow)

        self.connect("notify::compact-layout", self._on_layout_mode_changed)
        self.connect("notify::narrow-layout", self._on_layout_mode_changed)

        # Toasts cobrem tudo.
        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_child(self._split_view)
        self.set_content(self._toast_overlay)

        # Só as primeiras conversas entram antes de a janela aparecer; o
        # resto é acrescentado em lotes logo depois (ver _reload_sidebar).
        self._reload_sidebar()

    def _on_layout_mode_changed(self, *_args) -> None:
        """Aplica os modos compacto/estreito ligados pelos breakpoints."""
        compact = self.compact_layout
        narrow = self.narrow_layout
        for css_class, active in (
            ("compact-layout", compact),
            ("narrow-layout", narrow),
        ):
            if active:
                self.add_css_class(css_class)
            else:
                self.remove_css_class(css_class)
        # Chips com largura igual ficam bonitos, mas somam 3x o mais largo
        # ("💭 Automático"): no modo compacto cada um usa só o que precisa.
        chips_row = getattr(self, "_chips_row", None)
        if chips_row is not None:
            chips_row.set_homogeneous(not compact)
        self._apply_placeholder_layout()
        self._update_web_search_button()
        self._update_reasoning_button()
        self._update_token_saving_button()

    def _chip_text(self, emoji: str, text: str) -> str:
        """Rótulo de um chip da área de entrada (só o emoji se muito estreito)."""
        if self.narrow_layout:
            return emoji
        return f"{emoji} {text}"

    def _build_header(self) -> Adw.HeaderBar:
        header = Adw.HeaderBar()

        # Botão de mostrar/ocultar a barra lateral.
        self._sidebar_toggle = Gtk.ToggleButton()
        self._sidebar_toggle.set_icon_name("sidebar-show-symbolic")
        self._sidebar_toggle.set_tooltip_text(_("Mostrar/ocultar conversas"))
        header.pack_start(self._sidebar_toggle)

        # Seletor de modelo: MenuButton + Popover próprio com SearchEntry e
        # ListBox. Controle total — sem estados internos do DropDown causando
        # seleções automáticas durante a digitação.
        # available_models junta os modelos do OpenRouter e os da Maritaca,
        # conforme as chaves configuradas (ver Config.available_models).
        self._model_list: List[str] = list(self.config.available_models)
        self._selected_model_id: Optional[str] = self.config.default_model

        self._model_button = Gtk.MenuButton()
        self._model_button.set_tooltip_text(_("Selecionar modelo"))
        self._model_button.add_css_class("model-outline")
        # Conteúdo próprio (bolinha na cor de destaque + nome do modelo), em
        # vez de set_label: assim a bolinha fica dentro do contorno. A seta
        # do menu continua aparecendo por causa de always_show_arrow.
        model_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        model_dot = Gtk.Box()
        model_dot.add_css_class("model-dot")
        model_dot.set_valign(Gtk.Align.CENTER)
        model_content.append(model_dot)
        self._model_label = Gtk.Label()
        self._model_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._model_label.set_max_width_chars(32)
        model_content.append(self._model_label)
        self._model_button.set_child(model_content)
        self._model_button.set_always_show_arrow(True)
        self._set_model_button_label(self._selected_model_id)
        self._model_popover = self._build_model_popover()
        self._model_button.set_popover(self._model_popover)
        header.set_title_widget(self._model_button)

        # "Nova conversa" fica no topo da barra lateral (ver _build_sidebar);
        # com a barra oculta, continua no menu e no atalho Ctrl+N.

        # Menu principal.
        menu = Gio.Menu()
        menu.append(_("Nova conversa"), "win.new-chat")
        menu.append(_("Exportar conversa…"), "win.export-chat")
        menu.append(_("Importar conversa…"), "win.import-chat")
        menu.append(_("Atualizar modelos"), "win.refresh-models")
        menu.append(_("Preferências"), "win.preferences")
        menu.append(_("Temas"), "win.color-scheme")
        menu.append(_("Sobre o POR.ai"), "win.about")
        menu.append(_("Verificar atualizações"), "win.check-update")

        menu_button = Gtk.MenuButton()
        menu_button.set_icon_name("open-menu-symbolic")
        menu_button.set_menu_model(menu)
        menu_button.set_tooltip_text(_("Menu"))
        header.pack_end(menu_button)
        # Guardado para ancorar os balões de primeira execução (ver
        # _show_hint). O balão some sozinho quando o menu é aberto e, se
        # ainda faltar o balão do seletor de modelo, ele vem quando o menu
        # fechar.
        self._menu_button = menu_button
        menu_popover = menu_button.get_popover()
        if menu_popover is not None:
            menu_popover.connect("map", self._dismiss_hint)
            menu_popover.connect("closed", self._on_menu_popover_closed)

        # Busca dentro da conversa aberta (Ctrl+F). Fica à esquerda do menu.
        self._chat_search_button = Gtk.ToggleButton()
        self._chat_search_button.set_icon_name("edit-find-symbolic")
        self._chat_search_button.set_tooltip_text(_("Buscar nesta conversa (Ctrl+F)"))
        header.pack_end(self._chat_search_button)

        # Exportar e importar saíram do cabeçalho: exportar fica em cada
        # conversa da barra lateral (botões que aparecem com o mouse) e
        # importar no rodapé da barra. Os dois continuam no menu principal.

        return header

    def _build_sidebar(self) -> Gtk.Widget:
        view = Adw.ToolbarView()
        # Barra lateral como um cartão arredondado, solto das bordas da
        # janela (ver .floating-sidebar no CSS). O recorte deixa o cabeçalho
        # e a lista dentro dos cantos arredondados.
        view.add_css_class("floating-sidebar")
        view.set_overflow(Gtk.Overflow.HIDDEN)

        # Topo da barra lateral: botão "Nova conversa" no lugar do título
        # "Conversas". Fica fora de um Adw.HeaderBar de propósito: o
        # cabeçalho tem margens internas que mudam de tema para tema, e aqui
        # o botão usa as MESMAS margens do campo de busca logo abaixo, para
        # os dois terem sempre a mesma largura.
        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        top.set_margin_top(10)
        top.set_margin_bottom(8)

        # Botões da janela do lado esquerdo (fechar/minimizar), para quem usa
        # esse layout. Fica oculto quando o lado esquerdo não tem botões.
        start_controls = Gtk.WindowControls(side=Gtk.PackType.START)
        start_controls.set_halign(Gtk.Align.START)
        start_controls.set_margin_start(6)
        start_controls.bind_property(
            "empty", start_controls, "visible",
            GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.INVERT_BOOLEAN,
        )
        top.append(start_controls)

        new_button = Gtk.Button()
        new_button.set_child(
            Adw.ButtonContent(icon_name="list-add-symbolic", label=_("Nova conversa"))
        )
        new_button.set_tooltip_text(_("Nova conversa") + " (Ctrl+N)")
        new_button.set_action_name("win.new-chat")
        new_button.add_css_class("suggested-action")
        new_button.add_css_class("new-chat-button")
        new_button.set_hexpand(True)
        new_button.set_margin_start(12)
        new_button.set_margin_end(12)
        top.append(new_button)

        # WindowHandle: arrastar pelo topo da barra lateral continua movendo
        # a janela, como acontecia com o cabeçalho.
        handle = Gtk.WindowHandle()
        handle.set_child(top)
        view.add_top_bar(handle)

        # Campo de busca sempre visível logo abaixo do título, em vez do
        # botão que mostrava/escondia uma Gtk.SearchBar. Esc limpa o campo.
        self._sidebar_search_entry = Gtk.SearchEntry()
        # Reaproveita o texto "Buscar conversas", que já tem tradução.
        self._sidebar_search_entry.set_placeholder_text(_("Buscar conversas") + "…")
        self._sidebar_search_entry.set_hexpand(True)
        self._sidebar_search_entry.add_css_class("sidebar-search")
        self._sidebar_search_entry.set_margin_start(12)
        self._sidebar_search_entry.set_margin_end(12)
        self._sidebar_search_entry.set_margin_top(2)
        self._sidebar_search_entry.set_margin_bottom(8)
        self._sidebar_search_entry.connect(
            "search-changed", self._on_sidebar_search_changed
        )
        self._sidebar_search_entry.connect(
            "stop-search",
            lambda entry: entry.set_text(""),
        )
        view.add_top_bar(self._sidebar_search_entry)

        self._sidebar_search_text = ""

        self._conv_list = Gtk.ListBox()
        self._conv_list.add_css_class("navigation-sidebar")
        self._conv_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._conv_list.connect("row-activated", self._on_conv_activated)
        self._conv_list.set_filter_func(self._filter_conv_row)
        # Títulos de grupo por data ("Hoje", "Ontem", "27 de novembro").
        self._conv_list.set_header_func(self._conv_list_header)
        # Digitar com a lista em foco leva o texto direto para a busca.
        self._sidebar_search_entry.set_key_capture_widget(self._conv_list)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(self._conv_list)
        view.set_content(scroller)

        # Rodapé: importar conversa (o resultado aparece nesta lista).
        import_button = Gtk.Button()
        import_button.set_child(
            Adw.ButtonContent(
                icon_name="document-open-symbolic", label=_("Importar conversa")
            )
        )
        import_button.set_action_name("win.import-chat")
        import_button.add_css_class("sidebar-footer-button")
        import_button.set_margin_start(12)
        import_button.set_margin_end(12)
        import_button.set_margin_top(6)
        import_button.set_margin_bottom(10)
        view.add_bottom_bar(import_button)
        return view

    @staticmethod
    def _conv_group(epoch) -> tuple:
        """(chave, rótulo) do grupo de data de uma conversa."""
        if not epoch:
            return (0, _("Sem data"))
        day = date.fromtimestamp(float(epoch))
        today = date.today()
        delta = (today - day).days
        if delta <= 0:
            return (today.toordinal(), _("Hoje"))
        if delta == 1:
            return (day.toordinal(), _("Ontem"))
        moment = GLib.DateTime.new_from_unix_local(int(epoch))
        if day.year == today.year:
            # TRANSLATORS: formato do GLib para o grupo de conversas
            # (ex.: "%B %-d" em inglês).
            label = moment.format(_("%-d de %B"))
        else:
            # TRANSLATORS: idem, com o ano (ex.: "%B %-d, %Y" em inglês).
            label = moment.format(_("%-d de %B de %Y"))
        return (day.toordinal(), label or day.isoformat())

    @staticmethod
    def _conv_time(epoch) -> str:
        if not epoch:
            return ""
        return time.strftime("%H:%M", time.localtime(float(epoch)))

    @staticmethod
    def _conv_list_header(row: Gtk.ListBoxRow, before: Optional[Gtk.ListBoxRow]) -> None:
        """Põe o título do grupo acima da primeira conversa de cada data.

        O GtkListBox considera só as linhas visíveis, então a busca por nome
        mantém os títulos certos para o que sobrou na lista."""
        key = getattr(row, "_group_key", None)
        if before is not None and getattr(before, "_group_key", None) == key:
            row.set_header(None)
            return
        label = Gtk.Label(label=getattr(row, "_group_label", ""), xalign=0.0)
        label.add_css_class("conv-group-label")
        if before is None:
            label.add_css_class("first")
        row.set_header(label)

    def _on_sidebar_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._sidebar_search_text = entry.get_text().strip().lower()
        self._conv_list.invalidate_filter()

    def _filter_conv_row(self, row: Gtk.ListBoxRow) -> bool:
        if not self._sidebar_search_text:
            return True
        title = getattr(row, "_search_title", "")
        return self._sidebar_search_text in title

    def _build_chat_area(self) -> Gtk.Widget:
        self._messages_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._messages_box.set_margin_top(8)
        self._messages_box.set_margin_bottom(8)
        self._messages_box.set_valign(Gtk.Align.START)

        self._scroller = Gtk.ScrolledWindow()
        self._scroller.set_policy(
            Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC
        )
        self._scroller.set_vexpand(True)
        self._scroller.set_child(self._messages_box)


        viewport = self._scroller.get_child()
        if isinstance(viewport, Gtk.Viewport) and hasattr(viewport, "set_scroll_to_focus"):
            viewport.set_scroll_to_focus(False)

        self._user_selecting = False
        click_gesture = Gtk.GestureClick()
        click_gesture.set_button(0)  # qualquer botão
        click_gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click_gesture.connect("pressed", lambda *_: setattr(self, "_user_selecting", True))
        click_gesture.connect("released", lambda *_: setattr(self, "_user_selecting", False))
        click_gesture.connect("stopped", lambda *_: setattr(self, "_user_selecting", False))
        self._scroller.add_controller(click_gesture)
        # Chegou ao topo: mostra mais mensagens antigas (se houver).
        self._scroller.connect("edge-reached", self._on_scroll_edge_reached)

        # Mensagem de boas-vindas.
        self._show_placeholder()
        return self._scroller

    def _build_input_area(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.add_css_class("input-area")
        self._input_area_widget = outer

        # Suporte a arrastar-e-soltar arquivos direto na área de entrada.
        file_drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        file_drop.connect("drop", self._on_files_dropped)
        file_drop.connect("enter", self._on_drop_enter)
        file_drop.connect("leave", self._on_drop_leave)
        outer.add_controller(file_drop)

        # Barra de chips de anexo (FlowBox: quebra linha quando há vários).
        self._attachment_bar = Gtk.FlowBox()
        self._attachment_bar.set_selection_mode(Gtk.SelectionMode.NONE)
        # Até 3 chips por linha: com 6 anexos ficam duas linhas, em vez de
        # uma linha só larga demais para janelas estreitas.
        self._attachment_bar.set_max_children_per_line(3)
        self._attachment_bar.set_column_spacing(6)
        self._attachment_bar.set_row_spacing(6)
        self._attachment_bar.set_visible(False)
        outer.append(self._attachment_bar)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.set_valign(Gtk.Align.END)

        attach_button = Gtk.Button()
        attach_button.set_icon_name("mail-attachment-symbolic")
        attach_button.set_tooltip_text(
            _("Anexar arquivos — até {max}").format(max=self.MAX_ATTACHMENTS)
            + " (pdf, odt, ods, odp, xlsx, txt, md, csv, json, py, rs, toml, kdl, lua, sh, bash, fish, css, "
            "html, htm, svg, png, jpg, webp)"
        )
        attach_button.add_css_class("attach-circle")
        attach_button.set_valign(Gtk.Align.END)
        attach_button.connect("clicked", self._on_attach)
        row.append(attach_button)

        # Campo de entrada multilinha.
        # Usa GtkSource.View quando disponível — é o que a libspelling desta
        # versão exige para o sublinhado inline. É subclasse de Gtk.TextView,
        # então o resto do código (margens, wrap, controllers) não muda.
        if _HAS_SOURCEVIEW:
            self._input_view = GtkSource.View()
        else:
            self._input_view = Gtk.TextView()
        self._input_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        if _HAS_SOURCEVIEW:
            # O GtkSource.View traz um "style scheme" próprio (claro por
            # padrão), que ignora o tema do GTK e deixa o fundo branco.
            # Sincronizamos com o modo claro/escuro do sistema.
            self._apply_source_style_scheme()
            style_manager = Adw.StyleManager.get_default()
            # O sinal chega antes de o GTK recalcular o CSS do novo modo;
            # adiar para o idle evita ler as cores do modo anterior.
            style_manager.connect(
                "notify::dark",
                lambda *_: self._schedule_source_style_scheme(),
            )
            # No KDE Plasma o modo escuro chega pelo portal depois da criação
            # da janela: reaplica quando o campo já estiver com o CSS final.
            self._input_view.connect(
                "map", lambda *_: self._schedule_source_style_scheme()
            )
        self._input_view.set_accepts_tab(False)
        self._input_view.set_top_margin(8)
        self._input_view.set_bottom_margin(8)
        # Margens laterais maiores: com os cantos arredondados, o texto
        # não pode encostar na curva.
        self._input_view.set_left_margin(14)
        self._input_view.set_right_margin(14)

        # Corretor ortográfico (sublinhado vermelho + sugestões no botão direito).
        self._setup_spellcheck()

        # Move o cursor de texto para debaixo do ponteiro ANTES do menu de
        # contexto abrir. Sem isso, no primeiro clique direito a libspelling
        # ainda não "vê" a palavra sob o ponteiro e não mostra sugestões —
        # obrigando o usuário a clicar duas vezes / trocar de idioma.
        if _HAS_SOURCEVIEW:
            right_click = Gtk.GestureClick()
            right_click.set_button(Gdk.BUTTON_SECONDARY)
            # Fase CAPTURE: roda antes do handler interno que abre o menu.
            right_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            right_click.connect("pressed", self._on_input_right_click)
            self._input_view.add_controller(right_click)

        text_file_drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        text_file_drop.connect("drop", self._on_files_dropped)
        text_file_drop.connect("enter", self._on_drop_enter)
        text_file_drop.connect("leave", self._on_drop_leave)
        self._input_view.add_controller(text_file_drop)

        key_controller = Gtk.EventControllerKey()
        key_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_controller.connect("key-pressed", self._on_input_key)
        self._input_view.add_controller(key_controller)

        input_scroller = Gtk.ScrolledWindow()
        input_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        input_scroller.set_min_content_height(74)
        input_scroller.set_max_content_height(180)
        input_scroller.set_propagate_natural_height(True)
        input_scroller.set_hexpand(True)
        input_scroller.set_child(self._input_view)
        input_scroller.add_css_class("card")
        input_scroller.add_css_class("input-box")
        # Recorta o conteúdo nos cantos arredondados do cartão.
        input_scroller.set_overflow(Gtk.Overflow.HIDDEN)
        # Coluna do campo: chips em cima (alinhados ao início do campo) e o
        # campo embaixo.
        input_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        input_column.set_hexpand(True)
        input_column.append(input_scroller)
        row.append(input_column)

        # Opções em chips, numa linha acima do campo (pesquisa na web,
        # raciocínio e economia); o botão enviar fica sozinho, redondo, ao
        # lado do campo.
        chips_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        chips_row.set_halign(Gtk.Align.START)
        # Homogêneo só em janelas largas (ver _on_layout_mode_changed).
        chips_row.set_homogeneous(not self.compact_layout)
        self._chips_row = chips_row

        # Pesquisa na web — vale só para a PRÓXIMA mensagem. Fica aqui, e
        # não em Preferências, de propósito: a busca tem custo extra, e uma
        # opção "esquecida ligada" gastaria créditos em toda conversa. O
        # botão volta a desligar sozinho depois de cada envio.
        self._web_search_button = Gtk.ToggleButton()
        self._web_search_button.set_label(self._chip_text("🌐", _("Web")))
        self._web_search_button.add_css_class("opt-chip")
        self._web_search_button.set_valign(Gtk.Align.END)
        self._web_search_button.connect("toggled", self._on_web_search_toggled)
        self._update_web_search_button()
        chips_row.append(self._web_search_button)

        # Esforço de raciocínio — fica aqui, e não em Preferências, para dar
        # para trocar no meio do trabalho. Diferente da pesquisa na web, a
        # escolha não volta sozinha: é guardada na conversa (ver
        # _set_reasoning_effort).
        self._reasoning_button = Gtk.MenuButton()
        self._reasoning_button.add_css_class("opt-chip")
        self._reasoning_button.set_valign(Gtk.Align.END)
        self._reasoning_button.set_direction(Gtk.ArrowType.UP)
        self._reasoning_button.set_popover(self._build_reasoning_popover())
        self._update_reasoning_button()
        chips_row.append(self._reasoning_button)

        self._send_button = Gtk.Button()
        self._send_button.set_icon_name("send-to-symbolic")
        self._send_button.set_tooltip_text(_("Enviar (Enter)"))
        self._send_button.add_css_class("suggested-action")
        self._send_button.add_css_class("send-circle")
        self._send_button.set_valign(Gtk.Align.END)
        self._send_button.connect("clicked", self._on_send_clicked)
        row.append(self._send_button)

        # Economia de tokens — vale para a conversa inteira (ver
        # _set_token_saving), por isso não desliga sozinha como a pesquisa.
        self._token_saving_button = Gtk.ToggleButton()
        self._token_saving_button.set_label(self._chip_text("🪙", _("Economia")))
        self._token_saving_button.add_css_class("opt-chip")
        self._token_saving_button.set_valign(Gtk.Align.END)
        self._token_saving_button.connect("toggled", self._on_token_saving_toggled)
        self._update_token_saving_button()
        chips_row.append(self._token_saving_button)

        input_column.prepend(chips_row)
        outer.append(row)
        return outer

    _syncing_token_saving = False

    def _on_token_saving_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._syncing_token_saving:
            return
        self._set_token_saving(button.get_active())

    def _set_token_saving(self, value: bool) -> None:
        self._token_saving = bool(value)
        # Conversa já salva: grava na hora, sem mudar a ordem da lista.
        # Conversa nova vai com o valor no primeiro _persist.
        if self._current_conv_id is not None:
            self.store.update_fields(
                self._current_conv_id, {"token_saving": self._token_saving}
            )
        self._update_token_saving_button()

    def _update_token_saving_button(self) -> None:
        """Sincroniza o botão 🪙 com o estado da conversa e destaca-o
        enquanto a economia estiver ligada."""
        if not hasattr(self, "_token_saving_button"):
            return  # ainda montando a interface
        button = self._token_saving_button
        button.set_label(self._chip_text("🪙", _("Economia")))
        self._syncing_token_saving = True
        try:
            if button.get_active() != self._token_saving:
                button.set_active(self._token_saving)
        finally:
            self._syncing_token_saving = False
        if self._token_saving:
            button.add_css_class("opt-on")
            button.set_tooltip_text(
                _("Economia de tokens LIGADA nesta conversa: anexos e planilhas "
                  "antigos são omitidos do histórico enviado ao modelo. "
                  "Clique para desligar.")
            )
        else:
            button.remove_css_class("opt-on")
            button.set_tooltip_text(
                _("Economizar tokens nesta conversa: omite anexos e planilhas "
                  "antigos do histórico (o modelo pode não lembrar deles)")
            )

    def _on_web_search_toggled(self, _button: Gtk.ToggleButton) -> None:
        self._update_web_search_button()

    def _update_web_search_button(self) -> None:
        """Destaca o botão (cor de destaque) enquanto a pesquisa estiver
        ligada, para não passar despercebido antes de enviar.

        A pesquisa é executada pelo OpenRouter; com um modelo da Maritaca o
        botão fica desligado e desativado."""
        if not hasattr(self, "_web_search_button"):
            return  # ainda montando a interface
        button = self._web_search_button
        button.set_label(self._chip_text("🌐", _("Web")))
        if is_maritaca_model(self._current_model()):
            if button.get_active():
                button.set_active(False)  # dispara "toggled" e volta aqui
                return
            button.remove_css_class("opt-on")
            button.set_sensitive(False)
            button.set_tooltip_text(
                _("A pesquisa na web só está disponível nos modelos do OpenRouter.")
            )
            return
        button.set_sensitive(True)
        if button.get_active():
            button.add_css_class("opt-on")
            button.set_tooltip_text(
                _("Pesquisa na web LIGADA para a próxima mensagem "
                  "(tem custo extra no OpenRouter). Clique para desligar.")
            )
        else:
            button.remove_css_class("opt-on")
            button.set_tooltip_text(
                _("Pesquisar na web nesta mensagem e mostrar as fontes "
                  "(custo extra; desliga sozinho após o envio)")
            )

    # ------------------------------------------------------------------ #
    # Esforço de raciocínio (botão 💭, guardado em cada conversa)          #
    # ------------------------------------------------------------------ #

    def _build_reasoning_popover(self) -> Gtk.Popover:
        popover = Gtk.Popover()

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        title = Gtk.Label(label=_("Esforço de raciocínio"), xalign=0)
        title.add_css_class("heading")
        box.append(title)

        caption = Gtk.Label(
            label=_("Guardado nesta conversa. Conversas novas começam com o "
                    "último nível escolhido."),
            xalign=0,
            wrap=True,
        )
        caption.add_css_class("dim-label")
        caption.add_css_class("caption")
        box.append(caption)

        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        listbox.add_css_class("boxed-list")
        group: Optional[Gtk.CheckButton] = None
        for value, label, description in _REASONING_OPTIONS:
            check = Gtk.CheckButton()
            check.set_valign(Gtk.Align.CENTER)
            if group is None:
                group = check
            else:
                check.set_group(group)  # vira botão de rádio
            check.connect("toggled", self._on_reasoning_check_toggled, value)
            self._reasoning_checks[value] = check

            row = Adw.ActionRow()
            row.set_use_markup(False)
            row.set_title(label)
            row.set_subtitle(description)
            row.add_prefix(check)
            row.set_activatable_widget(check)
            listbox.append(row)
        box.append(listbox)

        # A largura fixa faz as explicações quebrarem linha em vez de
        # esticarem o balão pela janela inteira.
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_width(340)
        scroller.set_max_content_height(560)
        scroller.set_propagate_natural_height(True)
        scroller.set_child(box)
        popover.set_child(scroller)
        return popover

    def _on_reasoning_check_toggled(self, check: Gtk.CheckButton, value: str) -> None:
        # Num grupo de rádio, o botão que desliga também emite "toggled".
        if self._syncing_reasoning or not check.get_active():
            return
        self._set_reasoning_effort(value)
        GLib.idle_add(self._dismiss_reasoning_popover)

    def _dismiss_reasoning_popover(self) -> bool:
        self._reasoning_button.popdown()
        self._input_view.grab_focus()
        return False  # chamado via GLib.idle_add: não reagendar

    def _set_reasoning_effort(self, value: str) -> None:
        if value not in REASONING_EFFORT_CHOICES:
            value = "auto"
        self._reasoning_effort = value
        # Vira o ponto de partida das conversas novas.
        self.config.reasoning_effort = value
        self.config.save()
        # Conversa já salva: grava na hora, sem esperar a próxima mensagem
        # (e sem mudar a ordem da lista lateral). Conversa nova ainda não
        # tem arquivo; o valor vai junto no primeiro _persist.
        if self._current_conv_id is not None:
            self.store.update_fields(
                self._current_conv_id, {"reasoning_effort": value}
            )
        self._update_reasoning_button()

    def _update_reasoning_button(self) -> None:
        """Mostra o nível da conversa no botão e marca a opção no balão.

        Com um modelo da Maritaca que não seja S5 (só ele aceita o ajuste), de imagem ou que (pelo catálogo) não
        pensa, o botão fica desativado — mas a escolha da conversa é
        mantida."""
        if not hasattr(self, "_reasoning_button"):
            return  # ainda montando a interface
        effort = self._reasoning_effort
        label, description = _REASONING_LABELS.get(
            effort, _REASONING_LABELS["auto"]
        )
        self._reasoning_button.set_label(self._chip_text("💭", label))
        # Destaca o chip quando o nível foi escolhido de fato (≠ Automático).
        if effort == "auto":
            self._reasoning_button.remove_css_class("opt-on")
        else:
            self._reasoning_button.add_css_class("opt-on")

        self._syncing_reasoning = True
        try:
            check = self._reasoning_checks.get(effort)
            if check is not None and not check.get_active():
                check.set_active(True)
        finally:
            self._syncing_reasoning = False

        model = self._current_model() or ""
        supports = self.assistant.model_supports_reasoning(model)
        maritaca = is_maritaca_model(model)
        if maritaca and not supports:
            reason = _("Na API da Maritaca, só o S5 permite ajustar o raciocínio.")
        elif self.assistant._is_image_model(model):
            reason = _("Modelos de geração de imagem não usam esforço de "
                       "raciocínio.")
        elif supports is False:
            reason = _("Este modelo não permite ajustar o raciocínio.")
        else:
            reason = None
        self._reasoning_button.set_sensitive(reason is None)
        if reason:
            tooltip = reason
        else:
            tooltip = _("Esforço de raciocínio nesta conversa: {level}. {description}").format(
                level=label, description=description
            )
            if maritaca:
                # A API da Maritaca não devolve o raciocínio do S5: o bloco
                # 💭 não aparece, só a resposta demora mais.
                tooltip += " " + _("O S5 pensa sem mostrar o raciocínio, só a resposta.")
        self._reasoning_button.set_tooltip_text(tooltip)

    def _schedule_source_style_scheme(self) -> None:
        """Reaplica o style scheme no próximo ciclo ocioso (CSS já atualizado)."""
        def run():
            self._apply_source_style_scheme()
            return False  # GLib.idle_add: não repetir

        GLib.idle_add(run)

    def _apply_source_style_scheme(self, scheme_id: Optional[str] = None) -> None:
        """Escolhe um style scheme do GtkSource que combine com o tema.
        """
        if not _HAS_SOURCEVIEW:
            return

        if scheme_id is None:
            scheme_id = self.config.get("color_scheme", color_schemes.SYSTEM_SCHEME_ID)
        # Tema interno do POR-ai: XML casado com a paleta    
        if scheme_id and scheme_id != color_schemes.SYSTEM_SCHEME_ID:
            custom_scheme = self._install_custom_source_scheme(scheme_id)
            if custom_scheme is not None:
                self._input_view.get_buffer().set_style_scheme(custom_scheme)
                return

        # "system": deriva do tema GTK atual (Noctalia, Adwaita, etc.).
        system_scheme = self._install_system_source_scheme()
        if system_scheme is not None:
            self._input_view.get_buffer().set_style_scheme(system_scheme)
            return

        # Último recurso: schemes padrão do GtkSource.
        try:
            manager = GtkSource.StyleSchemeManager.get_default()
            is_dark = Adw.StyleManager.get_default().get_dark()
            # Preferências por modo; o primeiro que existir é usado.
            prefer = (
                ["Adwaita-dark", "classic-dark", "solarized-dark", "cobalt"]
                if is_dark
                else ["Adwaita", "classic", "solarized-light"]
            )
            scheme = None
            for name in prefer:
                scheme = manager.get_scheme(name)
                if scheme is not None:
                    break
            if scheme is not None:
                self._input_view.get_buffer().set_style_scheme(scheme)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Esquema de estilo indisponível: %r", exc)

    def _install_system_source_scheme(self):
        """Gera um GtkSource.StyleScheme a partir das cores resolvidas do tema
        GTK atual. Faz o campo de entrada seguir o tema do sistema (Noctalia,
        Adwaita, qualquer tema que redefina as cores nomeadas do libadwaita)."""
        if not _HAS_SOURCEVIEW:
            return None
        try:
            ctx = self._input_view.get_style_context()
            ok_bg, bg_rgba = ctx.lookup_color("card_bg_color")
            ok_fg, fg_rgba = ctx.lookup_color("view_fg_color")
            ok_accent, accent_rgba = ctx.lookup_color("accent_bg_color")
            ok_accent_fg, accent_fg_rgba = ctx.lookup_color("accent_fg_color")
            if not (ok_bg and ok_fg):
                return None

            bg_rgb = _rgba_to_rgb(bg_rgba)
            if bg_rgba.alpha < 1.0:
                # card_bg_color do Adwaita escuro é translúcido (branco com
                # 8% de opacidade). Sem mesclar com o fundo da janela, o
                # campo de entrada ficava branco puro no modo escuro.
                ok_win, win_rgba = ctx.lookup_color("window_bg_color")
                base = _rgba_to_rgb(win_rgba) if ok_win else (0.14, 0.14, 0.14)
                bg_rgb = _blend_over(bg_rgb, bg_rgba.alpha, base)
            # view_fg_color costuma ter transparência (ex.: rgba(0,0,0,0.8));
            # mistura com o fundo para obter a cor que de fato aparece.
            fg_rgb = _blend_over(_rgba_to_rgb(fg_rgba), fg_rgba.alpha, bg_rgb)
            # Fundo e texto vêm de cores nomeadas diferentes e nada garante
            # que combinem (no KDE Plasma já saiu texto branco em fundo
            # branco). Se o contraste for ruim, usa preto ou branco.
            fg_rgb = _readable_on(bg_rgb, fg_rgb)

            bg = _rgb_to_hex(bg_rgb)
            fg = _rgb_to_hex(fg_rgb)
            if ok_accent:
                accent_rgb = _rgba_to_rgb(accent_rgba)
                accent = _rgb_to_hex(accent_rgb)
                accent_fg_rgb = (
                    _rgba_to_rgb(accent_fg_rgba) if ok_accent_fg else bg_rgb
                )
                accent_fg = _rgb_to_hex(_readable_on(accent_rgb, accent_fg_rgb))
            else:
                accent, accent_fg = fg, bg
            logger.debug(
                "Scheme do sistema: bg=%s fg=%s (lido %s)",
                bg, fg, fg_rgba.to_string(),
            )

            xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<style-scheme id="porai-system" name="POR.ai — Sistema" version="1.0">
  <author>POR.ai</author>
  <_description>Gerado a partir das cores do tema GTK atual.</_description>
  <style name="text" foreground="{fg}" background="{bg}"/>
  <style name="selection" foreground="{accent_fg}" background="{accent}"/>
  <style name="selection-unfocused" foreground="{accent_fg}" background="{accent}"/>
  <style name="cursor" foreground="{fg}"/>
  <style name="secondary-cursor" foreground="{fg}"/>
  <style name="current-line" background="{bg}"/>
  <style name="current-line-number" foreground="{fg}" background="{bg}"/>
  <style name="line-numbers" foreground="{fg}" background="{bg}"/>
  <style name="draw-spaces" foreground="{fg}"/>
  <style name="background-pattern" background="{bg}"/>
  <style name="right-margin" foreground="{fg}" background="{bg}"/>
</style-scheme>
"""
            return _load_source_scheme("porai-system", xml)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Falha ao gerar scheme do sistema: %r", exc)
            return None

    def _install_custom_source_scheme(self, scheme_id: str):
        """Grava (se preciso) e retorna o GtkSource.StyleScheme do esquema
        de cores `scheme_id`, ou None se algo falhar."""
        if not _HAS_SOURCEVIEW:
            return None
        xml = color_schemes.build_sourceview_scheme_xml(scheme_id)
        if xml is None:
            return None
        try:
            return _load_source_scheme(
                color_schemes.sourceview_scheme_id(scheme_id), xml
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Falha ao instalar style scheme personalizado: %r", exc)
            return None

    def _on_input_right_click(self, gesture, _n_press, x, y) -> None:
        """Posiciona o caret sob o ponteiro no clique direito.

        Assim a libspelling encontra a palavra logo no primeiro clique e já
        exibe as sugestões, sem exigir um segundo clique ou troca de idioma.
        """
        view = self._input_view
        # Converte a coordenada do widget para coordenada de buffer.
        bx, by = view.window_to_buffer_coords(
            Gtk.TextWindowType.WIDGET, int(x), int(y)
        )
        result = view.get_iter_at_location(bx, by)
        # get_iter_at_location retorna (ok, iter) no GTK4.
        text_iter = result[1] if isinstance(result, tuple) else result
        if text_iter is not None:
            view.get_buffer().place_cursor(text_iter)

    def _setup_spellcheck(self) -> None:
        """Liga o corretor ortográfico (libspelling) ao campo de entrada.

        Faz o sublinhado vermelho inline e adiciona as sugestões ao menu de
        contexto (botão direito). Silencioso e sem efeito se a libspelling
        não estiver disponível.
        """
        if not (_HAS_SPELLING and _HAS_SOURCEVIEW):
            return
        try:
            provider = Spelling.Provider.get_default()

            # Cria o checker no idioma da interface (pt_BR, en_US, es_ES…).
            # NÃO mascaramos falha em silêncio: logamos para saber se o
            # dicionário não foi encontrado.
            spell_lang = spellcheck_language()
            checker = None
            try:
                checker = Spelling.Checker.new(provider, spell_lang)
                lang = checker.get_language() if checker is not None else None
                logger.debug("Corretor %s criado; idioma=%r", spell_lang, lang)
            except Exception as exc:  # noqa: BLE001
                logger.info("Falha ao criar corretor %s: %r", spell_lang, exc)
                checker = Spelling.Checker.get_default()
                logger.info("Usando corretor padrão; idioma=%r", checker.get_language())

            # get_buffer() aqui é um GtkSource.Buffer (o input é GtkSource.View),
            # que é justamente o tipo que o TextBufferAdapter desta versão exige.
            buffer = self._input_view.get_buffer()
            # O adapter precisa ser mantido vivo (guardado em self), senão o
            # coletor de lixo o descarta e o realce para de funcionar.
            self._spell_adapter = Spelling.TextBufferAdapter.new(buffer, checker)
            # Reforça o idioma no próprio adapter (algumas versões expõem a
            # troca de idioma pela ação "spelling.language").
            try:
                self._spell_adapter.set_language(spell_lang)
                logger.debug("Idioma %s aplicado no adapter", spell_lang)
            except Exception as exc:  # noqa: BLE001
                logger.debug("adapter.set_language indisponível: %r", exc)

            self._input_view.set_extra_menu(
                self._spell_adapter.get_menu_model()
            )
            self._input_view.insert_action_group(
                "spelling", self._spell_adapter
            )
            self._spell_adapter.set_enabled(True)
        except Exception as exc:  # noqa: BLE001 — corretor é um extra opcional
            self._spell_adapter = None
            logger.info("Corretor ortográfico indisponível: %r", exc)

    # ------------------------------------------------------------------ #
    # Placeholder / boas-vindas                                            #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _app_icon_name() -> str:
        """Primeiro nome de _APP_ICON_NAMES que o tema de ícones conhece."""
        display = Gdk.Display.get_default()
        if display is not None:
            theme = Gtk.IconTheme.get_for_display(display)
            for name in _APP_ICON_NAMES:
                if theme.has_icon(name):
                    return name
        return _APP_ICON_NAMES[-1]

    def _show_placeholder(self) -> None:
        status = Adw.StatusPage()
        # Ícone do POR.ai (o mesmo do menu de aplicativos e do "Sobre").
        status.set_icon_name(self._app_icon_name())
        status.set_title("POR.ai")
        status.set_description(
            _("Chat privado com modelos do OpenRouter e da Maritaca.\n"
              "Digite uma mensagem ou anexe um arquivo para análise.")
        )
        status.set_vexpand(True)

        # --- Aviso sobre modelos pagos/gratuitos --- #
        # Fica num cartão discreto (contorno + fundo levemente tingido),
        # em vez de texto amarelo solto na página.
        warning_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            halign=Gtk.Align.CENTER,
        )
        warning_box.add_css_class("notice-card")

        warning_icon = Gtk.Image.new_from_icon_name("dialog-information-symbolic")
        warning_icon.set_pixel_size(16)
        warning_icon.set_valign(Gtk.Align.START)
        warning_icon.set_margin_top(2)

        warning_label = Gtk.Label(
            label=(
                _("Note que há modelos pagos e gratuitos. Através do site do "
                  "OpenRouter você pode adicionar saldo ou pesquisar por "
                  "free para encontrar modelos que não geram custos.")
            )
        )
        warning_label.set_wrap(True)
        warning_label.set_xalign(0.0)
        warning_label.set_max_width_chars(58)
        warning_label.add_css_class("caption")

        warning_box.append(warning_icon)
        warning_box.append(warning_label)

        # Prompts semi-prontos (acima do aviso).
        extras = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
        # Até 2 colunas, centralizadas. Era um Gtk.Grid fixo de 2 colunas,
        # que exigia ~650 px e cortava a tela inicial em janelas estreitas
        # (ex.: meia tela em 1366x768). O FlowBox passa para 1 coluna
        # sozinho quando as 2 não cabem.
        cards = Gtk.FlowBox()
        cards.add_css_class("suggestion-cards")
        cards.set_selection_mode(Gtk.SelectionMode.NONE)
        cards.set_homogeneous(True)
        cards.set_min_children_per_line(1)
        cards.set_max_children_per_line(2)
        cards.set_column_spacing(8)
        cards.set_row_spacing(8)
        cards.set_halign(Gtk.Align.CENTER)
        cards.set_valign(Gtk.Align.START)
        for emoji, label, hint, prompt, needs_file in _PROMPT_SUGGESTIONS:
            card = self._make_suggestion_card(emoji, label, hint, prompt, needs_file)
            child = Gtk.FlowBoxChild()
            # O foco (Tab) vai direto ao botão, não ao item do FlowBox.
            child.set_focusable(False)
            child.set_child(card)
            cards.append(child)
        extras.append(cards)
        extras.append(warning_box)

        status.set_child(extras)

        self._placeholder = status
        self._placeholder_extras = extras
        self._apply_placeholder_layout()
        self._messages_box.append(status)

    def _apply_placeholder_layout(self) -> None:
        """Deixa a tela inicial mais baixa no modo compacto: ícone e margens
        menores (classe "compact" do Adw.StatusPage) e menos espaço entre os
        cartões e o aviso — assim cabe em telas de 768/800 px de altura."""
        status = getattr(self, "_placeholder", None)
        if status is None:
            return
        if self.compact_layout:
            status.add_css_class("compact")
        else:
            status.remove_css_class("compact")
        extras = getattr(self, "_placeholder_extras", None)
        if extras is not None:
            extras.set_spacing(14 if self.compact_layout else 22)

    def _make_suggestion_card(
        self, emoji: str, label: str, hint: str, prompt: str, needs_file: bool
    ) -> Gtk.Button:
        button = Gtk.Button()
        button.add_css_class("suggestion-card")
        button.set_tooltip_text(prompt.replace(_PROMPT_CURSOR, "…"))

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        icon = Gtk.Label(label=emoji)
        icon.add_css_class("suggestion-emoji")
        icon.set_valign(Gtk.Align.CENTER)
        box.append(icon)

        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        texts.set_hexpand(True)
        title = Gtk.Label(label=label, xalign=0.0)
        title.add_css_class("suggestion-title")
        title.set_wrap(True)
        title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        subtitle = Gtk.Label(label=hint, xalign=0.0)
        subtitle.add_css_class("caption")
        subtitle.add_css_class("dim-label")
        # Quebra a descrição em vez de alargar o cartão: em janelas bem
        # estreitas o cartão encolhe e o texto vai para a linha de baixo.
        subtitle.set_wrap(True)
        subtitle.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        subtitle.set_max_width_chars(40)
        texts.append(title)
        texts.append(subtitle)
        box.append(texts)

        button.set_child(box)
        button.connect("clicked", self._on_suggestion_clicked, prompt, needs_file)
        return button

    def _on_suggestion_clicked(self, _button, prompt: str, needs_file: bool) -> None:
        """Põe o prompt no campo, com o cursor no fim, sem enviar.

        Se já houver texto digitado, ele é mantido depois do prompt (vira um
        pedido extra). Se o prompt precisa de arquivo e ainda não há anexo,
        abre o seletor de arquivos."""
        buffer = self._input_view.get_buffer()
        typed = buffer.get_text(
            buffer.get_start_iter(), buffer.get_end_iter(), False
        ).strip()
        # Posição do cursor = onde estava a marca {cursor}, se houver.
        cursor_at = prompt.find(_PROMPT_CURSOR)
        prompt = prompt.replace(_PROMPT_CURSOR, "")
        buffer.set_text(f"{prompt}\n\n{typed}" if typed else prompt)
        if cursor_at >= 0:
            buffer.place_cursor(buffer.get_iter_at_offset(cursor_at))
        else:
            buffer.place_cursor(buffer.get_end_iter())
        self._input_view.grab_focus()
        if needs_file and not self._pending_attachments:
            self._on_attach(None)

    def _clear_placeholder(self) -> None:
        if getattr(self, "_placeholder", None) is not None:
            self._messages_box.remove(self._placeholder)
            self._placeholder = None

    # ------------------------------------------------------------------ #
    # Seletor de modelo (MenuButton + Popover próprio)                     #
    # ------------------------------------------------------------------ #

    def _build_model_popover(self) -> Gtk.Popover:
        popover = Gtk.Popover()
        popover.set_size_request(320, -1)
        popover.connect("map", self._on_model_popover_show)
        # Abrir o seletor encerra o guia: quem chegou aqui já o encontrou.
        popover.connect("map", self._on_model_selector_opened)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        self._model_search = Gtk.SearchEntry()
        self._model_search.set_placeholder_text(_("Buscar modelo…"))
        self._model_search.connect("search-changed", self._on_model_search_changed)
        # Esc fecha o popover.
        self._model_search.connect("stop-search", lambda *_: popover.popdown())
        box.append(self._model_search)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(260)
        scroller.set_max_content_height(400)
        scroller.set_margin_top(4)

        self._model_listbox = Gtk.ListBox()
        self._model_listbox.add_css_class("navigation-sidebar")
        self._model_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._model_listbox.connect("row-activated", self._on_model_row_activated)
        scroller.set_child(self._model_listbox)
        box.append(scroller)

        popover.set_child(box)
        # A lista NÃO é preenchida aqui: o catálogo do OpenRouter tem centenas
        # de modelos, e criar uma linha para cada um atrasava a abertura da
        # janela. _on_model_popover_show preenche quando o seletor é aberto.
        self._model_listbox_shown: Optional[tuple] = None
        return popover

    def _populate_model_listbox(self, models: List[str]) -> None:
        """Limpa e repovoa a ListBox com os modelos dados.

        Não faz nada se a lista mostrada já é essa: abrir o seletor chama
        isto (e limpar a busca também), e recriar centenas de linhas iguais
        a cada abertura era trabalho jogado fora."""
        key = tuple(models)
        if key == self._model_listbox_shown:
            return
        self._model_listbox_shown = key
        child = self._model_listbox.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._model_listbox.remove(child)
            child = nxt
        for model_id in models:
            row = Gtk.ListBoxRow()
            row.set_name(model_id)
            label = Gtk.Label(label=model_id)
            label.set_xalign(0.0)
            label.set_margin_start(8)
            label.set_margin_end(8)
            label.set_margin_top(4)
            label.set_margin_bottom(4)
            row.set_child(label)
            self._model_listbox.insert(row, -1)

    def _on_model_popover_show(self, _popover) -> None:
        """Limpa a busca e foca o SearchEntry ao abrir.

        Usa o sinal "map" (não "show") porque "show" dispara antes do
        popover estar de fato alocado/pronto na tela — chamar grab_focus()
        nesse momento pode não ter efeito, especialmente logo após um reset
        pesado da UI (ex.: "Nova conversa"), que atrasa o mapeamento do
        popover e cria uma corrida com o grab_focus do campo de mensagem.
        """
        self._model_search.set_text("")
        self._populate_model_listbox(self._model_list)
        GLib.idle_add(self._focus_model_search)

    def _focus_model_search(self) -> bool:
        self._model_search.grab_focus()
        return False

    def _on_model_search_changed(self, entry: Gtk.SearchEntry) -> None:
        query = entry.get_text().lower().strip()
        filtered = (
            self._model_list if not query
            else [m for m in self._model_list if query in m.lower()]
        )
        self._populate_model_listbox(filtered)

    def _on_model_row_activated(self, _listbox, row: Gtk.ListBoxRow) -> None:
        model_id = row.get_name()
        if model_id:
            self._selected_model_id = model_id
            self._set_model_button_label(model_id)
            self.config.default_model = model_id
            self.config.save()
            self._update_web_search_button()
            self._update_reasoning_button()
        # fecha pelo MenuButton
        GLib.idle_add(self._dismiss_model_popover)

    def _dismiss_model_popover(self) -> bool:
        self._model_button.popdown()
        self._input_view.grab_focus()
        return False

    def _on_close_request(self, *_args) -> bool:
        app = self.get_application()
        if app is not None and app.tray_active:
            self.set_visible(False)
           # return True  # esconde na bandeja em vez de encerrar
        return False  # comportamento normal: permite o fechamento
        
        
             

    def _set_model_button_label(self, model_id: Optional[str]) -> None:
        """Atualiza o nome no seletor de modelo (ao lado da bolinha)."""
        self._model_label.set_text(self._short_model_label(model_id))

    @staticmethod
    def _short_model_label(model_id: Optional[str]) -> str:
        """Mostra só a parte após a '/' para não sobrecarregar o header.
        Nos modelos da Maritaca, o provedor vai entre parênteses."""
        if not model_id:
            return _("Selecionar modelo")
        if is_maritaca_model(model_id):
            return f"{to_api_id(model_id)} (Maritaca)"
        parts = model_id.split("/", 1)
        return parts[1] if len(parts) == 2 else model_id

    def _select_model(self, model_id: str) -> None:
        if not model_id:
            return
        self._selected_model_id = model_id
        self._set_model_button_label(model_id)
        # Garante que o modelo esteja na lista.
        if model_id not in self._model_list:
            self._model_list.insert(0, model_id)
        self._update_web_search_button()
        self._update_reasoning_button()

    def _current_model(self) -> str:
        return self._selected_model_id or self.config.default_model

    def _on_model_changed(self, *_args) -> None:
        pass  # mantido para compatibilidade, não usado com o popover próprio

    # ------------------------------------------------------------------ #
    # Entrada de texto                                                     #
    # ------------------------------------------------------------------ #

    def _on_input_key(self, _controller, keyval, _keycode, state) -> bool:
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)

        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_ISO_Enter) and not shift:
            self._on_send_clicked(self._send_button)
            return True

        # O módulo de entrada "simple" (necessário no niri para acentos) entrega
        # Delete como texto em vez de comando de edição. Tratamos aqui, em fase
        # CAPTURE, para que a tecla nunca chegue ao IM.
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            buffer = self._input_view.get_buffer()
            logger.warning(
                "DELETE: editable=%s sel=%s offset=%s chars=%s buffer=%s",
                self._input_view.get_editable(),
                buffer.get_has_selection(),
                buffer.get_iter_at_mark(buffer.get_insert()).get_offset(),
                buffer.get_char_count(),
                type(buffer).__name__,
            )
            delete_type = Gtk.DeleteType.WORD_ENDS if ctrl else Gtk.DeleteType.CHARS
            self._input_view.emit("delete-from-cursor", delete_type, 1)
            return True

        return False

    def _get_input_text(self) -> str:
        buffer = self._input_view.get_buffer()
        start = buffer.get_start_iter()
        end = buffer.get_end_iter()
        return buffer.get_text(start, end, False).strip()

    def _clear_input(self) -> None:
        self._input_view.get_buffer().set_text("")

    # ------------------------------------------------------------------ #
    # Envio                                                                #
    # ------------------------------------------------------------------ #

    def _on_send_clicked(self, _button) -> None:
        # Se já está respondendo, o botão funciona como "parar".
        if self.assistant.is_busy():
            self.assistant.cancel()
            return

        text = self._get_input_text()
        if not text and not self._pending_attachments:
            return

        if not self.config.is_configured():
            self._toast(_("Configure a chave da API em Preferências."))
            self._prompt_for_api_key()
            return

        self._clear_placeholder()

        # Pesquisa na web: vale só para este envio (o botão é desligado
        # logo abaixo, assim que o pedido sai).
        web_search = (
            self._web_search_button.get_active()
            and not is_maritaca_model(self._current_model())
        )

        # Monta o conteúdo enviado à API (texto + arquivos, se houver).
        api_content: Any = text
        display_text = text
        if self._pending_attachments:
            text_blocks: List[str] = []
            image_parts: List[Dict[str, Any]] = []
            names: List[str] = []

            for path in self._pending_attachments:
                filename = os.path.basename(path)
                try:
                    if self.assistant.is_image(path):
                        image_parts.append(
                            self.assistant.read_image_attachment(path)
                        )
                    elif self.assistant.is_svg(path):
                        # PNG para o modelo ver + código para poder editar.
                        svg_text, svg_png = self.assistant.read_svg_attachment(path)
                        text_blocks.append(
                            f"--- INÍCIO DO ARQUIVO: {filename} ---\n"
                            f"{svg_text}\n"
                            f"--- FIM DO ARQUIVO ---"
                        )
                        if svg_png is not None:
                            image_parts.append(svg_png)
                    else:
                        file_text = self.assistant.read_text_attachment(path)
                        text_blocks.append(
                            f"--- INÍCIO DO ARQUIVO: {filename} ---\n"
                            f"{file_text}\n"
                            f"--- FIM DO ARQUIVO ---"
                        )
                except Exception as exc:  # pylint: disable=broad-except
                    self._toast(f"{filename}: {exc}")
                    return
                names.append(filename)

            prefix = f"{text}\n\n" if text else ""
            chips = "\n".join(f"📎 {n}" for n in names)
            display_text = prefix + chips

            if image_parts:
                # Mensagem multimodal: lista com texto + imagens em base64.
                content_parts: List[Any] = []
                full_text = prefix + "\n\n".join(text_blocks) if text_blocks else (text or "")
                if full_text:
                    content_parts.append({"type": "text", "text": full_text})
                content_parts.extend(image_parts)
                api_content = content_parts
            else:
                api_content = prefix + "\n\n".join(text_blocks)

            self._clear_attachments()

        # Bolha do usuário.
        user_row = MessageRow("user", display_text)
        self._messages_box.append(user_row)
        self._messages.append(
            {"role": "user", "content": api_content, "display": display_text}
        )

        # Garante que a conversa exista em disco a partir da 1ª mensagem.
        self._persist()

        # Bolha do assistente (vazia, preenchida via streaming).
        self._streaming_row = MessageRow("assistant", "")
        self._messages_box.append(self._streaming_row)
        self._streaming_reasoning = ""
        self._streaming_content = ""
        self._reasoning_started_at = None
        self._reasoning_ended_at = None
        # Sinal visível de que o pedido saiu — modelos lentos podem levar
        # vários segundos até o primeiro token, e a bolha vazia parecia
        # travamento. É substituído pelo primeiro pedaço que chegar.
        self._streaming_row.set_text(
            "_🌐 " + _("Pesquisando na web…") + "_" if web_search
            else "_" + _("Aguardando o modelo…") + "_"
        )

        self._clear_input()
        self._set_busy(True)
        self._scroll_to_bottom(force=True)


        
        # As instruções de planilha/gráfico/apresentação NÃO vão aqui: o
        # ChatAssistant acrescenta capabilities_prompt() (core/sheet_gen.py e
        # core/slide_gen.py) à mensagem de sistema em cada envio, já
        # ajustado aos formatos instalados.
        sys_prompt = self.config.system_prompt or ""


        messages = [{"role": "system", "content": sys_prompt}]
        messages.extend(self._history_for_api())

        started = self.assistant.send(
            model=self._current_model(),
            messages=messages,
            on_delta=self._on_delta,
            on_done=self._on_done,
            on_error=self._on_error,
            on_usage=self._on_usage,
            on_reasoning=self._on_reasoning,
            on_retry=self._on_retry,
            web_search=web_search,
            reasoning_effort=self._reasoning_effort,
            # Nome dos arquivos gerados (imagens, planilhas, pastas de
            # arquivos): o título da conversa, o mesmo da barra lateral.
            name_hint=self._conversation_title(),
        )
        if started:
            # Desliga só depois que o pedido saiu: se o envio falhar antes
            # (ex.: anexo ilegível), a pessoa não perde a escolha.
            self._web_search_button.set_active(False)
        else:
            self._set_busy(False)
            self._toast(_("Já existe uma resposta em andamento."))


    # Limites da renderização ao vivo. Antes, CADA pedaço vindo da rede
    # (dezenas por segundo) disparava a reconversão do texto inteiro de
    # Markdown para markup, a validação do markup e o relayout do label —
    # trabalho que cresce com o tamanho da resposta, tudo na thread da
    # interface. Com raciocínios longos isso ocupava a thread principal
    # quase o tempo todo e a janela ficava lenta. A rede já roda em outra
    # thread (ChatAssistant._worker); o gargalo era o redesenho.
    _STREAM_RENDER_MS = 80          # ~12 quadros/s em respostas curtas
    _STREAM_RENDER_MS_LONG = 200    # respostas longas: redesenho mais espaçado
    _STREAM_LONG_CHARS = 8000
    _REASONING_TAIL_CHARS = 1500    # só o fim do raciocínio aparece ao vivo

    def _on_delta(self, chunk: str) -> bool:
        if self._streaming_row is not None:
            if chunk and self._reasoning_started_at and not self._reasoning_ended_at:
                self._reasoning_ended_at = time.monotonic()
            self._streaming_content += chunk
            self._schedule_stream_render()
        return False  # GLib.idle_add: não repetir

    def _on_reasoning(self, chunk: str) -> bool:
        """Recebe os pedaços de raciocínio interno do modelo (quando
        exposto pelo provedor — GLM, DeepSeek-R1, o1/o3, etc.) e os mostra
        ao vivo na mesma bolha, em bloco de citação, ANTES da resposta
        final. Sem isso a bolha ficava muda até o modelo terminar de
        "pensar" e só então despejar tudo de uma vez."""
        if self._streaming_row is not None:
            if chunk and self._reasoning_started_at is None:
                self._reasoning_started_at = time.monotonic()
            self._streaming_reasoning += chunk
            self._schedule_stream_render()
        return False

    def _schedule_stream_render(self) -> None:
        """Agenda um redesenho da bolha, se ainda não houver um pendente.
        Vários pedaços que chegam no intervalo viram um redesenho só."""
        if self._render_source_id:
            return
        delay = (
            self._STREAM_RENDER_MS_LONG
            if len(self._streaming_content) > self._STREAM_LONG_CHARS
            else self._STREAM_RENDER_MS
        )
        self._render_source_id = GLib.timeout_add(delay, self._flush_stream_render)

    def _flush_stream_render(self) -> bool:
        self._render_source_id = 0
        self._render_streaming_row()
        self._scroll_to_bottom()
        return False

    def _cancel_stream_render(self) -> None:
        if self._render_source_id:
            GLib.source_remove(self._render_source_id)
            self._render_source_id = 0

    def _render_streaming_row(self) -> None:
        """Remonta o texto (markdown) da bolha em construção a partir dos
        dois acumuladores. Reconstruir tudo a cada pedaço é mais simples e
        seguro do que tentar "abrir e fechar" formatação incrementalmente
        no meio de um `append_text` — e o custo é irrelevante pro tamanho
        típico de uma resposta de chat."""
        if self._streaming_row is None:
            return
        parts: List[str] = []
        if self._streaming_reasoning and self._streaming_content:
            # A resposta já começou: o raciocínio vira uma linha só. (Ele
            # nunca foi guardado no histórico — on_done troca a bolha pelo
            # texto final —, então nada se perde.)
            parts.append(f"_💭 {self._reasoning_duration_label()}_")
        elif self._streaming_reasoning:
            # Mostra só o final do raciocínio: o custo de renderizar fica
            # constante em vez de crescer a cada pedaço, e é a parte que
            # interessa acompanhar ao vivo.
            reasoning = self._streaming_reasoning.strip("\n")
            if len(reasoning) > self._REASONING_TAIL_CHARS:
                tail = reasoning[-self._REASONING_TAIL_CHARS:]
                newline = tail.find("\n")
                if 0 <= newline < 200:
                    tail = tail[newline + 1:]
                reasoning = "…\n" + tail
            lines = reasoning.splitlines() or [""]
            quoted = "\n".join(f"> {line}" if line else ">" for line in lines)
            parts.append(f"**💭 {self._reasoning_duration_label()}**\n{quoted}")
        if self._streaming_content:
            # Blocos que vão virar arquivo aparecem como uma linha de
            # progresso (ver file_gen.streaming_preview).
            parts.append(file_gen.streaming_preview(self._streaming_content))
        if parts:
            self._streaming_row.set_text("\n\n".join(parts))

    def _reasoning_duration_label(self) -> str:
        if self._reasoning_started_at is None:
            return _("Pensando…")
        end = self._reasoning_ended_at or time.monotonic()
        seconds = max(0, int(end - self._reasoning_started_at))
        if self._reasoning_ended_at is not None:
            return _("Pensou por {seconds} s").format(seconds=seconds)
        return _("Pensando… ({seconds} s)").format(seconds=seconds)

    def _on_retry(self, attempt: int, total: int, delay: float) -> bool:
        """Chamado quando uma falha transitória (timeout, queda de conexão,
        429/5xx) aciona uma nova tentativa automática. A bolha permanece
        vazia até a próxima tentativa ter sucesso; o toast só avisa que o
        app está tentando de novo em vez de já ter desistido."""
        self._toast(
            "⚠️ " + _("Conexão falhou, tentando de novo ({attempt}/{total}) em {delay}s…").format(
                attempt=attempt, total=total, delay=f"{delay:.0f}"),
            timeout=max(2, int(delay)),
        )
        return False

    def _on_usage(self, usage: Dict[str, Any]) -> bool:
        logger.debug("Uso recebido: %r", usage)
        self._pending_usage = usage
        if self._streaming_row is not None:
            self._streaming_row.set_usage(
                usage.get("total_tokens"),
                usage.get("cost"),
                self._web_search_count(usage),
                self._cached_token_count(usage),
            )
        return False

    @staticmethod
    def _cached_token_count(usage: Optional[Dict[str, Any]]) -> Optional[int]:
        """Tokens de entrada lidos do cache de prompt (cobrados com desconto),
        segundo ``usage.prompt_tokens_details.cached_tokens``."""
        if not isinstance(usage, dict):
            return None
        details = usage.get("prompt_tokens_details")
        if not isinstance(details, dict):
            return None
        count = details.get("cached_tokens")
        return count if isinstance(count, int) and count > 0 else None

    @staticmethod
    def _web_search_count(usage: Optional[Dict[str, Any]]) -> Optional[int]:
        """Quantas pesquisas na web o modelo fez nesta resposta, segundo o
        ``usage.server_tool_use.web_search_requests`` do OpenRouter."""
        if not isinstance(usage, dict):
            return None
        server = usage.get("server_tool_use")
        if not isinstance(server, dict):
            return None
        count = server.get("web_search_requests")
        return count if isinstance(count, int) and count > 0 else None

    def _history_for_api(self) -> List[Dict[str, str]]:
        """Histórico enviado ao modelo. Com a economia de tokens desligada
        (padrão) vai completo; ligada, aplica-se a degradação abaixo.

        Planilhas antigas degradadas:

        Quando a resposta do assistente traz uma planilha, `content` guarda o
        bloco cru (a spec JSON) e `display` guarda o texto com o link
        file://. Reenviar TODAS as specs faria o custo do histórico crescer
        sem limite: uma tabela de 200 linhas é reenviada inteira a cada turno
        seguinte, para sempre.

        O meio-termo é reenviar cru apenas a ÚLTIMA planilha gerada e mandar
        as anteriores como link. Isso cobre o caso real — "ajusta a planilha
        que você acabou de fazer" — sem carregar o histórico inteiro. Pedir
        alteração numa planilha de três turnos atrás volta a reinventá-la,
        mas aí o usuário normalmente já pediria de novo do zero mesmo.

        Só mensagens do assistente são degradadas. Nas do usuário, `content`
        e `display` diferem por outro motivo (o texto dos anexos vai no
        content e não na bolha), e ali o cru é sempre necessário.
        """
        if not self._token_saving:
            # Economia desligada: histórico completo, sem compactar nada.
            return [
                {"role": m["role"], "content": m.get("content", "")}
                for m in self._messages
            ]

        last_raw = -1
        for index, message in enumerate(self._messages):
            if (
                message["role"] == "assistant"
                and message.get("content") != message.get("display")
            ):
                last_raw = index

        # Quantas mensagens do usuário vêm DEPOIS de cada posição: é a
        # "idade" de um anexo (ver _compact_attachments).
        user_messages_after: List[int] = [0] * len(self._messages)
        seen = 0
        for index in range(len(self._messages) - 1, -1, -1):
            user_messages_after[index] = seen
            if self._messages[index]["role"] == "user":
                seen += 1

        history: List[Dict[str, str]] = []
        for index, message in enumerate(self._messages):
            content = message.get("content", "")
            if message["role"] == "assistant" and index != last_raw:
                content = message.get("display") or content
            elif (
                message["role"] == "user"
                and user_messages_after[index] >= self._ATTACHMENT_KEEP_TURNS
            ):
                content = self._compact_attachments(content)
            history.append({"role": message["role"], "content": content})
        return history

    # Anexos antigos
    # O texto de um PDF/planilha anexado e as imagens (em base64) ficam no
    # `content` da mensagem do usuário
    _ATTACHMENT_KEEP_TURNS = 4
    _RE_ATTACHED_FILE = re.compile(
        r"--- INÍCIO DO ARQUIVO: (?P<name>[^\n]*?) ---\n.*?\n--- FIM DO ARQUIVO ---",
        re.DOTALL,
    )

    @staticmethod
    def _omitted_file_note(name: str) -> str:
        return (
            f"[Arquivo «{name}» anexado antes nesta conversa; conteúdo omitido "
            "aqui para economizar tokens. Se precisar dele, peça ao usuário "
            "para anexá-lo de novo.]"
        )

    @classmethod
    def _compact_attachments(cls, content: Any) -> Any:
        """Devolve ``content`` com o texto dos arquivos anexados e as imagens
        trocados por avisos curtos. Não altera o objeto recebido."""
        if isinstance(content, str):
            return cls._RE_ATTACHED_FILE.sub(
                lambda m: cls._omitted_file_note(m.group("name")), content
            )
        if not isinstance(content, list):
            return content

        texts: List[str] = []
        images = 0
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                texts.append(cls._compact_attachments(part.get("text") or ""))
            elif part.get("type") == "image_url":
                images += 1
        if images:
            plural = "imagem enviada" if images == 1 else "imagens enviadas"
            texts.append(
                f"[{images} {plural} antes nesta conversa; omitida(s) aqui "
                "para economizar tokens. Se precisar vê-la(s) de novo, peça ao "
                "usuário para reenviar.]"
            )
        # Sem imagens, o conteúdo volta a ser texto simples.
        return "\n\n".join(t for t in texts if t)

    def _on_done(
        self,
        full_text: str,
        raw_text: str = "",
        sources: Optional[List[Dict[str, str]]] = None,
    ) -> bool:
        self._cancel_stream_render()
        if self._streaming_row is not None:
            if not full_text.strip():
                self._streaming_row.set_text(_("(resposta vazia ou cancelada)"))
            else:
                self._streaming_row.set_text(full_text)
            assistant_message: Dict[str, Any] = {
                "role": "assistant",
                "content": raw_text or full_text,
                "display": full_text,
            }
            if sources:
                # Campo próprio (não vai no texto): o histórico reenviado ao
                # modelo usa só content/display, então as fontes não pesam
                # nos tokens dos próximos turnos.
                assistant_message["sources"] = sources
                self._streaming_row.set_sources(sources)
            if self._pending_usage:
                assistant_message["tokens"] = self._pending_usage.get("total_tokens")
                assistant_message["cost"] = self._pending_usage.get("cost")
                searches = self._web_search_count(self._pending_usage)
                if searches:
                    assistant_message["web_searches"] = searches
                cached = self._cached_token_count(self._pending_usage)
                if cached:
                    assistant_message["cached_tokens"] = cached
            self._messages.append(assistant_message)
            self._persist()
        self._streaming_row = None
        self._streaming_reasoning = ""
        self._streaming_content = ""
        self._pending_usage = None
        self._set_busy(False)
        self._scroll_to_bottom(force=True)
        return False

    def _on_error(self, message: str) -> bool:
        self._cancel_stream_render()
        if self._streaming_row is not None:
            # Aplica o que ficou pendente no timer antes de anexar o erro.
            self._render_streaming_row()
            current = self._streaming_row.get_text().strip()
            if self._streaming_reasoning or self._streaming_content:
                # Já havia algo na bolha (tipicamente o raciocínio, que
                # sozinho pareceria uma resposta legítima se ficasse sem
                # marcação). Anexa o erro ali mesmo — o toast some em
                # poucos segundos, a bolha fica no histórico da conversa.
                self._streaming_row.set_text(f"{current}\n\n⚠️ {message}")
                self._toast(message)
            else:
                self._streaming_row.set_text(f"⚠️ {message}")
        self._streaming_row = None
        self._streaming_reasoning = ""
        self._streaming_content = ""
        self._set_busy(False)
        return False

    def _set_busy(self, busy: bool) -> None:
        if busy:
            self._send_button.set_icon_name("media-playback-stop-symbolic")
            self._send_button.set_tooltip_text(_("Parar"))
            self._send_button.remove_css_class("suggested-action")
            self._send_button.add_css_class("destructive-action")
        else:
            self._send_button.set_icon_name("send-to-symbolic")
            self._send_button.set_tooltip_text(_("Enviar (Enter)"))
            self._send_button.remove_css_class("destructive-action")
            self._send_button.add_css_class("suggested-action")
        # Aproveita para reavaliar o botão 💭: o catálogo de modelos (que diz
        # se o modelo pensa) pode ter chegado depois da troca de modelo.
        self._update_reasoning_button()

    def _scroll_to_bottom(self, force: bool = False) -> None:
        """Rola a área de mensagens pro final.

        Por padrão (``force=False``) isso é "inteligente": não faz nada se o
        usuário estiver com o botão do mouse pressionado (selecionando texto)
        ou se ele já tiver rolado pra cima de propósito pra ler algo antigo —
        só rola se a view já estava perto do final. Isso evita que o
        streaming da resposta puxe a tela pra baixo no meio de uma seleção,
        que era o que fazia o clique "falhar" e precisar de uma segunda
        tentativa. Use ``force=True`` para os casos em que a rolagem para o
        final é sempre desejada (enviar mensagem nova, trocar de conversa).
        """

        def scroll() -> bool:
            if self._user_selecting and not force:
                return False
            adj = self._scroller.get_vadjustment()
            if not force:
                # "Perto do final": tolerância de ~48px pra não exigir estar
                # exatamente no pixel zero.
                near_bottom = (
                    adj.get_upper() - adj.get_page_size() - adj.get_value()
                ) <= 48
                if not near_bottom:
                    return False
            adj.set_value(adj.get_upper() - adj.get_page_size())
            return False

        GLib.idle_add(scroll)

    # ------------------------------------------------------------------ #
    # Busca dentro da conversa                                             #
    # ------------------------------------------------------------------ #

    def _build_chat_search_bar(self) -> Gtk.Widget:
        self._chat_search_entry = Gtk.SearchEntry()
        self._chat_search_entry.set_placeholder_text(_("Buscar nesta conversa…"))
        self._chat_search_entry.set_hexpand(True)
        self._chat_search_entry.connect("search-changed", self._on_chat_search_changed)
        # Enter / Ctrl+G = próxima; Shift+Enter / Ctrl+Shift+G = anterior.
        self._chat_search_entry.connect("activate", lambda *_: self._chat_search_step(1))
        self._chat_search_entry.connect("next-match", lambda *_: self._chat_search_step(1))
        self._chat_search_entry.connect(
            "previous-match", lambda *_: self._chat_search_step(-1)
        )
        self._chat_search_entry.connect(
            "stop-search", lambda *_: self._chat_search_button.set_active(False)
        )
        shift_enter = Gtk.EventControllerKey()
        shift_enter.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        shift_enter.connect("key-pressed", self._on_chat_search_key)
        self._chat_search_entry.add_controller(shift_enter)

        self._chat_search_count = Gtk.Label()
        self._chat_search_count.add_css_class("caption")
        self._chat_search_count.add_css_class("dim-label")
        self._chat_search_count.set_width_chars(8)

        prev_button = Gtk.Button()
        prev_button.set_icon_name("go-up-symbolic")
        prev_button.set_tooltip_text(_("Anterior (Shift+Enter)"))
        prev_button.add_css_class("flat")
        prev_button.connect("clicked", lambda *_: self._chat_search_step(-1))

        next_button = Gtk.Button()
        next_button.set_icon_name("go-down-symbolic")
        next_button.set_tooltip_text(_("Próxima (Enter)"))
        next_button.add_css_class("flat")
        next_button.connect("clicked", lambda *_: self._chat_search_step(1))

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.append(self._chat_search_entry)
        box.append(self._chat_search_count)
        box.append(prev_button)
        box.append(next_button)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(640)
        clamp.set_child(box)

        self._chat_search_bar = Gtk.SearchBar()
        self._chat_search_bar.set_child(clamp)
        self._chat_search_bar.connect_entry(self._chat_search_entry)
        self._chat_search_button.bind_property(
            "active",
            self._chat_search_bar,
            "search-mode-enabled",
            GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.BIDIRECTIONAL,
        )
        self._chat_search_bar.connect(
            "notify::search-mode-enabled", self._on_chat_search_mode_changed
        )
        return self._chat_search_bar

    def _on_search_chat_action(self, *_args) -> None:
        """Ctrl+F: abre a busca (ou, se já aberta, só devolve o foco)."""
        if self._chat_search_bar.get_search_mode():
            self._chat_search_entry.grab_focus()
            self._chat_search_entry.select_region(0, -1)
        else:
            self._chat_search_button.set_active(True)

    def _on_chat_search_mode_changed(self, bar: Gtk.SearchBar, _pspec) -> None:
        if bar.get_search_mode():
            GLib.idle_add(lambda: self._chat_search_entry.grab_focus() and False)
            self._run_chat_search()
        else:
            self._clear_chat_search()
            self._input_view.grab_focus()

    def _on_chat_search_key(self, _controller, keyval, _keycode, state) -> bool:
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and (
            state & Gdk.ModifierType.SHIFT_MASK
        ):
            self._chat_search_step(-1)
            return True
        return False

    def _on_chat_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self._run_chat_search()

    def _refresh_chat_search(self) -> None:
        """Refaz a busca após a conversa mudar (se a barra estiver aberta)."""
        self._chat_search_ranges = {}
        self._chat_search_hits = []
        self._chat_search_index = -1
        self._chat_search_current_row = None
        if getattr(self, "_chat_search_bar", None) is not None and (
            self._chat_search_bar.get_search_mode()
        ):
            self._run_chat_search()

    @staticmethod
    def _fold_for_search(text: str) -> str:
        """Minúsculas e sem acento, caractere a caractere — "Você" casa com
        "voce". Mantém exatamente um caractere de saída por caractere de
        entrada, para as posições encontradas valerem no texto original."""
        folded = []
        for char in text:
            base = unicodedata.normalize("NFD", char)[0].lower()
            folded.append(base[0] if base else char)
        return "".join(folded)

    def _iter_message_rows(self):
        child = self._messages_box.get_first_child()
        while child is not None:
            if isinstance(child, MessageRow):
                yield child
            child = child.get_next_sibling()

    def _clear_chat_search(self) -> None:
        # Varre todas as bolhas, não só as que estão no dicionário de
        # resultados: garante que nenhum destaque fique para trás.
        for row in self._iter_message_rows():
            row.clear_search_highlights()
        self._chat_search_current_row = None
        self._chat_search_ranges = {}
        self._chat_search_hits = []
        self._chat_search_index = -1
        self._chat_search_count.set_text("")
        self._chat_search_entry.remove_css_class("error")

    def _run_chat_search(self) -> None:
        query = self._fold_for_search(self._chat_search_entry.get_text().strip())
        self._clear_chat_search()
        if not query:
            return
        # A busca precisa ver a conversa inteira. As bolhas recém-criadas
        # ainda não têm posição na tela: busca de novo depois do próximo
        # quadro (timeout em vez de idle: com animações na tela o idle pode
        # demorar a rodar).
        if self._older_messages:
            self._render_older_messages(everything=True)
            GLib.timeout_add(100, lambda: self._run_chat_search() and False)
            return

        for row in self._iter_message_rows():
            # A bolha que ainda está recebendo texto muda a cada instante;
            # ela entra na busca quando a resposta terminar.
            if row is self._streaming_row:
                continue
            text = row.get_display_text()
            cache = getattr(row, "_search_fold_cache", None)
            if cache is not None and cache[0] == text:
                folded = cache[1]
            else:
                folded = self._fold_for_search(text)
                row._search_fold_cache = (text, folded)

            ranges: List[tuple] = []
            start = folded.find(query)
            while start != -1:
                ranges.append((start, start + len(query)))
                start = folded.find(query, start + len(query))
            if ranges:
                self._chat_search_ranges[row] = ranges
                row.set_search_highlights(ranges)
                self._chat_search_hits.extend((row, i) for i in range(len(ranges)))

        if not self._chat_search_hits:
            self._chat_search_count.set_text(_("Nenhum"))
            self._chat_search_entry.add_css_class("error")
            return

        # Começa na primeira ocorrência a partir do ponto da conversa que
        # está na tela, como no Ctrl+F do navegador.
        view_top = self._scroller.get_vadjustment().get_value()
        self._chat_search_index = 0
        for index, (row, local) in enumerate(self._chat_search_hits):
            y = self._chat_search_hit_y(row, local)
            if y is not None and y >= view_top:
                self._chat_search_index = index
                break
        self._focus_chat_search_hit()

    def _chat_search_step(self, direction: int) -> None:
        if not self._chat_search_hits:
            return
        total = len(self._chat_search_hits)
        self._chat_search_index = (self._chat_search_index + direction) % total
        self._focus_chat_search_hit()

    def _focus_chat_search_hit(self) -> None:
        if not (0 <= self._chat_search_index < len(self._chat_search_hits)):
            return
        row, local = self._chat_search_hits[self._chat_search_index]
        # Repinta só onde muda algo: a bolha que tinha a ocorrência atual
        # (volta a ficar toda em amarelo) e a que passa a ter (laranja).
        previous = self._chat_search_current_row
        if previous is not None and previous is not row:
            ranges = self._chat_search_ranges.get(previous)
            if ranges:
                previous.set_search_highlights(ranges)
        row.set_search_highlights(self._chat_search_ranges[row], local)
        self._chat_search_current_row = row
        self._chat_search_count.set_text(
            _("{current} de {total}").format(
                current=self._chat_search_index + 1, total=len(self._chat_search_hits))
        )

        y = self._chat_search_hit_y(row, local)
        if y is None:
            return
        adj = self._scroller.get_vadjustment()
        # Deixa a ocorrência a ~1/3 da altura da tela, com contexto acima.
        target = y - adj.get_page_size() / 3
        target = max(adj.get_lower(), min(target, adj.get_upper() - adj.get_page_size()))
        adj.set_value(target)

    def _chat_search_hit_y(self, row: MessageRow, local: int) -> Optional[float]:
        """Posição vertical da ocorrência dentro da área de mensagens."""
        ranges = self._chat_search_ranges.get(row)
        if not ranges or local >= len(ranges):
            return None
        widget, y = row.search_match_point(ranges[local][0])
        # compute_point é a API do GTK 4.12+; translate_coordinates é a
        # antiga (obsoleta, mas presente em versões mais velhas).
        try:
            from gi.repository import Graphene

            point = Graphene.Point()
            point.x, point.y = 0.0, float(y)
            ok, out = widget.compute_point(self._messages_box, point)
            if ok:
                return out.y
        except (ImportError, AttributeError, ValueError, TypeError):
            pass
        try:
            result = widget.translate_coordinates(self._messages_box, 0, y)
            if result and result[0]:
                return result[2]
        except (AttributeError, TypeError):
            pass
        return None

    # ------------------------------------------------------------------ #
    # Anexos                                                               #
    # ------------------------------------------------------------------ #

    def attach_file(self, path: str) -> None:
        """Anexa um arquivo externo (linha de comando / 'Abrir com…')."""
        status = self._add_attachment(path)
        if status == "ok":
            self._refresh_attachment_bar()
        elif status == "full":
            self._toast(_("Máximo de {max} arquivos por mensagem.").format(max=self.MAX_ATTACHMENTS))
        elif status == "unsupported":
            self._toast_unsupported(path)

    def _add_attachment(self, path: str) -> str:
        """
        Tenta registrar um anexo (sem atualizar a UI).
        Retorna: 'ok', 'dup', 'full' ou 'unsupported'.
        """
        if not path:
            return "unsupported"
        if path in self._pending_attachments:
            return "dup"
        if len(self._pending_attachments) >= self.MAX_ATTACHMENTS:
            return "full"
        if not self.assistant.supported_attachment(path):
            return "unsupported"
        self._pending_attachments.append(path)
        return "ok"

    def _toast(self, message: str, timeout: int = 3) -> None:
        """Exibe uma notificação toast sobre a interface."""
        toast = Adw.Toast.new(message)
        toast.set_timeout(timeout)
        self._toast_overlay.add_toast(toast)

    def show_toast(self, message: str, timeout: int = 3) -> None:
        """Toast pedido por widgets filhos (ex.: MessageRow avisando que o
        arquivo de um link não existe mais)."""
        self._toast(message, timeout)

    def _toast_unsupported(self, path: str) -> None:
        self._toast(self.assistant.unsupported_reason(path))


    def _on_drop_enter(self, _drop_target, _x, _y) -> Gdk.DragAction:
        self._input_area_widget.add_css_class("drop-target")
        return Gdk.DragAction.COPY

    def _on_drop_leave(self, _drop_target) -> None:
        self._input_area_widget.remove_css_class("drop-target")

    def _on_files_dropped(self, _drop_target, value: Gdk.FileList, _x, _y) -> bool:
        self._input_area_widget.remove_css_class("drop-target")
        files = value.get_files() if isinstance(value, Gdk.FileList) else []
        if not files:
            return False
        for gfile in files:
            path = gfile.get_path()
            if path:
                self.attach_file(path)
            else:
                self._toast(_("Só é possível anexar arquivos locais."))
        return True

    def _on_attach(self, _button) -> None:
        # Não abre o seletor se já atingiu o limite.
        if len(self._pending_attachments) >= self.MAX_ATTACHMENTS:
            self._toast(_("Máximo de {max} arquivos por mensagem.").format(max=self.MAX_ATTACHMENTS))
            return

        dialog = Gtk.FileDialog()
        dialog.set_title(_("Anexar arquivos"))

        filters = Gio.ListStore.new(Gtk.FileFilter)

        doc_filter = Gtk.FileFilter()
        doc_filter.set_name("Documentos e imagens")
        for pattern in (
            "*.txt", "*.md", "*.markdown", "*.rst", "*.org",
            "*.tex", "*.csv", "*.log", "*.json", "*.py",
            "*.toml", "*.kdl", "*.svg",
            "*.html", "*.htm", "*.xhtml", "*.rs",
            "*.pdf", "*.odt", "*.ods", "*.odp", "*.xlsx",
            "*.png", "*.jpg", "*.jpeg", "*.webp",
            "*.lua", "*.css", "*.sh", "*.bash", "*.fish",
        ):
            doc_filter.add_pattern(pattern)
        filters.append(doc_filter)

        all_filter = Gtk.FileFilter()
        all_filter.set_name("Todos os arquivos")
        all_filter.add_pattern("*")
        filters.append(all_filter)

        dialog.set_filters(filters)
        dialog.set_default_filter(doc_filter)
        dialog.open_multiple(self, None, self._on_attach_chosen)

    def _on_attach_chosen(self, dialog, result) -> None:
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return  # usuário cancelou
        if not files:
            return

        added = 0
        reached_limit = False
        unsupported = 0
        for gfile in files:
            path = gfile.get_path()
            status = self._add_attachment(path) if path else "unsupported"
            if status == "ok":
                added += 1
            elif status == "full":
                reached_limit = True
                break
            elif status == "unsupported":
                unsupported += 1

        if added:
            self._refresh_attachment_bar()
        if reached_limit:
            self._toast(_("Limite de {max} arquivos atingido.").format(max=self.MAX_ATTACHMENTS))
        elif unsupported and not added:
            self._toast(_("Nenhum arquivo suportado foi anexado."))

    def _remove_attachment(self, path: str) -> None:
        if path in self._pending_attachments:
            self._pending_attachments.remove(path)
            self._refresh_attachment_bar()

    def _clear_attachments(self) -> None:
        self._pending_attachments.clear()
        self._refresh_attachment_bar()

    def _refresh_attachment_bar(self) -> None:
        # Remove os chips atuais.
        child = self._attachment_bar.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._attachment_bar.remove(child)
            child = nxt

        if not self._pending_attachments:
            self._attachment_bar.set_visible(False)
            return

        for path in self._pending_attachments:
            self._attachment_bar.insert(self._make_chip(path), -1)
        self._attachment_bar.set_visible(True)

    def _has_icon(self, name: str) -> bool:
        display = self.get_display() or Gdk.Display.get_default()
        if display is None:
            return False
        return Gtk.IconTheme.get_for_display(display).has_icon(name)

    def _make_chip(self, path: str) -> Gtk.Widget:
        chip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        chip.add_css_class("attachment-chip")
        chip.add_css_class("card")

        if self.assistant.is_image(path) or self.assistant.is_svg(path):
            icon_name = "image-x-generic-symbolic"
        elif self.assistant.is_html(path) and self._has_icon("text-html-symbolic"):
            # Nem todo tema de ícones tem esse; sem ele, o clipe padrão.
            icon_name = "text-html-symbolic"
        else:
            icon_name = "mail-attachment-symbolic"
        icon = Gtk.Image.new_from_icon_name(icon_name)
        chip.append(icon)

        label = Gtk.Label(label=os.path.basename(path))
        label.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        label.set_max_width_chars(24)
        label.set_tooltip_text(path)
        chip.append(label)

        remove = Gtk.Button()
        remove.set_icon_name("window-close-symbolic")
        remove.add_css_class("flat")
        remove.add_css_class("circular")
        remove.set_tooltip_text(_("Remover anexo"))
        remove.connect("clicked", lambda *_: self._remove_attachment(path))
        chip.append(remove)
        return chip

    # ------------------------------------------------------------------ #
    # Ações do menu                                                        #
    # ------------------------------------------------------------------ #

    def _reset_chat_view(self) -> None:
        """Limpa a área de chat e o estado da conversa atual (sem apagar disco)."""
        if self.assistant.is_busy():
            self.assistant.cancel()
        self._cancel_stream_render()
        self._streaming_row = None
        self._messages = []
        self._older_messages = []
        self._older_button = None
        self._current_conv_id = None
        self._update_active_conv_dot()
        self._created_at = None
        self._reasoning_effort = self.config.reasoning_effort
        self._token_saving = False
        self._update_token_saving_button()
        self._clear_attachments()

        child = self._messages_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._messages_box.remove(child)
            child = nxt

        self._placeholder = None
        self._show_placeholder()
        self._set_busy(False)
        self._refresh_chat_search()
        self._update_export_action()

        # O grab_focus precisa esperar o reset da UI terminar; feito na hora,
        # o widget ainda não está mapeado e o foco não gruda.
        def _grab_input_focus() -> bool:
            self._input_view.grab_focus()
            return False

        GLib.idle_add(_grab_input_focus)

    def _on_new_chat(self, *_args) -> None:
        # A conversa anterior já está salva (persistimos a cada turno), então
        # aqui só abrimos uma conversa nova e limpa.
        self._reset_chat_view()
        if getattr(self, "_conv_list", None) is not None:
            self._conv_list.unselect_all()

    # ------------------------------------------------------------------ #
    # Histórico / persistência                                            #
    # ------------------------------------------------------------------ #

    def _derive_title(self) -> str:
        for message in self._messages:
            if message.get("role") == "user":
                text = (message.get("display") or "").strip()
                first_line = text.splitlines()[0] if text else ""
                first_line = first_line.strip()
                if first_line:
                    return first_line[:50]
        return _("Nova conversa")

    def _conversation_title(self) -> str:
        """Título atual da conversa: o salvo em disco (que inclui um nome
        dado em "Renomear") ou, sem ele, o derivado da 1ª mensagem."""
        if self._current_conv_id is not None:
            saved = self.store.load(self._current_conv_id)
            if saved and saved.get("title"):
                return str(saved["title"])
        return self._derive_title()

    def _persist(self) -> None:
        if not self._messages:
            return
        if self._current_conv_id is None:
            self._current_conv_id = self.store.new_id()
            self._created_at = time.time()
        self.store.save(self._conversation_snapshot())
        self._reload_sidebar(select_current=True)
        self._update_export_action()

    def _conversation_snapshot(self) -> Dict[str, Any]:
        """Monta o dicionário da conversa aberta, no formato do storage."""
        # Prefere o título salvo em disco: assim um nome dado em "Renomear"
        # vai junto na exportação.
        title = self._conversation_title()
        return {
            "id": self._current_conv_id,
            "title": title,
            "created_at": self._created_at or time.time(),
            "updated_at": time.time(),
            "model": self._current_model(),
            "reasoning_effort": self._reasoning_effort,
            "token_saving": self._token_saving,
            "messages": self._messages,
        }

    # Barra lateral em lotes: cada conversa vira uma linha com ~10 widgets,
    # e com um histórico grande criar todas de uma vez atrasava a abertura da
    # janela (e travava a interface por um instante a cada mensagem salva,
    # que também recarrega a lista). As primeiras linhas — as que cabem na
    # tela e onde fica a conversa aberta, que é a mais recente — são criadas
    # na hora; o resto vem em lotes no ocioso, depois de a janela desenhar.
    _SIDEBAR_FIRST_ROWS = 30
    _SIDEBAR_BATCH_ROWS = 40

    def _reload_sidebar(self, select_current: bool = False) -> None:
        if getattr(self, "_conv_list", None) is None:
            return

        # Uma recarga nova cancela o preenchimento que ainda estiver em curso.
        self._sidebar_generation += 1
        if self._sidebar_fill_source:
            GLib.source_remove(self._sidebar_fill_source)
            self._sidebar_fill_source = 0

        # Remove linhas atuais.
        child = self._conv_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._conv_list.remove(child)
            child = nxt
        self._conv_rows = {}
        self._active_dot_row = None

        metas = self.store.list_meta()
        select_id = self._current_conv_id if select_current else None
        first = metas[: self._SIDEBAR_FIRST_ROWS]
        rest = metas[self._SIDEBAR_FIRST_ROWS:]
        if self._append_conv_rows(first, select_id):
            select_id = None
        if rest:
            generation = self._sidebar_generation
            self._sidebar_fill_source = GLib.idle_add(
                self._fill_sidebar_batch, generation, rest, select_id,
                priority=GLib.PRIORITY_DEFAULT_IDLE,
            )

    def _append_conv_rows(self, metas: List[Dict[str, Any]], select_id: Optional[str]) -> bool:
        """Acrescenta linhas ao fim da lista. Devolve True se selecionou a
        conversa ``select_id``."""
        selected_row = None
        for meta in metas:
            row = self._make_conv_row(meta)
            self._conv_list.insert(row, -1)
            self._conv_rows[meta["id"]] = row
            if meta["id"] == self._current_conv_id:
                self._set_conv_dot(row, True)
                self._active_dot_row = row
            if select_id is not None and meta["id"] == select_id:
                selected_row = row
        if selected_row is not None:
            self._conv_list.select_row(selected_row)
            return True
        return False

    def _fill_sidebar_batch(self, generation: int, remaining: List[Dict[str, Any]],
                            select_id: Optional[str]) -> bool:
        """Callback ocioso: põe mais um lote de conversas na barra lateral."""
        if generation != self._sidebar_generation or getattr(self, "_conv_list", None) is None:
            return False  # recarga mais nova já assumiu
        batch = remaining[: self._SIDEBAR_BATCH_ROWS]
        del remaining[: self._SIDEBAR_BATCH_ROWS]
        if self._append_conv_rows(batch, select_id):
            select_id = None
        if remaining:
            # Reagenda com o select_id atualizado (os argumentos do idle_add
            # são fixos, então em vez de repetir o callback, agenda outro).
            self._sidebar_fill_source = GLib.idle_add(
                self._fill_sidebar_batch, generation, remaining, select_id,
                priority=GLib.PRIORITY_DEFAULT_IDLE,
            )
        else:
            self._sidebar_fill_source = 0
        return False

    # Bolinha da conversa aberta ------------------------------------------

    @staticmethod
    def _set_conv_dot(row: Gtk.ListBoxRow, active: bool) -> None:
        """Mostra ou esconde a bolinha pulsante numa linha da barra lateral."""
        dot = getattr(row, "_active_dot", None)
        if active and dot is None:
            dot = Gtk.Box()
            dot.add_css_class("conv-active-dot")
            dot.set_valign(Gtk.Align.CENTER)
            dot.set_halign(Gtk.Align.CENTER)
            # Folga para o brilho (box-shadow) não encostar no texto nem nos
            # botões que aparecem com o mouse.
            dot.set_margin_start(0)
            dot.set_margin_end(4)
            row._content_box.prepend(dot)
            row._active_dot = dot
        if dot is not None:
            dot.set_visible(active)

    def _update_active_conv_dot(self) -> None:
        """Põe a bolinha na linha da conversa aberta (e tira da anterior).

        Chamado quando a conversa aberta muda sem recarregar a barra lateral
        (abrir outra conversa, "Nova conversa"). Quando a barra é recarregada,
        a linha certa já nasce com a bolinha (_append_conv_rows). Se a linha
        ainda não existe (vem num lote posterior), ela também nasce com a
        bolinha quando chegar."""
        current = self._current_conv_id
        old = self._active_dot_row
        row = self._conv_rows.get(current) if current else None
        if old is not None and old is not row:
            self._set_conv_dot(old, False)
        if row is not None:
            self._set_conv_dot(row, True)
        self._active_dot_row = row

    def _make_conv_row(self, meta: Dict[str, Any]) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.set_name(meta["id"])
        # Usado por _filter_conv_row() pra busca por nome, sem diferenciar
        # maiúsculas/minúsculas.
        row._search_title = str(meta.get("title", "")).lower()
        # Grupo por data (ver _conv_list_header).
        row._group_key, row._group_label = self._conv_group(meta.get("updated_at"))

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(8)
        box.set_margin_end(4)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        text_box.set_hexpand(True)

        title = Gtk.Label(label=meta["title"])
        title.set_xalign(0.0)
        title.set_ellipsize(3)  # END
        title.set_max_width_chars(24)
        text_box.append(title)

        # A data já está no título do grupo; aqui vai só o horário.
        subtitle = Gtk.Label(label=self._conv_time(meta["updated_at"]))
        subtitle.set_xalign(0.0)
        subtitle.add_css_class("caption")
        subtitle.add_css_class("dim-label")
        text_box.append(subtitle)

        box.append(text_box)
        # A bolinha de "conversa aberta" só é criada na linha que precisa
        # dela (ver _set_conv_dot), entre o texto e os botões.
        row._content_box = box
        row._text_box = text_box
        row._active_dot = None

        # Botões ocultos por padrão — aparecem só no hover.
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        btn_box.set_visible(False)
        btn_box.set_valign(Gtk.Align.CENTER)

        rename = Gtk.Button()
        rename.set_icon_name("document-edit-symbolic")
        rename.add_css_class("flat")
        rename.add_css_class("conv-action")
        rename.set_tooltip_text(_("Renomear"))
        rename.connect(
            "clicked",
            lambda *_: self._on_rename_conv(meta["id"], meta["title"]),
        )
        btn_box.append(rename)

        export = Gtk.Button()
        export.set_icon_name("document-save-symbolic")
        export.add_css_class("flat")
        export.add_css_class("conv-action")
        export.set_tooltip_text(_("Exportar conversa…"))
        export.connect("clicked", lambda *_: self._on_export_conv(meta["id"]))
        btn_box.append(export)

        delete = Gtk.Button()
        delete.set_icon_name("user-trash-symbolic")
        delete.add_css_class("flat")
        delete.add_css_class("conv-action")
        delete.set_tooltip_text(_("Excluir"))
        delete.connect("clicked", lambda *_: self._on_delete_conv(meta["id"]))
        btn_box.append(delete)

        box.append(btn_box)
        row.set_child(box)

        # Mostra/oculta os botões conforme o mouse entra/sai da linha.
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda *_: btn_box.set_visible(True))
        motion.connect("leave", lambda *_: btn_box.set_visible(False))
        row.add_controller(motion)

        return row

    def _on_conv_activated(self, _listbox, row: Gtk.ListBoxRow) -> None:
        conv_id = row.get_name()
        if conv_id and conv_id != self._current_conv_id:
            self._load_conversation(conv_id)
        # Em modo recolhido, esconde a sidebar após escolher.
        if self._split_view.get_collapsed():
            self._split_view.set_show_sidebar(False)

    def _load_conversation(self, conv_id: str) -> None:
        data = self.store.load(conv_id)
        if data is None:
            self._toast(_("Não foi possível abrir a conversa."))
            self._reload_sidebar()
            return

        if self.assistant.is_busy():
            self.assistant.cancel()
        self._cancel_stream_render()
        self._streaming_row = None
        self._clear_attachments()

        self._current_conv_id = conv_id
        self._update_active_conv_dot()
        self._created_at = float(data.get("created_at", 0) or time.time())
        # Conversas de antes do botão 💭 não têm o campo: usam o padrão das
        # conversas novas.
        self._reasoning_effort = (
            self.store.clean_reasoning_effort(data.get("reasoning_effort"))
            or self.config.reasoning_effort
        )
        self._token_saving = bool(data.get("token_saving", False))
        self._update_token_saving_button()
        self._messages = [
            {
                "role": m.get("role", "user"),
                "content": m.get("content", ""),
                "display": m.get("display", m.get("content", "")),
                "tokens": m.get("tokens"),
                "cost": m.get("cost"),
                **{
                    key: m[key]
                    for key in ("sources", "web_searches", "cached_tokens")
                    if m.get(key)
                },
            }
            for m in data.get("messages", [])
            if isinstance(m, dict)
        ]

        model = data.get("model")
        if model:
            self._select_model(model)

        # Recria as bolhas.
        child = self._messages_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._messages_box.remove(child)
            child = nxt
        self._placeholder = None
        self._older_button = None
        self._older_messages = []

        if not self._messages:
            self._show_placeholder()
        else:
            # Só as mensagens mais recentes viram bolha agora; as antigas
            # esperam o usuário rolar até o topo (ver _render_older_messages).
            split = self._initial_render_split(self._messages)
            self._older_messages = list(self._messages[:split])
            for message in self._messages[split:]:
                self._messages_box.append(self._make_message_row(message))
            self._sync_older_button()

        self._set_busy(False)
        self._update_export_action()
        self._scroll_to_bottom(force=True)
        self._fade_in_messages()
        GLib.idle_add(lambda: self._input_view.grab_focus() and False)
        # Com a busca aberta, procura o mesmo termo na conversa recém-aberta.
        # Espera o layout das bolhas novas para conseguir rolar até o
        # resultado.
        GLib.idle_add(lambda: self._refresh_chat_search() and False)

    # ------------------------------------------------------------------ #
    # Fade ao abrir uma conversa                                           #
    # ------------------------------------------------------------------ #
    #
    # As bolhas da conversa anterior saem e as da nova entram no mesmo ciclo
    # do loop, então a troca era um corte seco. Agora a área de mensagens
    # surge da transparência. Só a área de mensagens anima: cabeçalho, barra
    # lateral e campo de entrada ficam parados.
    #
    # Como é uma animação do libadwaita, ela respeita a preferência do
    # sistema de desligar animações (e não roda com a janela escondida):
    # nesses casos o valor vai direto ao fim, sem fade.
    #
    # O fade começa já com a rolagem até o fim agendada (ver
    # _load_conversation), então o salto para a última mensagem acontece
    # enquanto o conteúdo ainda está transparente.

    _CONV_FADE_MS = 320

    def _fade_in_messages(self) -> None:
        widget = self._messages_box
        animation = getattr(self, "_conv_fade", None)
        if animation is None:
            try:
                target = Adw.PropertyAnimationTarget.new(widget, "opacity")
            except (AttributeError, TypeError):
                # libadwaita < 1.2: sem PropertyAnimationTarget.
                target = Adw.CallbackAnimationTarget.new(widget.set_opacity)
            animation = Adw.TimedAnimation.new(
                widget, 0.0, 1.0, self._CONV_FADE_MS, target
            )
            animation.set_easing(Adw.Easing.EASE_OUT_CUBIC)
            # Guardado em self: sem referência, o Python descartaria a
            # animação no meio. Reaproveitado nas próximas aberturas.
            self._conv_fade = animation
        # Abrir outra conversa no meio do fade recomeça do zero.
        animation.reset()
        widget.set_opacity(0.0)
        animation.play()

    # ------------------------------------------------------------------ #
    # Renderização sob demanda                                             #
    # ------------------------------------------------------------------ #
    #
    # O GTK calcula o layout de TODAS as bolhas da caixa de mensagens ao
    # abrir uma conversa, mesmo as que estão fora da tela — e o custo de um
    # label com quebra de linha cresce com o tamanho do texto. Numa conversa
    # longa (ou com respostas enormes) isso travava a janela por segundos.
    # Por isso só as mensagens mais recentes, até um orçamento de
    # caracteres, viram bolha ao abrir; as antigas entram em lotes quando o
    # usuário rola até o topo (ou clica no botão de lá). A busca na conversa
    # mostra todas antes de procurar.

    # Orçamento (em caracteres exibidos) da abertura e de cada lote.
    _RENDER_BUDGET_CHARS = 24000
    # Mínimo de mensagens por vez, mesmo que estourem o orçamento.
    _RENDER_MIN_MESSAGES = 6
    # Uma mensagem conta no máximo isto: blocos de código grandes aparecem
    # recolhidos (ui/markup.py), então o texto bruto superestima o custo.
    _RENDER_COST_CAP = 8000

    @classmethod
    def _render_cost(cls, message: Dict[str, Any]) -> int:
        return min(len(str(message.get("display") or "")), cls._RENDER_COST_CAP) + 200

    @classmethod
    def _batch_start(cls, messages: List[Dict[str, Any]]) -> int:
        """Índice a partir do qual ``messages[índice:]`` cabe num lote:
        conta de trás para frente até estourar o orçamento."""
        total = 0
        index = len(messages)
        while index > 0:
            cost = cls._render_cost(messages[index - 1])
            count = len(messages) - index
            if count >= cls._RENDER_MIN_MESSAGES and total + cost > cls._RENDER_BUDGET_CHARS:
                break
            total += cost
            index -= 1
        # Não começa o lote com a resposta separada da pergunta dela.
        if 0 < index < len(messages) and messages[index].get("role") == "assistant":
            index -= 1
        return index

    _initial_render_split = _batch_start

    def _make_message_row(self, message: Dict[str, Any]) -> MessageRow:
        row = MessageRow(message["role"], message["display"])
        if message["role"] == "assistant":
            row.set_usage(
                message.get("tokens"),
                message.get("cost"),
                message.get("web_searches"),
                message.get("cached_tokens"),
            )
            if message.get("sources"):
                row.set_sources(message["sources"])
        return row

    def _sync_older_button(self) -> None:
        """Cria, atualiza ou remove o botão do topo da conversa."""
        count = len(self._older_messages)
        if not count:
            if self._older_button is not None:
                self._messages_box.remove(self._older_button)
                self._older_button = None
            return
        if self._older_button is None:
            button = Gtk.Button()
            button.add_css_class("flat")
            button.add_css_class("pill")
            button.set_halign(Gtk.Align.CENTER)
            button.set_margin_top(4)
            button.set_margin_bottom(8)
            button.connect("clicked", lambda *_a: self._render_older_messages())
            self._messages_box.prepend(button)
            self._older_button = button
        self._older_button.set_label(
            ngettext("Mostrar {n} mensagem anterior", "Mostrar {n} mensagens anteriores", count)
            .format(n=count)
        )

    def _on_scroll_edge_reached(self, _scroller, position) -> None:
        if position == Gtk.PositionType.TOP and self._older_messages:
            self._render_older_messages()

    def _keep_scroll_position_on_growth(self) -> None:
        """Bolhas novas vão entrar ACIMA do que está na tela: quando o
        layout delas sair, compensa a rolagem pela altura acrescentada."""
        adjustment = self._scroller.get_vadjustment()
        old_upper = adjustment.get_upper()
        old_value = adjustment.get_value()
        state = {"handler": 0}

        def release() -> bool:
            if state["handler"]:
                adjustment.disconnect(state["handler"])
                state["handler"] = 0
            return False

        def keep_position(adj, _pspec) -> None:
            release()
            adj.set_value(old_value + (adj.get_upper() - old_upper))

        state["handler"] = adjustment.connect("notify::upper", keep_position)
        # Se a altura não mudar, não deixa o ajuste pendurado para depois.
        GLib.timeout_add(1500, release)

    def _render_older_messages(self, everything: bool = False) -> None:
        """Transforma em bolha o próximo lote de mensagens antigas (ou todas)
        sem tirar do lugar o que está na tela."""
        if not self._older_messages:
            return
        start = 0 if everything else self._batch_start(self._older_messages)
        batch = self._older_messages[start:]
        self._older_messages = self._older_messages[:start]

        if not everything:
            self._keep_scroll_position_on_growth()

        anchor = self._older_button
        for message in batch:
            row = self._make_message_row(message)
            self._messages_box.insert_child_after(row, anchor)
            anchor = row
        self._sync_older_button()

    def _on_delete_conv(self, conv_id: str) -> None:
        self.store.delete(conv_id)
        if conv_id == self._current_conv_id:
            self._reset_chat_view()
        self._reload_sidebar(select_current=True)


    def _on_rename_conv(self, conv_id: str, current_title: str) -> None:
        """Abre um diálogo para renomear a conversa."""
        dialog = Adw.AlertDialog()
        dialog.set_heading(_("Renomear conversa"))
        dialog.set_body(_("Digite o novo nome:"))
        dialog.add_response("cancel", _("Cancelar"))
        dialog.add_response("rename", _("Renomear"))
        dialog.set_default_response("rename")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance(
            "rename", Adw.ResponseAppearance.SUGGESTED
        )

        entry = Gtk.Entry()
        entry.set_text(current_title)
        entry.set_activates_default(True)
        entry.set_margin_top(8)
        dialog.set_extra_child(entry)

        # Seleciona todo o texto para facilitar a edição.
        entry.select_region(0, -1)

        def on_response(d, response):
            if response != "rename":
                return
            new_title = entry.get_text().strip()
            if not new_title or new_title == current_title:
                return
            data = self.store.load(conv_id)
            if data is None:
                return
            data["title"] = new_title
            self.store.save(data)
            self._reload_sidebar(select_current=True)

        dialog.connect("response", on_response)
        dialog.present(self)

    # ------------------------------------------------------------------ #
    # Exportar / importar conversa                                         #
    # ------------------------------------------------------------------ #

    def _update_export_action(self) -> None:
        action = self.lookup_action("export-chat")
        if action is not None:
            action.set_enabled(bool(self._messages))

    @staticmethod
    def _json_file_filters() -> Gio.ListStore:
        filters = Gio.ListStore.new(Gtk.FileFilter)
        json_filter = Gtk.FileFilter()
        json_filter.set_name(_("Conversas do POR.ai (JSON)"))
        json_filter.add_pattern("*.json")
        json_filter.add_mime_type("application/json")
        filters.append(json_filter)
        all_filter = Gtk.FileFilter()
        all_filter.set_name(_("Todos os arquivos"))
        all_filter.add_pattern("*")
        filters.append(all_filter)
        return filters

    @staticmethod
    def _export_file_name(title: str) -> str:
        """Nome de arquivo sugerido a partir do título da conversa."""
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title or "")
        name = re.sub(r"\s+", " ", name).strip(" .")[:60].strip()
        return f"{name or 'conversa'}.json"

    def _on_export_chat(self, *_args) -> None:
        """Menu principal: exporta a conversa aberta."""
        if not self._messages:
            self._toast(_("Abra uma conversa para exportar."))
            return
        # Tira a "foto" da conversa agora: se uma resposta ainda estiver
        # chegando, exporta o que já existe até este momento.
        conversation = self._conversation_snapshot()
        conversation["messages"] = list(self._messages)
        self._export_conversation(conversation)

    def _on_export_conv(self, conv_id: str) -> None:
        """Botão de exportar de uma conversa da barra lateral."""
        if conv_id == self._current_conv_id and self._messages:
            # A aberta pode ter uma resposta chegando: usa o que está na tela.
            self._on_export_chat()
            return
        conversation = self.store.load(conv_id)
        if not conversation or not conversation.get("messages"):
            self._toast(_("Não foi possível abrir a conversa."))
            return
        self._export_conversation(conversation)

    def _export_conversation(self, conversation: Dict[str, Any]) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Exportar conversa"))
        dialog.set_initial_name(self._export_file_name(conversation["title"]))
        filters = self._json_file_filters()
        dialog.set_filters(filters)
        dialog.set_default_filter(filters.get_item(0))
        dialog.save(
            self,
            None,
            lambda d, result: self._on_export_chosen(d, result, conversation),
        )

    def _on_export_chosen(self, dialog, result, conversation: Dict[str, Any]) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return  # usuário cancelou
        path = gfile.get_path() if gfile is not None else None
        if not path:
            self._toast(_("Não foi possível salvar nesse local."))
            return
        try:
            self.store.export_to_file(conversation, path)
        except OSError as exc:
            logger.error("Falha ao exportar conversa: %s", exc)
            self._toast(_("Falha ao exportar a conversa."))
            return
        self._toast(
            _("Conversa exportada para {name}.").format(name=os.path.basename(path))
        )

    def _on_import_chat(self, *_args) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Importar conversa"))
        filters = self._json_file_filters()
        dialog.set_filters(filters)
        dialog.set_default_filter(filters.get_item(0))
        dialog.open(self, None, self._on_import_chosen)

    def _on_import_chosen(self, dialog, result) -> None:
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return  # usuário cancelou
        path = gfile.get_path() if gfile is not None else None
        if not path:
            self._toast(_("Não foi possível abrir esse arquivo."))
            return
        try:
            conversation = self.store.import_from_file(path)
        except ValueError as exc:
            self._toast(str(exc))
            return
        except OSError as exc:
            logger.error("Falha ao importar conversa: %s", exc)
            self._toast(_("Não foi possível ler o arquivo."))
            return

        # Abre a conversa importada e a destaca na barra lateral.
        self._load_conversation(conversation["id"])
        self._reload_sidebar(select_current=True)
        if self._split_view.get_collapsed():
            self._split_view.set_show_sidebar(False)
        self._toast(_("Conversa importada."))

    def _on_refresh_models(self, *_args) -> None:
        if not self.config.is_configured():
            self._toast(_("Configure a chave da API para buscar modelos."))
            return
        if self._models_fetch_running:
            self._toast(_("O catálogo de modelos já está sendo atualizado…"))
            return
        self._toast(_("Buscando catálogo de modelos…"))
        self._start_models_fetch(automatic=False)

    def _start_models_fetch(self, automatic: bool) -> None:
        self._models_fetch_running = True

        def on_done(model_ids: List[str]) -> bool:
            self._models_fetch_running = False
            return self._on_models_fetched(model_ids, automatic=automatic)

        def on_error(message: str) -> bool:
            self._models_fetch_running = False
            if automatic:
                # Sem rede ao abrir o app etc.: não incomoda. Como o horário
                # não foi registrado, tenta de novo na próxima checagem.
                logger.info("Atualização automática de modelos falhou: %s", message)
            else:
                self._toast(message)
            return False

        self.assistant.fetch_models(on_done=on_done, on_error=on_error)

    def _maybe_auto_update_models(self) -> bool:
        """Atualiza o catálogo se a opção estiver ligada e já tiver passado
        24h desde a última atualização. Chamado via GLib (retorna False)."""
        if (
            self.config.is_configured()
            and not self._models_fetch_running
            and not self._prefs_open
            and self.config.models_update_due(time.time())
        ):
            logger.info("Atualizando o catálogo de modelos automaticamente.")
            self._start_models_fetch(automatic=True)
        return False

    def _auto_update_models_tick(self) -> bool:
        self._maybe_auto_update_models()
        return True  # timer periódico: continua ativo

    def _on_models_fetched(self, model_ids: List[str], automatic: bool = False) -> bool:
        if not model_ids:
            if not automatic:
                if self.config.privacy_filter == "zdr":
                    self._toast(
                        _("Nenhum modelo com retenção zero disponível. A lista "
                          "anterior foi mantida.")
                    )
                else:
                    self._toast(_("Nenhum modelo retornado."))
            return False
        current = self._current_model()
        # model_ids são só os do OpenRouter; os da Maritaca já foram gravados
        # em config.maritaca_models pelo ChatAssistant.fetch_models.
        self.config.models = model_ids
        # Vale para a atualização manual também: quem acabou de atualizar
        # pelo menu não precisa de outra automática nas próximas 24h.
        self.config.set("models_updated_at", int(time.time()))
        self.config.save()
        available = self.config.available_models
        self._model_list = list(available)
        self._select_model(current if current in available else available[0])
        count = len(available)
        zdr = self.config.privacy_filter == "zdr"
        if automatic:
            if zdr:
                msg = ngettext(
                    "Catálogo atualizado automaticamente: {n} modelo com retenção zero.",
                    "Catálogo atualizado automaticamente: {n} modelos com retenção zero.",
                    count)
            else:
                msg = ngettext(
                    "Catálogo atualizado automaticamente: {n} modelo.",
                    "Catálogo atualizado automaticamente: {n} modelos.",
                    count)
        elif zdr:
            msg = ngettext("{n} modelo disponível com retenção zero.",
                           "{n} modelos disponíveis com retenção zero.", count)
        else:
            msg = ngettext("{n} modelo disponível.", "{n} modelos disponíveis.", count)
        self._toast(msg.format(n=count))
        # Primeira vez com o catálogo carregado: apresenta o menu e o seletor.
        GLib.timeout_add(600, self._maybe_show_tour)
        return False

    def _check_update_silently(self) -> bool:
        if not self._updater:
            return False
        self._updater.check_async(
            on_update_available=lambda release, local: GLib.idle_add(
                self._show_update_dialog, release, local
            ),
            # Silencioso na UI, mas registrado para depuração.
            on_no_update=lambda: logger.debug("Verificação silenciosa: já atualizado."),
            on_error=lambda msg: logger.info("Verificação silenciosa falhou: %s", msg),
        )
        return False

    def _on_check_update(self, *_args) -> None:
        if not self._updater:
            self._toast(_("Verificação de atualizações não disponível."))
            return
        self._toast(_("Verificando atualizações…"))
        self._updater.check_async(
            on_update_available=lambda release, local: GLib.idle_add(
                self._show_update_dialog, release, local
            ),
            on_no_update=lambda: GLib.idle_add(
                self._toast, _("O POR.ai já está na versão mais recente.")
            ),
            on_error=lambda msg: GLib.idle_add(
                self._toast, _("Não foi possível verificar atualizações: {error}").format(error=msg)
            ),
        )

    def _show_update_dialog(self, release: dict, local_version: str) -> bool:
        logger.info(
            "Abrindo diálogo de atualização (local=%s, remota=%s).",
            local_version, release.get("tag_name"),
        )
        if _UPDATE_AVAILABLE:
            UpdateDialog(self, release, local_version, self._updater)
        return False

    def _on_preferences(self, *_args) -> None:
        #Sem chave=fluxo inicial de ativação; Com chave, mostra próximo passo.
        needs_key = not self.config.is_configured()
        prefs = PreferencesWindow(self, self.config, on_saved=self._on_prefs_saved)
        self._prefs_open = True
        privacy_before = self.config.privacy_filter

        def on_prefs_closed(*_args) -> None:
            self._prefs_open = False
            if (
                self.config.privacy_filter != privacy_before
                and self.config.is_configured()
                and self.config.get(self._MODELS_HINT_KEY, False)
            ):
                # "Retenção zero" filtra o catálogo: ao ligar ou desligar,
                # a lista precisa ser baixada de novo. (Na primeira
                # execução quem cuida disso é o guia — ver balão 2.)
                GLib.idle_add(self._on_refresh_models)
            else:
                GLib.idle_add(self._maybe_auto_update_models)

        prefs.connect("destroy", on_prefs_closed)
        if needs_key and isinstance(prefs, Gtk.Widget):
            prefs.connect(
                "unmap",
                lambda *_: GLib.timeout_add(400, self._maybe_show_models_hint),
            )
        prefs.present()

    # ------------------------------------------------------------------ #
    # Guia de primeira execução                                            #
    # ------------------------------------------------------------------ #

    # Quatro balões, sempre um de cada vez:
    #
    #   1. depois de configurar a chave   → no menu: filtro de privacidade
    #                                       (vem antes porque "Retenção
    #                                       zero" muda a lista de modelos)
    #   2. logo depois do 1               → no menu: "carregar os modelos"
    #                                       (agora ou sempre automático)
    #   3. depois de atualizar os modelos → no menu: Preferências e Temas
    #   4. logo depois do 3               → no seletor: "escolha o modelo"
    #
    # A dupla 1+2 e a dupla 3+4 aparecem uma única vez por computador; as
    # chaves abaixo registram isso na config.
    _MODELS_HINT_KEY = "models_hint_shown"
    _TOUR_HINT_KEY = "tour_hints_shown"

    def _maybe_show_models_hint(self) -> bool:
        """Mostra o balão do menu se a chave acabou de ser configurada e o
        balão ainda não foi exibido neste computador.

        Chamado via GLib.timeout_add, então retorna False para não repetir.
        """
        # O filtro de privacidade e o catálogo do balão 1+2 são do OpenRouter;
        # quem usa só a Maritaca já tem os modelos e não precisa do guia. Se
        # a chave do OpenRouter for configurada depois, o guia aparece então.
        if (
            self._hint is None
            and self.config.has_openrouter_key
            and not self.config.get(self._MODELS_HINT_KEY, False)
            and self._menu_button.get_mapped()
        ):
            self._show_privacy_hint()
            self.config.set(self._MODELS_HINT_KEY, True)
            self.config.save()
        return False

    def _show_privacy_hint(self) -> None:
        """Balão 1: escolha do filtro de privacidade, direto no balão. Vem
        antes de carregar os modelos porque "Retenção zero" filtra a lista."""
        self._show_hint(
            self._menu_button,
            _("Antes: quem pode receber suas mensagens?"),
            _("Com Retenção zero, só aparecem modelos com provedores que não "
              "guardam nem treinam com elas. Você pode mudar isso depois em "
              "Preferências ▸ OpenRouter ▸ Privacidade."),
            [
                (_("Todos"), lambda _b: self._on_privacy_hint_choice(""), False),
                (_("Sem treino"), lambda _b: self._on_privacy_hint_choice("no_training"), False),
                (_("Retenção zero"), lambda _b: self._on_privacy_hint_choice("zdr"), False),
            ],
        )

    def _on_privacy_hint_choice(self, value: str) -> None:
        """Grava a escolha (a mesma opção de Preferências) e segue para o
        balão de carregar os modelos."""
        self.config.privacy_filter = value
        self.config.save()
        self._show_models_hint()

    def _show_models_hint(self) -> None:
        """Balão 2: ancorado no botão de menu, explicando o próximo passo."""
        self._show_hint(
            self._menu_button,
            _("Próximo passo: carregar os modelos"),
            _("Clique em Atualizar agora. Depois, você pode atualizar por este "
              "menu quando quiser, ou deixar automático: o app atualiza ao "
              "abrir, no máximo uma vez por dia."),
            [
                (_("Deixar automático"), self._on_models_hint_auto, False),
                (_("Atualizar agora"), self._on_models_hint_refresh, True),
            ],
        )

    def _on_models_hint_refresh(self, _button) -> None:
        """Atalho do balão: faz o mesmo que o item do menu."""
        self._on_refresh_models()

    def _on_models_hint_auto(self, _button) -> None:
        """Liga a atualização automática (a mesma opção de Preferências) e
        já faz a primeira atualização, que registra o horário das 24h."""
        self.config.set("auto_update_models", True)
        self.config.save()
        self._on_refresh_models()

    def _maybe_show_tour(self) -> bool:
        """Depois de atualizar os modelos, apresenta o menu (balão 3) e, em
        seguida, o seletor de modelo (balão 4) — uma única vez.

        Chamado via GLib.timeout_add, então retorna False para não repetir.
        """
        if (
            not self.config.get(self._TOUR_HINT_KEY, False)
            and self._menu_button.get_mapped()
        ):
            self.config.set(self._TOUR_HINT_KEY, True)
            self.config.save()
            self._show_menu_hint()
        return False

    def _show_menu_hint(self) -> None:
        """Balão 3: no mesmo botão de menu, apontando Preferências e Temas."""
        self._model_hint_pending = True
        self._show_hint(
            self._menu_button,
            _("Deixe o POR.ai do seu jeito"),
            _("Neste menu, em Preferências, você configura o comportamento "
              "da IA. Em Temas, altera as cores da interface."),
            [(_("Próximo"), self._show_model_hint, True)],
        )

    def _show_model_hint(self, *_args) -> bool:
        """Balão 4: no seletor de modelo. Só aparece na sequência do balão 3.

        Também é chamado via GLib.timeout_add (ver _on_menu_popover_closed),
        por isso retorna False.
        """
        if self._model_hint_pending:
            self._model_hint_pending = False
            self._show_hint(
                self._model_button,
                _("Escolha o modelo"),
                _("Clique aqui para escolher o modelo desejado."),
                [(_("Entendi"), self._dismiss_hint, True)],
            )
        return False

    def _on_menu_popover_closed(self, *_args) -> None:
        # O menu foi aberto com o balão 3 na tela (o que o fecha): em vez
        # de perder o balão 4, ele aparece assim que o menu for fechado.
        if self._model_hint_pending:
            GLib.timeout_add(300, self._show_model_hint)

    def _on_model_selector_opened(self, *_args) -> None:
        self._model_hint_pending = False
        self._dismiss_hint()

    def _show_hint(self, anchor: Gtk.Widget, title: str, body: str, actions) -> None:
        """Abre um balão guia ancorado em ``anchor``, fechando o anterior.

        ``actions`` é uma lista de ``(rótulo, callback, destacado)``; o
        callback recebe o botão clicado, como em qualquer sinal "clicked".
        Todos os botões usam a cor de destaque do sistema, para os balões
        terem uma estética só; ``destacado`` fica por compatibilidade.
        """
        self._dismiss_hint()

        popover = Gtk.Popover()
        popover.set_position(Gtk.PositionType.BOTTOM)
        popover.set_autohide(False)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        title_label = Gtk.Label(label=title)
        title_label.add_css_class("heading")
        title_label.set_xalign(0.0)
        box.append(title_label)

        body_label = Gtk.Label(label=body)
        body_label.set_wrap(True)
        body_label.set_max_width_chars(36)
        body_label.set_xalign(0.0)
        box.append(body_label)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        buttons.set_halign(Gtk.Align.END)
        for label, callback, suggested in actions:
            button = Gtk.Button(label=label)
            button.add_css_class("suggested-action")
            button.connect("clicked", callback)
            buttons.append(button)
        box.append(buttons)

        popover.set_child(box)
        popover.set_parent(anchor)
        self._hint = popover
        popover.popup()

    def _dismiss_hint(self, *_args) -> None:
        popover, self._hint = self._hint, None
        if popover is None:
            return
        popover.popdown()
        # Popover com set_parent() manual precisa ser desligado do pai à mão.
        # Em idle porque isto pode rodar de dentro do clique de um botão que
        # é filho do próprio popover.
        GLib.idle_add(self._unparent_popover, popover)

    @staticmethod
    def _unparent_popover(popover: Gtk.Popover) -> bool:
        if popover.get_parent() is not None:
            popover.unparent()
        return False

    # ------------------------------------------------------------------ #
    # Esquema de cores                                                      #
    # ------------------------------------------------------------------ #

    def _apply_color_scheme(self, scheme_id: str) -> None:
        """Instala o CSS do esquema escolhido, substituindo o anterior."""
        display = Gdk.Display.get_default()
        if display is None:
            return
        if self._scheme_provider is not None:
            Gtk.StyleContext.remove_provider_for_display(display, self._scheme_provider)
            self._scheme_provider = None
        self._scheme_provider = color_schemes.apply_scheme(display, scheme_id)
        # Sincroniza o fundo do campo de entrada (GtkSourceView tem scheme
        # próprio, que não segue @view_bg_color/@card_bg_color via CSS).
        if hasattr(self, "_input_view"):
            self._apply_source_style_scheme(scheme_id)

    def _on_color_scheme(self, *_args) -> None:
        current = self.config.get("color_scheme", color_schemes.SYSTEM_SCHEME_ID)
        theme_win = ThemeWindow(
            self, self.config, current, on_selected=self._on_scheme_selected
        )
        theme_win.present()

    def _on_scheme_selected(self, scheme_id: str) -> None:
        self.config.set("color_scheme", scheme_id)
        self.config.save()
        self._apply_color_scheme(scheme_id)

    def _prompt_for_api_key(self) -> bool:
        """Abre as Preferências pedindo a chave da API na primeira execução
        (ou sempre que config.is_configured() for False).

        Chamado via GLib.idle_add/timeout, então deve retornar False para não
        ser reagendado; também é chamado diretamente ao tentar enviar uma
        mensagem sem chave configurada (ver _on_send_clicked).
        """
        self._toast(
            _("Configure sua chave da API do OpenRouter ou da Maritaca para começar.")
        )
        self._on_preferences()
        return False

    def _on_prefs_saved(self) -> None:
        current = self._current_model()
        models = self.config.available_models
        self._model_list = list(models)
        self._select_model(current if current in models else self.config.default_model)
        # Aplica imediatamente a mudança da preferência de bandeja.
        self.get_application().apply_tray_setting()
        # A chave da API pode ter mudado (ou sido definida agora).
        self._prewarm_models()

    def _prewarm_models(self) -> bool:
        self.assistant.prewarm_model_cache()
        return False

    def _on_about(self, *_args) -> None:
        about = Adw.AboutWindow(
            transient_for=self,
            application_name="POR.ai",
            application_icon="por-ai",
            version=APP_VERSION,
            developer_name=_("Narayan L. Silva - feito com Claude Sonnet"),
            comments=(
                _("Personal Own Router AI — um chat com modelos do OpenRouter e "
                  "da Maritaca, "
                  "rodando localmente para manter o controle dos seus arquivos.")
            ),
            license_type=Gtk.License.GPL_3_0,
            website="https://github.com/narayanls/por-ai",
        )
        about.present()
