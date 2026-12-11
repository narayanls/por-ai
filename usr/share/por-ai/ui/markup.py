"""
Conversão de Markdown para Pango markup.

Cobre os elementos mais comuns que modelos de IA retornam:
  * Links [texto](url) e URLs nuas → <a href="...">...</a>  (clicáveis)
  * **negrito** / __negrito__      → <b>...</b>
  * *itálico* / _itálico_         → <i>...</i>
  * `código inline`               → <tt>...</tt>
  * ```bloco de código```         → <tt> com fundo diferente
  * # Títulos (H1–H3)             → <big><b> / <b> / <i>
  * Listas - item / * item        → • item
  * Linhas horizontais ---        → linha de traços

O Pango markup é um subconjunto de XML, então os caracteres
especiais do texto puro (<, >, &) são escapados antes de aplicar
as tags, para não quebrar a renderização.

ORDEM DE PROCESSAMENTO
----------------------
Blocos de código, código inline e links são extraídos para placeholders
ANTES de qualquer regra de inline. Isso é obrigatório para os links: o
href de um arquivo local (file:///home/joao_silva/...) contém `_` e `-`
com frequência, e se as regras de negrito/itálico rodassem sobre ele o
resultado seria um href com tags Pango dentro — markup inválido que o
Gtk.Label rejeita silenciosamente.

Listas são convertidas antes do itálico, senão "* item" é lido como
abertura de itálico e a linha inteira é destruída.

BLOCOS DE CÓDIGO GRANDES
------------------------
O custo de um ``Gtk.Label`` com quebra de linha cresce muito mais rápido que
o tamanho do texto: para achar a altura certa, o GTK mede o layout do Pango
várias vezes, e uma resposta com um jogo HTML inteiro (centenas de KB)
travava a interface por segundos ao abrir a conversa. Por isso blocos acima
de ``CODE_COLLAPSE_LINES`` linhas ou ``CODE_COLLAPSE_CHARS`` caracteres
aparecem recolhidos: as primeiras linhas e um link
``por-ai-code:<índice>`` que abre o código completo numa janela própria
(ui/code_viewer.py), onde um GtkSourceView aguenta qualquer tamanho. O
texto completo continua em ``MessageRow._text`` (copiar, histórico, API).
``extract_code_blocks`` devolve os blocos com os MESMOS índices dos links.

Um bloco ainda sem cerca de fechamento no fim do texto (resposta chegando
por streaming) também é tratado como código — senão o código inteiro iria
para o label como texto comum enquanto é gerado.
"""

from __future__ import annotations

import re
from typing import List, Tuple

from core.i18n import _, ngettext

# ── Pré-compilação das expressões regulares ──────────────────────────────────

# Blocos de código (``` ... ```)  — processado antes dos inlines.
# group(1) = linha de info (linguagem), group(2) = código.
_RE_CODE_BLOCK = re.compile(
    r"```([^\n]*)\n(.*?)```",
    re.DOTALL,
)
# Bloco aberto e ainda não fechado no fim do texto (streaming). Exige a
# cerca no começo da linha, para "use ``` para..." no meio de uma frase não
# virar código.
_RE_CODE_TAIL = re.compile(r"(?:^|(?<=\n))```([^\n`]*)\n(.*)\Z", re.DOTALL)

# Acima disto o bloco aparece recolhido na bolha (ver docstring).
CODE_COLLAPSE_LINES = 60
CODE_COLLAPSE_CHARS = 6000
# Quanto do bloco recolhido continua visível.
CODE_PREVIEW_LINES = 25
CODE_PREVIEW_CHARS = 2500
# Esquema dos links que abrem o código completo (tratado em MessageRow).
CODE_LINK_SCHEME = "por-ai-code:"

# Código inline: `código`
_RE_CODE_INLINE = re.compile(r"`([^`\n]+)`")

# Links Markdown: [texto](url) — inclui file:// para arquivos gerados
# localmente pelo assistant.py (imagens e planilhas).
_RE_LINK = re.compile(r"\[([^\]\n]+)\]\(((?:https?|file)://[^\)\s]+)\)")

# URLs nuas: http://, https:// ou file:// soltas no texto.
_RE_URL_BARE = re.compile(r"((?:https?|file)://[^\s\)<>\"]+)")

# Os dois juntos, para achar os links na ordem em que aparecem. A alternativa
# do Markdown vem primeiro: a URL de dentro de [](...) é consumida com o link
# e não aparece de novo como URL nua (mesma regra de md_to_pango).
_RE_ANY_LINK = re.compile(f"{_RE_LINK.pattern}|{_RE_URL_BARE.pattern}")

# Título H1 (# Texto)
_RE_H1 = re.compile(r"^#{1}\s+(.+)$", re.MULTILINE)
# Título H2 (## Texto)
_RE_H2 = re.compile(r"^#{2}\s+(.+)$", re.MULTILINE)
# Título H3 (### Texto)
_RE_H3 = re.compile(r"^#{3,}\s+(.+)$", re.MULTILINE)

# Listas: linhas que começam com - ou * seguidos de espaço.
_RE_LIST = re.compile(r"^[ \t]*[\-\*][ \t]+(.+)$", re.MULTILINE)

# Linha horizontal: --- ou *** sozinhos na linha.
_RE_HR = re.compile(r"^(\-{3,}|\*{3,})$", re.MULTILINE)

# Negrito: **texto** ou __texto__ (sem DOTALL: não atravessa parágrafos).
_RE_BOLD = re.compile(
    r"\*\*(?!\s)([^\n]+?)(?<!\s)\*\*"
    r"|(?<![\w_])__(?!\s)([^\n]+?)(?<!\s)__(?![\w_])"
)

# Itálico: *texto* ou _texto_.
#   (?<![\w*]) / (?![\w*])  → não dispara no meio de snake_case nem em
#                             restos de ** que sobraram do negrito
#   (?!\s) / (?<!\s)        → "* item" de lista não abre itálico
#   [^*\n] / [^_\n]         → não atravessa linhas
_RE_ITALIC = re.compile(
    r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])"
    r"|(?<![\w_])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w_])"
)


# ── Placeholders ─────────────────────────────────────────────────────────────
# Protegem trechos que não podem sofrer as regras de inline. O \x00 não
# aparece em texto vindo do modelo e sobrevive ao _escape().

_PH_CODE = "\x00CODE\x00"
_PH_ICODE = "\x00ICODE\x00"
_PH_LINK = "\x00LINK\x00"


def extract_code_blocks(text: str) -> List[Tuple[str, str]]:
    """Blocos de código de ``text`` como ``[(linguagem, código), ...]``, na
    mesma ordem (e com os mesmos índices) dos links ``por-ai-code:`` gerados
    por ``md_to_pango``."""
    if not text or "```" not in text:
        return []
    blocks: List[Tuple[str, str]] = []
    last_end = 0
    for match in _RE_CODE_BLOCK.finditer(text):
        blocks.append((_language(match.group(1)), match.group(2).rstrip()))
        last_end = match.end()
    tail = _RE_CODE_TAIL.search(text, last_end)
    if tail:
        blocks.append((_language(tail.group(1)), tail.group(2).rstrip()))
    return blocks


def extract_file_links(text: str) -> List[str]:
    """URIs ``file://`` que viram link clicável em ``text``, na ordem em que
    aparecem e sem repetir o mesmo arquivo.

    Usado pela barra de arquivos da bolha (ver MessageRow), que oferece
    "Abrir" e "Abrir na pasta" para planilhas, apresentações, imagens e
    arquivos gerados. Segue as regras de ``md_to_pango``: um ``file://``
    dentro de bloco de código ou de código inline não é link, então também
    não entra aqui.
    """
    if not text or "file://" not in text:
        return []
    if "```" in text:
        text = _RE_CODE_BLOCK.sub("", text)
        text = _RE_CODE_TAIL.sub("", text)
    text = _RE_CODE_INLINE.sub("", text)
    uris: List[str] = []
    for match in _RE_ANY_LINK.finditer(text):
        uri = match.group(2) or match.group(3)
        if uri and uri.startswith("file://") and uri not in uris:
            uris.append(uri)
    return uris


def _language(info: str) -> str:
    """Primeira palavra da linha de info (```python arquivo=x.py → python)."""
    parts = (info or "").strip().split()
    return parts[0].lower() if parts else ""


def _should_collapse(code: str) -> bool:
    return len(code) > CODE_COLLAPSE_CHARS or code.count("\n") >= CODE_COLLAPSE_LINES


def _collapsed_block(code: str, index: int) -> str:
    lines = code.split("\n")
    head = "\n".join(lines[:CODE_PREVIEW_LINES])
    if len(head) > CODE_PREVIEW_CHARS:
        # Código minificado: poucas linhas enormes.
        head = head[:CODE_PREVIEW_CHARS]
    label = "📄 " + _("Ver código completo") + " — " + ngettext(
        "{n} linha", "{n} linhas", len(lines)).format(n=f"{len(lines):,}".replace(",", "."))
    return (
        f"<tt><small>{_escape(head)}\n…</small></tt>\n"
        f'<a href="{CODE_LINK_SCHEME}{index}">{_escape(label)}</a>'
    )


def md_to_pango(text: str, collapse_code: bool = True) -> str:
    """
    Converte texto com Markdown básico para Pango markup.

    O resultado é adequado para ``Gtk.Label.set_markup()``. Com
    ``collapse_code``, blocos de código grandes aparecem recolhidos, com um
    link ``por-ai-code:<índice>`` para o código completo.
    """
    if not text:
        return ""

    # 1) Blocos de código → placeholder.
    code_blocks: list[str] = []

    def _save_code_block(match: re.Match) -> str:
        code = match.group(2).rstrip()
        index = len(code_blocks)
        if collapse_code and _should_collapse(code):
            code_blocks.append(_collapsed_block(code, index))
        else:
            code_blocks.append(f"<tt><small>{_escape(code)}</small></tt>")
        return f"{_PH_CODE}{index}\x00"

    if "```" in text:
        text = _RE_CODE_BLOCK.sub(_save_code_block, text)
        # Bloco ainda aberto no fim (streaming). Os já fechados viraram
        # placeholder, então só sobra a última cerca, se houver.
        text = _RE_CODE_TAIL.sub(_save_code_block, text)

    # 2) Código inline → placeholder. Evita que `*`, `_` dentro de nomes de
    # variáveis (wrap_text, __init__, 2**32) virem negrito/itálico.
    inline_codes: list[str] = []

    def _save_inline_code(match: re.Match) -> str:
        inline_codes.append(f"<tt>{_escape(match.group(1))}</tt>")
        return f"{_PH_ICODE}{len(inline_codes) - 1}\x00"

    text = _RE_CODE_INLINE.sub(_save_inline_code, text)

    # 3) Links → placeholder. Precisa vir antes de negrito/itálico, senão
    # um `_` no caminho do arquivo injeta <i> dentro do href.
    links: list[str] = []

    def _save_link(label: str, url: str) -> str:
        anchor = f'<a href="{_escape(url)}">{_escape(label)}</a>'
        links.append(anchor)
        return f"{_PH_LINK}{len(links) - 1}\x00"

    text = _RE_LINK.sub(lambda m: _save_link(m.group(1), m.group(2)), text)
    # 3b) URLs nuas (as de dentro de [](...) já saíram no passo anterior).
    text = _RE_URL_BARE.sub(lambda m: _save_link(m.group(1), m.group(1)), text)

    # 4) Escapa os caracteres especiais do XML no texto restante.
    text = _escape(text)

    # 5) Títulos (H3 antes de H2 antes de H1 para não conflitar).
    text = _RE_H3.sub(lambda m: f"<i><b>{m.group(1)}</b></i>", text)
    text = _RE_H2.sub(lambda m: f"<b>{m.group(1)}</b>", text)
    text = _RE_H1.sub(lambda m: f"<big><b>{m.group(1)}</b></big>", text)

    # 6) Linha horizontal antes da lista: "***" sozinho não é bullet.
    text = _RE_HR.sub("──────────────────────", text)

    # 7) Listas — ANTES do itálico, senão "* item" abre um <i>.
    text = _RE_LIST.sub(lambda m: f"• {m.group(1)}", text)

    # 8) Negrito (antes do itálico para não confundir ** com *).
    text = _RE_BOLD.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", text)

    # 9) Itálico.
    text = _RE_ITALIC.sub(lambda m: f"<i>{m.group(1) or m.group(2)}</i>", text)

    # 10) Restaura os placeholders (ordem inversa da extração).
    for i, anchor in enumerate(links):
        text = text.replace(f"{_PH_LINK}{i}\x00", anchor)
    for i, block in enumerate(inline_codes):
        text = text.replace(f"{_PH_ICODE}{i}\x00", block)
    for i, block in enumerate(code_blocks):
        text = text.replace(f"{_PH_CODE}{i}\x00", block)

    return text


def escape_plain(text: str) -> str:
    """Escapa texto puro para uso seguro como Pango markup (sem formatação).

    Usado como rede de segurança quando ``md_to_pango`` produz markup
    inválido (ex.: tags que ficam desbalanceadas momentaneamente durante o
    streaming) — garante que o texto continue aparecendo por inteiro, só
    que sem negrito/itálico/código, em vez do label travar sem atualizar.
    """
    return _escape(text)


def _escape(text: str) -> str:
    """Escapa &, < e > para uso em Pango markup."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")