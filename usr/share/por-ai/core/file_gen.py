"""
Arquivos completos gerados pelo modelo (scripts, páginas, configs).

Quando o modelo entrega um arquivo inteiro, ele marca o bloco com o nome:

    ```python arquivo=html_gen.py
    ...conteúdo completo...
    ```

O app grava o conteúdo em
``~/.local/share/por-ai/files/<assunto>_<AAAA-MM-DD_HHMM>/html_gen.py``
e troca o bloco por um link. O ``<assunto>`` vem do título da conversa
(ver core/naming.py) ou, sem ele, do nome do primeiro arquivo — assim a
pasta é reconhecível no gerenciador de arquivos, e as versões de uma
mesma conversa ficam lado a lado, em ordem cronológica.

Todos os arquivos de uma mesma resposta vão para a mesma pasta: uma
página dividida em index.html, style.css
e script.js continua funcionando, porque as referências relativas entre
eles batem. Cada resposta ganha uma pasta nova, então pedir ajustes nunca
sobrescreve a versão anterior. O arquivo já sai com o nome certo, e a pessoa
não precisa copiar da bolha (o que levava junto a cerca e o texto em
volta) nem renderizar centenas de linhas de código no rótulo.

Blocos SEM ``arquivo=`` continuam como código na bolha: trechos, exemplos
curtos e comandos de terminal são para ler, não para baixar.

Nem todo modelo segue a instrução: alguns entregam o arquivo inteiro numa
cerca comum (```html). Três camadas evitam que ele se perca:

* ``capabilities_prompt``: a regra completa, na mensagem de sistema;
* ``request_reminder``: um lembrete curto no fim do pedido, só quando ele
  parece pedir um arquivo (modelos menores esquecem a regra quando há
  anexos longos entre o system prompt e a resposta);
* ``tag_unnamed_files``: rede de segurança. Reconhece um arquivo inteiro
  numa cerca sem nome e acrescenta o ``arquivo=`` que faltou.

Duas proteções, porque o conteúdo vem de um LLM:

* Resposta interrompida (limite de tokens, ``finish_reason == "length"``,
  ou botão Parar) com o bloco ainda aberto: o arquivo estaria pela metade, então não é
  gravado — o bloco fica cru e o ChatAssistant mostra o aviso de corte.
* Trechos omitidos ("# ... resto do código igual ..."): o arquivo é
  gravado, mas o link vem com um aviso apontando a linha, porque um
  arquivo com buraco no meio quebra sem dar pista de onde.

Só biblioteca padrão: nenhuma dependência.
"""

from __future__ import annotations

import html
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import naming
from core.i18n import _, ngettext

logger = logging.getLogger(__name__)


def capabilities_prompt() -> str:
    """Texto acrescentado ao system prompt (ver ChatAssistant._inject_capabilities)."""
    return "\n".join([
        "ENTREGA DE ARQUIVOS. Ao entregar um ARQUIVO COMPLETO (página, jogo, "
        "script ou arquivo novo, ou a versão inteira de um arquivo anexado "
        "quando o usuário pedir o arquivo todo ou quando a alteração mudar "
        "boa parte dele), a linha de abertura da cerca TEM que trazer a "
        "linguagem e o nome do arquivo, neste formato exato:",
        "```html arquivo=index.html\n(conteúdo completo do arquivo)\n```",
        "Outros exemplos de linha de abertura: ```python arquivo=html_gen.py "
        "e ```css arquivo=style.css. É o arquivo= que faz o app criar o "
        "arquivo: com ```html sozinho, o usuário NÃO recebe arquivo nenhum. "
        "O nome vai na própria linha da cerca, não na linha de cima nem num "
        "comentário dentro do código.",
        "O conteúdo desse bloco é gravado exatamente como está e entregue ao "
        "usuário como link de download. Por isso, num bloco com arquivo=, "
        "escreva o arquivo inteiro, do início ao fim: NUNCA abrevie com "
        "'...', '# resto do código igual', '// código existente' ou "
        "parecidos. Se o arquivo for grande demais para caber na resposta, "
        "diga isso ao usuário em vez de entregar um arquivo incompleto.",
        "Se o conteúdo do arquivo tiver ``` no início de alguma linha (um "
        "README com exemplos de código, por exemplo), abra e feche o bloco "
        "com quatro crases: ````markdown arquivo=README.md ... ````.",
        "Para uma página, app ou jogo web, prefira UM arquivo .html com o "
        "CSS e o JavaScript embutidos: ele abre direto no navegador com um "
        "clique. Se precisar dividir (index.html, style.css, script.js), "
        "entregue todos na mesma resposta e referencie-os pelo nome "
        "simples (href=\"style.css\"): os arquivos de uma resposta ficam na "
        "mesma pasta.",
        "Ao entregar VÁRIOS arquivos, cada um vai no seu próprio bloco com "
        "arquivo=, um depois do outro. Só diga que entregou um arquivo se o "
        "bloco dele estiver na resposta; se não couberem todos, entregue os "
        "que couberem e diga claramente quais ficaram faltando, para o "
        "usuário pedir em seguida.",
        "Use um nome de arquivo simples, sem pastas (html_gen.py, não "
        "core/html_gen.py). Para alterar um arquivo anexado, use o mesmo "
        "nome dele.",
        "Trechos, exemplos curtos e comandos de terminal vão em cerca "
        "normal, sem arquivo=: eles continuam visíveis na resposta.",
        "Nunca escreva você mesmo um link file:// nem \"Baixar arquivo\": "
        "quem cria o link é o app, a partir do bloco. Se aparecer um link "
        "assim no histórico, ele veio de um bloco com arquivo=.",
        "Não repita o conteúdo do arquivo fora do bloco nem explique que ele "
        "vira um link; fora do bloco, comente só o que mudou ou como usar.",
    ])


# ── Lembrete no pedido ───────────────────────────────────────────────────────

# Conteúdo de anexo dentro da mensagem do usuário (ver ui/window.py): um
# "script" dentro de um PDF anexado não é um pedido de script.
_RE_ATTACHED_BLOCK = re.compile(
    r"--- INÍCIO DO ARQUIVO: .*?(?:--- FIM DO ARQUIVO ---|\Z)", re.DOTALL
)
_RE_FILE_REQUEST = re.compile(
    r"\b(?:arquivos?|files?|archivos?|scripts?|html|css|javascript|"
    r"p[áa]ginas?|web ?pages?|sites?|websites?|landing|jogos?|games?|juegos?|"
    r"apps?|aplicativos?|aplica[çc][ãa]o|programas?|c[óo]digo completo|"
    r"full code)\b",
    re.IGNORECASE,
)


def user_wants_file(content: Any) -> bool:
    """True se a mensagem do usuário parece pedir um arquivo.

    ``content`` é o da API: texto ou lista multimodal. O texto dos anexos
    não conta. Na dúvida devolve True: o custo de errar é um lembrete de
    poucas dezenas de tokens.
    """
    if isinstance(content, list):
        content = "\n".join(
            str(part.get("text") or "") for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    if not isinstance(content, str):
        return False
    return bool(_RE_FILE_REQUEST.search(_RE_ATTACHED_BLOCK.sub("", content)))


def request_reminder() -> str:
    """Lembrete acrescentado ao fim do pedido (ver ChatAssistant._worker)."""
    return (
        "[Lembrete do aplicativo: se a resposta tiver um arquivo completo, "
        "abra a cerca com a linguagem e o nome, por exemplo "
        "```html arquivo=index.html — sem arquivo= o usuário não recebe o "
        "arquivo. Trechos curtos continuam em cerca normal. Não comente este "
        "lembrete.]"
    )


# ── Reconhecimento do bloco ──────────────────────────────────────────────────
#
# A linha de abertura aceita as variações que os modelos produzem mesmo
# instruídos a usar "arquivo=":
#
#   ```python arquivo=html_gen.py      (o formato pedido)
#   ```python file="html_gen.py"       (file, filename, nome, name, path, title)
#   ```python:html_gen.py
#   ```html_gen.py                     (só o nome, com extensão)
#   ```python html_gen.py              (linguagem e nome, sem "arquivo=")
#
# O fechamento `(?:```|\Z)` aceita bloco sem cerca final; quem decide se um
# bloco aberto pode ser gravado é save_generated_files (ver `truncated`).

_RE_FILE_BLOCK = re.compile(
    r"^(?P<indent>[ \t]{0,3})(?P<fence>`{3,})[ \t]*(?P<info>[^\n`]*?)[ \t]*\r?\n"
    r"(?P<body>.*?)"
    r"(?P<close>^[ \t]{0,3}(?P=fence)`*[ \t]*(?=\r?\n|\Z)|\Z)",
    re.DOTALL | re.MULTILINE,
)
# As cercas só valem no início da linha (com até 3 espaços, como no
# Markdown), e a de fechamento precisa ter pelo menos as crases da
# abertura. Assim um ```html DENTRO de uma string do script — comum em
# código que monta prompts, como o próprio slide_gen.py — não fecha o
# bloco no meio. Para conteúdo com ``` no início de linha (um README com
# exemplos), o prompt pede cerca de quatro crases.
_RE_NAME_ATTR = re.compile(
    r"""(?:^|[\s{,;])(?:arquivo|file|filename|nome|name|path|title)\s*[=:]\s*
        (?:"(?P<q1>[^"]+)"|'(?P<q2>[^']+)'|(?P<bare>\S+))""",
    re.IGNORECASE | re.VERBOSE,
)
_RE_LANG_COLON_NAME = re.compile(r"^[\w+#-]+:(?P<name>[^\s:]+\.\w+)$")
_RE_BARE_NAME = re.compile(r"^(?P<name>[\w.-]+\.[A-Za-z0-9]{1,8})$")

# Pontuação que alguns modelos põem em volta do nome: (x.html), {x.html}.
_INFO_PUNCTUATION = "(){}[]<>,;:#*`'\""
# Cercas que mostram outra coisa além do arquivo (um diff de x.py não é o
# x.py): o nome solto depois delas é só legenda.
_NOT_FILE_LANGS = {"diff", "patch", "console", "output"}

_RE_SAFE_NAME = re.compile(r"[^\w.\-+@ ]", re.UNICODE)
_MAX_NAME = 80

# Extensão a usar quando o nome vem sem ela ("arquivo=Makefile" fica como
# está; "arquivo=gerador" com ```python vira gerador.py).
_LANG_EXT = {
    "python": ".py", "py": ".py", "html": ".html", "css": ".css",
    "javascript": ".js", "js": ".js", "typescript": ".ts", "ts": ".ts",
    "json": ".json", "toml": ".toml", "yaml": ".yaml", "yml": ".yaml",
    "bash": ".sh", "sh": ".sh", "shell": ".sh", "zsh": ".sh", "fish": ".fish",
    "lua": ".lua", "markdown": ".md", "md": ".md", "xml": ".xml",
    "svg": ".svg", "sql": ".sql", "rust": ".rs", "go": ".go", "c": ".c",
    "cpp": ".cpp", "java": ".java", "kdl": ".kdl", "ini": ".ini",
    "csv": ".csv", "txt": ".txt", "text": ".txt",
}
_NO_EXT_OK = {"makefile", "dockerfile", "pkgbuild", "license", "readme",
              "containerfile", "justfile", "procfile"}
_KNOWN_EXTS = set(_LANG_EXT.values()) | {
    ".htm", ".mjs", ".jsx", ".tsx", ".h", ".hpp", ".cc", ".yml", ".conf",
    ".cfg", ".php", ".rb", ".kt", ".swift", ".cs", ".vue", ".desktop",
}


def _split_info(info: str) -> Tuple[str, Optional[str]]:
    """Separa a linha de abertura em (linguagem, nome do arquivo ou None)."""
    info = info.strip()
    if not info:
        return "", None
    attr = _RE_NAME_ATTR.search(info)
    if attr:
        name = (attr.group("q1") or attr.group("q2")
                or attr.group("bare").rstrip("},;"))
        lang = info[:attr.start()].strip().split()[0] if info[:attr.start()].strip() else ""
        return lang.lower(), name
    colon = _RE_LANG_COLON_NAME.match(info)
    if colon:
        return info.split(":", 1)[0].lower(), colon.group("name")
    bare = _RE_BARE_NAME.match(info)
    if bare:
        return "", bare.group("name")
    lang, *rest = info.split()
    lang = lang.lower()
    if lang not in _NOT_FILE_LANGS:
        for token in rest:
            token = token.strip(_INFO_PUNCTUATION)
            if os.path.splitext(token)[1].lower() in _KNOWN_EXTS:
                return lang, token
    return lang, None


def safe_filename(name: str, lang: str = "") -> Optional[str]:
    """Nome seguro para gravar: só o último componente do caminho, sem
    caracteres estranhos, com extensão. None se não sobrar nada usável.

    O nome vem do modelo: "../../.bashrc" não pode virar um arquivo fora
    da pasta do app, e um nome oculto (".env") vira "env" visível.
    """
    name = name.strip().strip("`'\"").replace("\\", "/")
    name = name.rsplit("/", 1)[-1]
    dotfile = name.startswith(".")  # .bashrc, .env: não inventar extensão
    name = _RE_SAFE_NAME.sub("_", name).strip(" .")
    if not name or name in {".", ".."}:
        return None
    if len(name) > _MAX_NAME:
        stem, ext = os.path.splitext(name)
        name = stem[:_MAX_NAME - len(ext)] + ext
    if "." not in name and not dotfile and name.lower() not in _NO_EXT_OK:
        name += _LANG_EXT.get(lang, ".txt")
    return name


# ── Trechos omitidos ─────────────────────────────────────────────────────────
#
# Só linhas de COMENTÁRIO contam (mais uma linha que é só reticências, fora
# de Python): um "..." dentro de string, docstring ou f"{a}..." é código
# legítimo, e em Python ``...`` sozinho é o Ellipsis dos stubs.

_RE_COMMENT = re.compile(r"^\s*(?:#|//|/\*|<!--|--|;|\*)\s*(?P<text>.*)$")
_RE_ELLIPSIS = re.compile(r"\.\.\.|…")
_RE_OMISSION_WORD = re.compile(
    r"\b(?:resto|restante|demais|mesm[oa]s?|igua(?:l|is)|inalterad\w*|"
    r"sem altera\w*|n[ãa]o mud\w*|mant[eéi]\w*|continua\w*|existente|"
    r"anterior(?:es)?|omitid\w*|rest|remaining|unchanged|existing|same|"
    r"previous|omitted)\b",
    re.IGNORECASE,
)
_RE_CODE_WORD = re.compile(r"\b(?:c[óo]digo|code|implementa\w*|fun[çc][õo]es|functions?|m[ée]todos?|methods?)\b",
                           re.IGNORECASE)


def find_omission(content: str, lang: str = "") -> Optional[int]:
    """Número (1-based) da primeira linha que parece um trecho omitido."""
    bare_ellipsis_ok = lang in ("python", "py")
    for number, line in enumerate(content.splitlines(), start=1):
        stripped = line.strip()
        if stripped in ("...", "…") and not bare_ellipsis_ok:
            return number
        comment = _RE_COMMENT.match(line)
        if not comment:
            continue
        text = comment.group("text")
        if len(text) > 90:
            continue  # comentário longo é explicação, não marcador
        has_ellipsis = bool(_RE_ELLIPSIS.search(text))
        has_word = bool(_RE_OMISSION_WORD.search(text))
        if text.startswith(("...", "…")) or (has_ellipsis and has_word):
            return number
        if has_word and _RE_CODE_WORD.search(text):
            return number
    return None


# ── Arquivos entregues sem nome ──────────────────────────────────────────────
#
# Só entra aqui o que é claramente um arquivo inteiro. Na dúvida o bloco fica
# como código na bolha, que é onde trechos e exemplos devem ficar:
#
#   * página HTML (ou SVG) do começo ao fim, e script com shebang: a partir
#     de um tamanho mínimo, dispensado se o usuário pediu um arquivo;
#   * código longo (o que a bolha já mostraria recolhido, ver ui/markup.py)
#     e sem trecho omitido;
#   * o .css/.js que uma página da mesma resposta referencia: sem ele ao
#     lado, a página abriria quebrada.
#
# JSON, CSV e as specs de planilha/apresentação ficam de fora: têm
# conversores próprios, que rodam depois (ver ChatAssistant._worker).
# Markdown também: um ```bash no meio do README fecharia o bloco antes da
# hora, e o arquivo sairia cortado.

_DOC_MIN_LINES = 25
_DOC_MIN_CHARS = 1500
_CODE_MIN_LINES = 60
_CODE_MIN_CHARS = 6000

_HTML_LANGS = {"", "html", "htm", "xhtml", "text", "txt", "plaintext"}
_SVG_LANGS = {"", "svg", "xml", "html"}
_CODE_LANGS = {
    "python", "py", "html", "css", "javascript", "js", "typescript", "ts",
    "lua", "sql", "rust", "go", "c", "cpp", "java", "kdl", "toml", "yaml",
    "yml", "ini",
}
_SHEBANG_EXT = (("python", ".py"), ("fish", ".fish"), ("node", ".js"),
                ("lua", ".lua"), ("sh", ".sh"))
_SAME_EXT = {".htm": ".html", ".mjs": ".js", ".jsx": ".js", ".tsx": ".ts",
             ".yml": ".yaml", ".h": ".c", ".hpp": ".cpp", ".cc": ".cpp"}

_RE_HTML_START = re.compile(
    r"\ufeff?\s*(?:<!--(?:(?!-->).)*-->\s*)*(?:<!doctype\s+html|<html[\s>])",
    re.IGNORECASE | re.DOTALL,
)
_RE_HTML_END = re.compile(r"</html\s*>\s*(?:<!--(?:(?!-->).)*-->\s*)*\Z", re.IGNORECASE | re.DOTALL)
_RE_SVG_DOC = re.compile(
    r"\s*(?:<\?xml.*?\?>\s*)?<svg[\s>].*</svg\s*>\s*\Z", re.IGNORECASE | re.DOTALL
)
_RE_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_RE_ASSET = re.compile(
    r"""(?:href|src)\s*=\s*["'](?!https?:|//)([^"'?#]+\.(?:css|m?js))["'?#]""",
    re.IGNORECASE,
)
_GENERIC_TITLES = {"document", "documento", "pagina", "page", "titulo", "title"}

# Página colada no texto sem cerca nenhuma.
_RE_UNFENCED_HTML = re.compile(
    r"^[ \t]{0,3}<!doctype\s+html.*^[ \t]*</html\s*>[ \t]*$",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)
# "arquivo=x.html" fora do lugar: na linha acima da cerca ou como primeira
# linha do conteúdo, sozinho ou dentro de um comentário.
_RE_STRAY_ATTR = re.compile(
    r"^\s*(?P<comment>\#|//|/\*|<!--|--|;)?[\s`*]*arquivo\s*=\s*[`\"']?"
    r"(?P<name>[\w./+-]+\.\w+)[`\"']?[\s`*]*(?:\*/|-->)?\s*$",
    re.IGNORECASE,
)
_RE_NAME_IN_TEXT = re.compile(r"(?<![\w./-])([\w./+-]*\w\.[A-Za-z]\w{0,7})(?![\w/-])")
# Comentário que só traz um nome de arquivo: "# main.py", "<!-- x.html -->".
_RE_NAME_COMMENT = re.compile(
    r"^\s*(?:\#|//|/\*|<!--|--|;)\s*(?:(?:arquivo|file|filename|archivo)\s*[:=]\s*)?"
    r"(?P<name>[\w./+-]+\.[A-Za-z]\w{0,7})\s*(?:\*/|-->)?\s*$",
    re.IGNORECASE,
)


def _big(body: str, min_lines: int, min_chars: int) -> bool:
    return len(body) >= min_chars or body.count("\n") >= min_lines


def _shebang_ext(body: str) -> str:
    first = body.lstrip("\ufeff").split("\n", 1)[0]
    if first.startswith("#!"):
        for word, ext in _SHEBANG_EXT:
            if word in first:
                return ext
    return ""


def _detect_file(lang: str, body: str, wants_file: bool) -> Optional[str]:
    """Extensão do arquivo se ``body`` parece um arquivo inteiro, ou None."""
    big_doc = wants_file or _big(body, _DOC_MIN_LINES, _DOC_MIN_CHARS)
    if big_doc:
        if (lang in _HTML_LANGS and _RE_HTML_START.match(body)
                and _RE_HTML_END.search(body)):
            return ".html"
        if lang in _SVG_LANGS and _RE_SVG_DOC.match(body):
            return ".svg"
        if lang not in _NOT_FILE_LANGS:
            ext = _shebang_ext(body)
            if ext:
                return ext
    if (lang in _CODE_LANGS and _big(body, _CODE_MIN_LINES, _CODE_MIN_CHARS)
            and find_omission(body, lang) is None):
        return _LANG_EXT[lang]
    return None


def _name_nearby(before: str, body: str, ext: str) -> Optional[str]:
    """Nome de arquivo com a extensão ``ext`` na linha logo acima da cerca
    ("**index.html**", "### `style.css`") ou num comentário no topo."""
    def _fits(name: str) -> bool:
        found = os.path.splitext(name)[1].lower()
        return _SAME_EXT.get(found, found) == ext

    lines = before.rstrip().splitlines()
    # No máximo uma linha em branco entre o nome e a cerca.
    if lines and before[len(before.rstrip()):].count("\n") <= 2:
        names = [n for n in _RE_NAME_IN_TEXT.findall(lines[-1]) if _fits(n)]
        if names:
            return names[-1]
    for line in body.split("\n", 4)[:4]:
        comment = _RE_NAME_COMMENT.match(line)
        if comment and _fits(comment.group("name")):
            return comment.group("name")
    return None


def _default_name(body: str, ext: str) -> str:
    """Nome para um arquivo que a resposta não nomeia em lugar nenhum."""
    if ext in (".html", ".svg"):
        title = _RE_TITLE.search(body)
        slug = naming.slugify(html.unescape(title.group(1)), 40) if title else ""
        if slug and slug not in _GENERIC_TITLES and slug not in naming.GENERIC_NAMES:
            return slug + ext
        return "index.html" if ext == ".html" else "imagem.svg"
    return "codigo" + ext


def tag_unnamed_files(text: str, truncated: bool = False, wants_file: bool = False) -> str:
    """Acrescenta ``arquivo=<nome>`` às cercas de arquivos inteiros sem nome.

    O resultado segue para ``save_generated_files`` e também para o
    histórico reenviado ao modelo: assim ele vê o formato certo na própria
    resposta anterior, em vez de repetir o erro no próximo ajuste.

    ``truncated``: ver save_generated_files. ``wants_file``: o usuário pediu
    um arquivo (ver user_wants_file); páginas e scripts pequenos também
    contam. O texto fora das cercas não muda.
    """
    if "```" not in text:
        page = _RE_UNFENCED_HTML.search(text)
        if not page:
            return text
        text = (f"{text[:page.start()].rstrip()}\n\n```html\n{page.group(0)}\n```"
                f"{text[page.end():]}").lstrip("\n")

    matches = [m for m in _RE_FILE_BLOCK.finditer(text)]
    langs: List[str] = []
    names: List[Optional[str]] = []
    bodies: List[str] = []
    found: Dict[int, str] = {}  # índice do bloco → nome descoberto
    previous_end = 0
    for index, match in enumerate(matches):
        lang, name = _split_info(match.group("info"))
        body = match.group("body")
        before = text[previous_end:match.start()]
        previous_end = match.end()
        incomplete = truncated and not match.group("close")
        if not name and not incomplete and lang not in _NOT_FILE_LANGS:
            above = (before.rstrip().splitlines() or [""])[-1]
            first, _sep, rest = body.partition("\n")
            stray = _RE_STRAY_ATTR.match(first)
            if stray:
                if not stray.group("comment"):
                    body = rest  # não faz parte do arquivo
            else:
                stray = _RE_STRAY_ATTR.match(above)
            if stray and body.strip():
                name = found[index] = stray.group("name")
            else:
                ext = _detect_file(lang, body, wants_file)
                if ext:
                    name = found[index] = (
                        _name_nearby(before, body, ext) or _default_name(body, ext)
                    )
        langs.append(lang)
        names.append(name)
        bodies.append(body)

    # Folhas de estilo e scripts que as páginas da resposta esperam ao lado.
    wanted: List[str] = []
    for name, body in zip(names, bodies):
        if name and name.lower().endswith((".html", ".htm")):
            for ref in _RE_ASSET.findall(body):
                ref = ref.rsplit("/", 1)[-1]
                if ref not in wanted:
                    wanted.append(ref)
    for ext in (".css", ".js"):
        refs = [r for r in wanted if r.lower().endswith(ext) and r not in names]
        blocks = [
            i for i, lang in enumerate(langs)
            if _LANG_EXT.get(lang) == ext and bodies[i].strip()
            and (names[i] is None or names[i] == "codigo" + ext)
            and (matches[i].group("close") or not truncated)
        ]
        # Só quando não há dúvida de qual bloco é qual arquivo.
        if len(refs) == 1 and len(blocks) == 1:
            found[blocks[0]] = refs[0]

    if not found:
        return text
    out: List[str] = []
    position = 0
    for index, name in sorted(found.items()):
        match = matches[index]
        logger.info("Bloco sem arquivo= reconhecido como %s", name)
        # Só o nome simples: safe_filename descarta as pastas de todo jeito.
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
        lang = langs[index]
        out.append(text[position:match.end("fence")])
        out.append(f"{lang} arquivo={name}\n{bodies[index]}")
        position = match.start("close")
    out.append(text[position:])
    return "".join(out)


# ── Gravação ─────────────────────────────────────────────────────────────────

def files_dir(user_data_dir: str) -> Optional[str]:
    path = os.path.join(user_data_dir, "por-ai", "files")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        logger.warning("Não foi possível criar %s: %s", path, exc)
        return None
    return path


def _new_folder(user_data_dir: str, name_hint: Optional[str],
                first_file: str) -> Optional[str]:
    """Cria a pasta desta resposta; None se não for possível."""
    base = files_dir(user_data_dir)
    if base is None:
        return None
    subject = naming.pick_subject(
        sentence=name_hint,
        fallback=os.path.splitext(first_file)[0] or first_file,
    )
    try:
        return naming.make_unique_dir(base, subject)
    except OSError as exc:
        logger.warning("Não foi possível criar a pasta em %s: %s", base, exc)
        return None


def save_generated_files(
    text: str,
    user_data_dir: str,
    to_uri: Callable[[str], str],
    truncated: bool = False,
    name_hint: Optional[str] = None,
) -> str:
    """Troca cada bloco com nome de arquivo por um link para o arquivo gravado.

    ``name_hint``: título da conversa, usado para nomear a pasta da
    resposta. Sem ele (ou se for genérico, "Nova conversa"), a pasta leva
    o nome do primeiro arquivo: ``html-gen_2026-11-30_1230/html_gen.py``.

    ``truncated``: a resposta foi interrompida antes do fim (limite de
    tokens ou botão Parar). Um bloco
    sem cerca de fechamento, nesse caso, é um arquivo pela metade e fica
    cru. Sem corte, um bloco aberto no fim da resposta é só o modelo que
    esqueceu de fechar a cerca — esse é gravado.

    Blocos sem nome, e blocos que não puderem ser gravados, ficam intactos
    (os arquivos sem nome já passaram por tag_unnamed_files).
    """
    if "```" not in text:
        return text
    # Pasta desta resposta, criada só se houver arquivo para gravar.
    folder: List[Optional[str]] = []
    used_names: set = set()

    def _replace(match: re.Match) -> str:
        lang, name = _split_info(match.group("info"))
        if not name:
            return match.group(0)
        if truncated and not match.group("close"):
            logger.info("Arquivo %s incompleto (resposta interrompida); não gravado", name)
            return match.group(0)
        filename = safe_filename(name, lang)
        if not filename:
            return match.group(0)
        content = match.group("body")
        if not content.strip():
            return match.group(0)
        if not content.endswith("\n"):
            content += "\n"

        if not folder:
            folder.append(_new_folder(user_data_dir, name_hint, filename))
        if folder[0] is None:
            return match.group(0)
        # Mesmo nome duas vezes na mesma resposta: a segunda vira nome-2.ext
        # em vez de sobrescrever a primeira.
        stem, ext = os.path.splitext(filename)
        counter = 2
        while filename.lower() in used_names:
            filename = f"{stem}-{counter}{ext}"
            counter += 1
        used_names.add(filename.lower())
        path = os.path.join(folder[0], filename)
        try:
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
        except OSError as exc:
            logger.info("Falha ao gravar %s: %s", path, exc)
            return match.group(0)

        lines = content.count("\n")
        label = "📄 " + ngettext(
            "Baixar {name} ({lines} linha)", "Baixar {name} ({lines} linhas)", lines
        ).format(name=filename, lines=lines)
        link = f"[{label}]({to_uri(path)})"
        omitted = find_omission(content, lang or os.path.splitext(filename)[1].lstrip("."))
        if omitted is not None:
            link += "\n\n_⚠️ " + _(
                "A linha {line} de {name} parece um trecho omitido pelo modelo "
                "(\"...\", \"resto do código\"). Confira antes de usar ou peça "
                "o arquivo completo de novo."
            ).format(line=omitted, name=f"`{filename}`") + "_"
        return link

    return _RE_FILE_BLOCK.sub(_replace, text)


# ── Bolha durante o streaming ────────────────────────────────────────────────

_RE_GENERATED_SPEC = re.compile(r"^(?:odp|pptx|ods|xlsx)$", re.IGNORECASE)


def streaming_preview(text: str) -> str:
    """Versão da resposta parcial para exibir enquanto chega.

    Blocos que vão virar arquivo (com nome, ou ```odp/```ods/```xlsx)
    aparecem como uma linha de progresso em vez do conteúdo: redesenhar
    centenas de linhas de código ou JSON a cada pedaço deixava a janela
    lenta, e o conteúdo some de qualquer jeito quando vira link.
    """
    if "```" not in text:
        return text

    def _replace(match: re.Match) -> str:
        info = match.group("info")
        lang, name = _split_info(info)
        body = match.group("body")
        lines = body.count("\n") + (1 if body and not body.endswith("\n") else 0)
        if name:
            label = safe_filename(name, lang) or name
            status = _("gerando {name}…") if not match.group("close") else _("salvando {name}…")
            # Nome em `código`: protege os "_" de html_gen.py do itálico.
            return "_📄 " + status.format(name=f"`{label}`") + " " + ngettext(
                "({lines} linha)", "({lines} linhas)", lines).format(lines=lines) + "_"
        if _RE_GENERATED_SPEC.match(lang or ""):
            kind = _("apresentação") if lang.lower() in ("odp", "pptx") else _("planilha")
            return "_⏳ " + _("gerando {kind}…").format(kind=kind) + "_"
        return match.group(0)

    return _RE_FILE_BLOCK.sub(_replace, text)
