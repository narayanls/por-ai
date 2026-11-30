"""
Nomes legíveis para tudo o que o app grava em ``~/.local/share/por-ai``.

Antes, planilhas e imagens eram gravadas como ``<uuid>.ods`` /
``<uuid>.png`` e cada resposta com arquivos completos virava uma pasta
``files/<12 hex>``: impossível saber, pelo gerenciador de arquivos, o que
era cada coisa. Agora todo nome segue o mesmo formato:

    <assunto>_<AAAA-MM-DD_HHMM>[-N].<ext>

* ``assunto`` vem, nesta ordem, do que o próprio conteúdo diz (título da
  apresentação, nome da aba da planilha, título do gráfico) e, na falta
  disso, do título da conversa — o mesmo texto que aparece na barra
  lateral, inclusive quando a pessoa renomeia a conversa. Palavras de
  pedido ("faça", "uma", "sobre"...) são descartadas: "Faça uma
  apresentação sobre os dados do Time X" vira ``apresentacao-dados-time-x``.
* A data e hora ordenam as versões: pedir ajustes gera um arquivo novo,
  logo depois do anterior na listagem, em vez de sobrescrevê-lo.
* ``-N`` só aparece quando o nome já existe (duas planilhas na mesma
  resposta, ou dois pedidos no mesmo minuto).

Só ASCII, minúsculas e hífens: o nome não depende do sistema de arquivos,
não precisa de aspas no terminal e sobrevive a anexos de e-mail e
pendrives FAT. Só biblioteca padrão.
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from typing import Iterable, Optional

# Tamanho máximo do "assunto" (sem data, contador e extensão). O nome
# inteiro fica em ~70 caracteres: cabe na grade do gerenciador de arquivos
# com só o fim cortado, e a data continua visível no modo lista.
MAX_SUBJECT = 48
MAX_WORDS = 7

_RE_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_RE_WORD = re.compile(r"[a-z0-9]+")

# Palavras que descrevem o PEDIDO, não o assunto. Comparadas depois de tirar
# acentos e passar para minúsculas. Lista curta de propósito: na dúvida, a
# palavra fica — um nome um pouco longo é melhor que um nome sem sentido.
_STOPWORDS = frozenset("""
a o as os um uma uns umas e ou de do da dos das no na nos nas em ao aos
para pra pro com sem sobre por pelo pela pelos pelas que se esse essa esses
essas este esta estes estas isso isto aquele aquela meu minha meus minhas
seu sua seus suas me mim eu voce vc voces nos
faca faz fazer facam crie cria criar gere gera gerar monte monta montar
desenhe desenha desenhar ilustre ilustra ilustrar pinte pinta imagine
escreva escreve escrever prepare prepara preparar elabore elabora
desenvolva desenvolve produza produz mostre mostra liste lista
quero queria gostaria preciso precisamos poderia pode podes consegue
favor porfavor pf pfv ai aqui agora tambem so apenas novo nova
the an of to for in on with about and or by from this that these those
my your me please make create generate write build give show can could
draw paint illustrate
would i we you it is are
el la los las un una unos unas del al y con sin sobre para por haz hacer
crea crear genera generar escribe escribir quiero necesito puedes porfa
""".split())


def ascii_text(text: str) -> str:
    """Remove acentos e qualquer caractere fora do ASCII ("Ação" → "Acao")."""
    return (
        unicodedata.normalize("NFKD", text or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )


def slugify(text: str, max_len: int = MAX_SUBJECT) -> str:
    """Texto livre → ``minusculas-com-hifens``, cortado numa fronteira de
    palavra. Devolve "" se não sobrar nada (só emoji, só pontuação...)."""
    slug = _RE_NON_ALNUM.sub("-", ascii_text(text).lower()).strip("-")
    if len(slug) <= max_len:
        return slug
    cut = slug[:max_len + 1]
    # Corta no último hífen para não terminar com meia palavra ("relatori").
    if "-" in cut:
        cut = cut[:cut.rindex("-")]
    return cut[:max_len].strip("-")


def describe(text: str, max_words: int = MAX_WORDS, max_len: int = MAX_SUBJECT) -> str:
    """Assunto curto a partir de uma frase de pedido.

    "Faça uma apresentação sobre esses dados do time X de futebol"
    → "apresentacao-dados-time-x-futebol".

    Só a primeira linha conta (o resto costuma ser anexo ou contexto).
    Se tirar as palavras de pedido não deixar nada, usa a frase inteira.
    """
    first_line = next((line for line in (text or "").splitlines() if line.strip()), "")
    words = _RE_WORD.findall(ascii_text(first_line).lower())
    kept = [word for word in words if word not in _STOPWORDS]
    chosen = (kept or words)[:max_words]
    return slugify("-".join(chosen), max_len)


def _is_generic(slug: str, generic: Iterable[str]) -> bool:
    """True para nomes que o modelo usa como padrão e não dizem nada
    ("planilha1", "sheet-1", "dados")."""
    base = slug.rstrip("0123456789-")
    return not base or base in generic


# Nomes que modelos (e o próprio app) dão quando não pensam em um: não
# servem para identificar o arquivo, então o próximo candidato é tentado.
GENERIC_NAMES = frozenset({
    "planilha", "plan", "sheet", "spreadsheet", "hoja", "hoja-de-calculo",
    "tabela", "table", "tabla", "aba", "tab",
    "dados", "data", "datos", "apresentacao", "presentation", "presentacion",
    "slides", "imagem", "image", "imagen", "grafico", "chart", "graph",
    "arquivo", "file", "arquivos", "files", "nova-conversa", "new-chat",
    "new-conversation", "nueva-conversacion", "sem-titulo", "untitled",
})


def pick_subject(*titles: Optional[str], sentence: Optional[str] = None,
                 fallback: str) -> str:
    """Primeiro candidato que vire um assunto útil.

    ``titles`` são nomes dados pelo modelo (título da apresentação, nome
    da aba, título do gráfico): já são nomes e passam só por ``slugify``.
    ``sentence`` é uma frase livre — o título da conversa, que em geral é a
    primeira linha do pedido — e passa por ``describe``. Nomes genéricos
    ("Planilha1", "Sheet") são pulados. ``fallback`` fecha a lista.
    """
    candidates = [slugify(t) for t in titles if isinstance(t, str) and t]
    # A frase inteira é checada antes de resumida: "Nova conversa" sem o
    # "nova" viraria "conversa", que parece um assunto mas não é.
    if (isinstance(sentence, str) and sentence
            and not _is_generic(slugify(sentence), GENERIC_NAMES)):
        candidates.append(describe(sentence))
    for slug in candidates:
        if slug and not _is_generic(slug, GENERIC_NAMES):
            return slug
    return slugify(fallback) or "arquivo"


def timestamp(when: Optional[float] = None) -> str:
    """``AAAA-MM-DD_HHMM`` no horário local: ordena bem e é fácil de ler."""
    return time.strftime("%Y-%m-%d_%H%M", time.localtime(when))


def unique_path(directory: str, subject: str, ext: str, when: Optional[float] = None) -> str:
    """Caminho livre ``<dir>/<assunto>_<data>[-N].<ext>``.

    Não cria o arquivo: quem grava é o gerador (odfpy, openpyxl...). Como
    as respostas são processadas uma de cada vez (ChatAssistant._inflight),
    não há disputa entre a checagem e a gravação.
    """
    ext = ext if not ext or ext.startswith(".") else "." + ext
    stem = f"{subject}_{timestamp(when)}"
    path = os.path.join(directory, stem + ext)
    counter = 2
    while os.path.lexists(path):
        path = os.path.join(directory, f"{stem}-{counter}{ext}")
        counter += 1
    return path


def make_unique_dir(parent: str, subject: str, when: Optional[float] = None) -> str:
    """Cria e devolve ``<parent>/<assunto>_<data>[-N]``. ``os.mkdir`` sem
    ``exist_ok`` garante que a pasta é nova: uma resposta nunca grava por
    cima dos arquivos de outra. Levanta OSError se não puder criar."""
    stem = f"{subject}_{timestamp(when)}"
    path = os.path.join(parent, stem)
    counter = 2
    while True:
        try:
            os.mkdir(path)
            return path
        except FileExistsError:
            path = os.path.join(parent, f"{stem}-{counter}")
            counter += 1
