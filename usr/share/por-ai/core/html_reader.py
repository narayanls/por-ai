"""
Leitura de anexos HTML (.html, .htm, .xhtml) para o POR.ai.

Só usa a biblioteca padrão. Uma página pode chegar de dois jeitos muito
diferentes, e cada um pede um tratamento:

* **Página escrita à mão ou gerada pelo próprio modelo** (``index.html`` que
  o app salvou em ``~/.local/share/por-ai/files``, um protótipo, um e-mail
  em HTML): o código-fonte é o que interessa — o usuário quer que o modelo
  revise, corrija ou altere a página. Vai inteiro, como texto.

* **Página salva do navegador** ("Salvar como… página completa"): costuma ter
  centenas de KB de JavaScript minificado, CSS de framework e imagens em
  base64. Mandar isso como texto custaria uma fortuna em tokens e estouraria
  a janela de contexto da maioria dos modelos, sem dizer nada útil. Nesse
  caso o leitor tenta, em ordem:

  1. tirar imagens embutidas (``data:...;base64,...``), que nunca ajudam;
  2. tirar o conteúdo de ``<script>``/``<style>`` e os comentários,
     deixando um marcador no lugar;
  3. se ainda passar do limite, mandar só o texto visível da página
     (título, títulos, parágrafos, listas, tabelas, links), com um aviso
     dizendo que o código-fonte foi omitido.

A codificação é detectada pela BOM, pela declaração ``<meta charset>`` (ou
``http-equiv``) e pelo prólogo XML; se nada disso funcionar, cai para UTF-8
e depois cp1252 com substituição — páginas antigas em português costumam
estar em ISO-8859-1/cp1252 sem declarar.
"""

from __future__ import annotations

import codecs
import re
from html import unescape
from html.parser import HTMLParser
from typing import List, Optional, Tuple

from core.i18n import _

HTML_EXTENSIONS = frozenset({".html", ".htm", ".xhtml"})

# Acima disto (em caracteres) o código-fonte deixa de ir inteiro. ~120 mil
# caracteres ≈ 30-40 mil tokens: cabe com folga nos modelos atuais e ainda
# deixa espaço para a conversa. Uma página feita à mão raramente chega perto.
SOURCE_CHAR_LIMIT = 120_000

# Teto do texto visível extraído (último recurso). Páginas enormes (uma
# documentação inteira num arquivo só) são cortadas aqui, com aviso.
TEXT_CHAR_LIMIT = 200_000

# Quantos bytes do início do arquivo inspecionar atrás da declaração de
# charset. A especificação do HTML manda procurar nos primeiros 1024 bytes;
# usamos uma margem maior porque muita página põe o <meta> depois de um
# monte de comentários ou <link>.
_SNIFF_BYTES = 8192

_RE_META_CHARSET = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9._:\-]+)""", re.IGNORECASE
)
_RE_XML_ENCODING = re.compile(
    rb"""<\?xml[^>]+encoding\s*=\s*["']([A-Za-z0-9._\-]+)["']""", re.IGNORECASE
)

# Imagens/fontes embutidas em base64 (em src, href, url() do CSS etc.).
_RE_DATA_URI = re.compile(
    r"data:([\w.+-]+/[\w.+-]+)((?:;[\w.+-]+=[^;,\s\"')]*)*);base64,[A-Za-z0-9+/=\s]+"
)
_RE_SCRIPT = re.compile(r"(<script\b[^>]*>)(.*?)(</script\s*>)", re.IGNORECASE | re.DOTALL)
_RE_STYLE = re.compile(r"(<style\b[^>]*>)(.*?)(</style\s*>)", re.IGNORECASE | re.DOTALL)
_RE_COMMENT = re.compile(r"<!--(?!\[if).*?-->", re.DOTALL)
_RE_BLANK_LINES = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")


# ── Decodificação ─────────────────────────────────────────────────────────────

def _valid_codec(name: str) -> Optional[str]:
    try:
        return codecs.lookup(name).name
    except (LookupError, TypeError):
        return None


def decode_html(raw: bytes) -> Tuple[str, str]:
    """Decodifica os bytes de uma página. Devolve ``(texto, codificação)``."""
    for bom, encoding in (
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if raw.startswith(bom):
            return raw.decode(encoding, errors="replace"), encoding

    head = raw[:_SNIFF_BYTES]
    declared = None
    match = _RE_META_CHARSET.search(head) or _RE_XML_ENCODING.search(head)
    if match:
        declared = _valid_codec(match.group(1).decode("ascii", "ignore"))
        # Pela especificação do HTML, "iso-8859-1" e "us-ascii" declarados
        # devem ser lidos como windows-1252 (superconjunto, com aspas curvas
        # e travessão nos bytes 0x80-0x9F).
        if declared in ("latin-1", "iso8859-1", "ascii"):
            declared = "cp1252"
        # Declarar UTF-16 numa página sem BOM é quase sempre engano.
        if declared and declared.startswith("utf-16"):
            declared = None

    candidates: List[str] = []
    if declared:
        candidates.append(declared)
    candidates.append("utf-8")
    for encoding in candidates:
        try:
            return raw.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("cp1252", errors="replace"), "cp1252"


# ── Redução do código-fonte ──────────────────────────────────────────────────

def strip_data_uris(source: str) -> str:
    return _RE_DATA_URI.sub(
        lambda m: f"data:{m.group(1)};base64,[conteúdo embutido omitido]", source
    )


def _omit_block(match: "re.Match[str]", kind: str) -> str:
    body = match.group(2)
    if len(body.strip()) <= 400:
        # Scripts/estilos pequenos são, quase sempre, parte do que o usuário
        # escreveu e quer que o modelo veja.
        return match.group(0)
    note = f"/* {len(body)} caracteres de {kind} omitidos */"
    return f"{match.group(1)}{note}{match.group(3)}"


def reduce_source(source: str) -> str:
    """Tira o miolo de scripts/estilos grandes e os comentários."""
    source = _RE_SCRIPT.sub(lambda m: _omit_block(m, "JavaScript"), source)
    source = _RE_STYLE.sub(lambda m: _omit_block(m, "CSS"), source)
    source = _RE_COMMENT.sub("", source)
    return _RE_BLANK_LINES.sub("\n\n", source)


# ── Extração do texto visível ────────────────────────────────────────────────

class _TextExtractor(HTMLParser):
    """Converte HTML em texto legível, com um Markdown mínimo (títulos,
    listas, links) para o modelo entender a estrutura da página."""

    _SKIP = {"script", "style", "noscript", "template", "svg", "math", "head", "iframe"}
    _BLOCK = {
        "address", "article", "aside", "blockquote", "body", "dd", "details",
        "dialog", "div", "dl", "dt", "fieldset", "figcaption", "figure",
        "footer", "form", "header", "hr", "html", "legend", "main", "nav",
        "ol", "p", "pre", "section", "summary", "table", "tbody", "thead",
        "tfoot", "tr", "ul", "caption",
    }
    _HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_depth = 0
        self._pre_depth = 0
        self._parts: List[str] = []
        self._links: List[Optional[str]] = []
        self._cells_in_row = 0

    # Saída ------------------------------------------------------------

    def _newline(self, count: int = 1) -> None:
        text = "".join(self._parts[-3:])
        have = len(text) - len(text.rstrip("\n"))
        if not self._parts:
            return
        if have < count:
            self._parts.append("\n" * (count - have))

    def _emit(self, text: str) -> None:
        if text:
            self._parts.append(text)

    def text(self) -> str:
        raw = "".join(self._parts)
        lines = [line.rstrip() for line in raw.splitlines()]
        out = "\n".join(lines).strip()
        return _RE_BLANK_LINES.sub("\n\n", out)

    # Eventos ----------------------------------------------------------

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        attributes = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
            return
        if tag in self._SKIP:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in self._HEADINGS:
            self._newline(2)
            self._emit("#" * self._HEADINGS[tag] + " ")
        elif tag == "li":
            self._newline(1)
            self._emit("- ")
        elif tag == "br":
            self._emit("\n")
        elif tag == "pre":
            self._pre_depth += 1
            self._newline(2)
        elif tag == "tr":
            self._newline(1)
            self._cells_in_row = 0
        elif tag in ("td", "th"):
            if self._cells_in_row:
                self._emit(" | ")
            self._cells_in_row += 1
        elif tag == "img":
            alt = attributes.get("alt", "").strip()
            if alt:
                self._emit(f"[imagem: {alt}]")
        elif tag == "a":
            href = attributes.get("href", "").strip()
            self._links.append(href if href.startswith(("http://", "https://", "mailto:")) else None)
            return
        elif tag in self._BLOCK:
            self._newline(2 if tag in ("p", "blockquote", "table", "pre") else 1)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in self._SKIP:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "a":
            href = self._links.pop() if self._links else None
            if href:
                self._emit(f" ({href})")
        elif tag in self._HEADINGS:
            self._newline(2)
        elif tag == "pre":
            self._pre_depth = max(0, self._pre_depth - 1)
            self._newline(2)
        elif tag in self._BLOCK or tag == "li":
            self._newline(1)

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() in self._SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._skip_depth:
            return
        if self._pre_depth:
            self._emit(data)
            return
        collapsed = re.sub(r"\s+", " ", data)
        if not collapsed.strip():
            # Espaço entre tags: só importa se separa duas palavras.
            if self._parts and not self._parts[-1].endswith((" ", "\n")):
                self._emit(" ")
            return
        if self._parts and self._parts[-1].endswith("\n"):
            collapsed = collapsed.lstrip()
        self._emit(collapsed)


def extract_text(source: str) -> Tuple[str, str]:
    """Texto visível da página. Devolve ``(título, texto)``."""
    parser = _TextExtractor()
    try:
        parser.feed(source)
        parser.close()
    except Exception:  # pylint: disable=broad-except
        # HTMLParser é tolerante, mas não custa: sem estrutura, ao menos o
        # texto cru sem tags.
        stripped = re.sub(r"<[^>]+>", " ", source)
        return "", re.sub(r"\s+", " ", unescape(stripped)).strip()
    return re.sub(r"\s+", " ", parser.title).strip(), parser.text()


# ── Ponto de entrada ─────────────────────────────────────────────────────────

def read_html(path: str) -> str:
    """Lê um anexo HTML e devolve o texto a enviar ao modelo.

    Levanta ``RuntimeError`` (com mensagem traduzida) se o arquivo não puder
    ser lido ou não tiver conteúdo aproveitável.
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise RuntimeError(_("Erro ao ler arquivo: {error}").format(error=exc)) from exc
    return html_to_prompt_text(raw)


def html_to_prompt_text(raw: bytes) -> str:
    source, _encoding = decode_html(raw)
    if not source.strip():
        raise RuntimeError(_("O arquivo HTML está vazio."))

    source = strip_data_uris(source)
    if len(source) <= SOURCE_CHAR_LIMIT:
        return source

    reduced = reduce_source(source)
    if len(reduced) <= SOURCE_CHAR_LIMIT:
        return (
            _("[Página HTML grande: o conteúdo de scripts/estilos extensos e os "
              "comentários foram omitidos para economizar tokens.]")
            + "\n" + reduced
        )

    title, text = extract_text(source)
    if not text.strip():
        raise RuntimeError(
            _("Não foi possível extrair texto do HTML (a página pode ser gerada "
              "só por JavaScript).")
        )
    truncated = len(text) > TEXT_CHAR_LIMIT
    if truncated:
        text = text[:TEXT_CHAR_LIMIT].rstrip() + "\n…"
    header = _(
        "[Página HTML muito grande ({chars} caracteres de código-fonte): enviado "
        "só o texto visível. Se precisar do código, peça ao usuário um trecho "
        "específico.]"
    ).format(chars=f"{len(source):,}".replace(",", "."))
    if truncated:
        header += "\n" + _("[O texto também foi cortado no fim por ser muito longo.]")
    if title:
        header += f"\n# {title}"
    return f"{header}\n\n{text}"
