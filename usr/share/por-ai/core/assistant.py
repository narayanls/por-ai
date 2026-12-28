"""
Coordenador de chat do POR.ai.

Formatos de texto suportados (enviados como bloco na mensagem):
  txt, md, rst, org, tex, csv, log, json, py, rs, toml, kdl, svg,
  html, htm, xhtml, pdf, odt, ods, odp, xlsx

HTML vai como código-fonte (para o modelo poder revisar e editar a
página); páginas salvas do navegador, grandes demais, são reduzidas e, no
limite, viram só o texto visível. Ver core/html_reader.py.

SVG vai de duas formas: rasterizado para PNG (os provedores do OpenRouter
só aceitam imagens rasterizadas em image_url, então é assim que o modelo
"vê" o desenho) e como código XML (para o modelo poder ler e editar). Ver
read_svg_attachment.

Formatos de imagem suportados (enviados como base64 multimodal):
  jpg, jpeg, png, webp

Planilhas geradas pelo modelo: blocos ```ods e ```xlsx (JSON com dados e
estilo) viram planilhas formatadas; blocos ```csv viram .csv sem
formatação. Em todos os casos o bloco é trocado por um link file://
clicável. ODS é o formato pedido no system prompt; xlsx só quando o
usuário pede Excel explicitamente.

Arquivos completos (scripts, páginas, configs): blocos com o nome na
cerca (```python arquivo=html_gen.py) são gravados com esse nome e
trocados por um link; ver core/file_gen.py. Um arquivo inteiro numa cerca
sem nome é reconhecido e nomeado pelo app; trechos sem nome continuam como
código na bolha.

Apresentações geradas pelo modelo: blocos ```odp (JSON com slides e tema,
ver core/slide_gen.py) viram .odp, também trocados por um link. Não há
backend pptx (seria uma dependência nova); um bloco ```pptx que escape é
gerado como .odp, que o PowerPoint abre.
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from gi.repository import GLib

from core.config import REASONING_EFFORT_CHOICES, Config
from core.maritaca import (
    MaritacaClient,
    accepts_temperature,
    is_maritaca_model,
    reasoning_effort_param,
    supports_reasoning_effort,
)
from core.openrouter import OpenRouterClient, OpenRouterError, web_search_tool
from core.lazy import OptionalBackend

# ── Dependências opcionais ────────────────────────────────────────────────────
#
# Só são importadas quando um anexo desse tipo é lido (ver core/lazy.py):
# pypdf, odfpy e openpyxl somam ~0,2 s e não são necessários para abrir o
# app. ``bool(PDF_AVAILABLE)`` etc. dizem se a biblioteca está instalada sem
# importá-la; ``.load()`` importa e preenche os nomes abaixo.
#
# openpyxl é tratado como opcional pelo mesmo motivo dos outros: se o
# pacote faltar na máquina do usuário, o app continua funcionando. Aqui a
# flag governa apenas a LEITURA de anexos .xlsx — a geração é decidida por
# `available_formats()`, que consulta os dois backends (odfpy e openpyxl) de
# forma independente.

PdfReader = None
odf_load = None
P = None
load_workbook = None


def _import_pypdf() -> None:
    global PdfReader
    from pypdf import PdfReader


def _import_odf_reader() -> None:
    global odf_load, P
    from odf.opendocument import load as odf_load
    from odf.text import P


def _import_openpyxl_reader() -> None:
    global load_workbook
    from openpyxl import load_workbook


PDF_AVAILABLE = OptionalBackend("pypdf", _import_pypdf)
ODT_AVAILABLE = OptionalBackend("odf", _import_odf_reader, label="odfpy")
XLSX_AVAILABLE = OptionalBackend("openpyxl", _import_openpyxl_reader)

# GdkPixbuf + o loader de SVG da librsvg (dependência do gtk4) fazem a
# rasterização dos anexos .svg. Se faltar, o SVG ainda vai como texto.
# Consultar os formatos do gdk-pixbuf carrega a lista de loaders, então isso
# também fica para o primeiro SVG anexado.
GdkPixbuf = None
_svg_raster_state: Optional[bool] = None
_svg_raster_lock = threading.Lock()


def svg_raster_available() -> bool:
    """True se o gdk-pixbuf desta máquina sabe abrir SVG (resultado em cache)."""
    global GdkPixbuf, _svg_raster_state
    if _svg_raster_state is not None:
        return _svg_raster_state
    with _svg_raster_lock:
        if _svg_raster_state is None:
            try:
                import gi

                gi.require_version("GdkPixbuf", "2.0")
                from gi.repository import GdkPixbuf as pixbuf_module

                GdkPixbuf = pixbuf_module
                _svg_raster_state = any(
                    "svg" in (fmt.get_name() or "").lower()
                    for fmt in pixbuf_module.Pixbuf.get_formats()
                )
            except (ImportError, ValueError):
                _svg_raster_state = False
    return _svg_raster_state


# sheet_gen não tem dependência dura: cada backend se autodetecta lá dentro,
# então o import nunca falha por falta de odfpy ou openpyxl.
from core.sheet_gen import (
    SheetSpecError,
    available_formats,
    build_sheet,
    capabilities_prompt,
)
# slide_gen também se autodetecta: sem odfpy, o prompt não oferece slides.
from core import slide_gen
# file_gen só usa a biblioteca padrão: arquivos completos estão sempre ativos.
from core import file_gen
from core import html_reader
from core import naming
from core.i18n import _


# ── Extensões suportadas ──────────────────────────────────────────────────────

_TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".org",
    ".tex", ".csv", ".log",
    ".json", ".py",
    ".rs",
    ".toml", ".kdl",
    ".lua", ".css",
    ".sh", ".bash", ".fish",
}
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
# Vetorial: vai como PNG rasterizado + código (ver read_svg_attachment).
_SVG_EXTENSIONS = {".svg"}
# Páginas web: código-fonte, reduzido quando grande (ver core/html_reader.py).
_HTML_EXTENSIONS = set(html_reader.HTML_EXTENSIONS)

logger = logging.getLogger(__name__)


class ChatAssistant:
    """Envia conversas ao OpenRouter ou à Maritaca sem travar a interface.

    O provedor é escolhido pelo ID do modelo: ``maritaca/...`` vai para a
    Maritaca; todo o resto, para o OpenRouter (ver ``_build_client``).
    """

    # Tempo de vida do cache do catálogo de modelos (evita bater na API do
    # OpenRouter a cada mensagem só pra saber a janela de contexto).
    _MODEL_CACHE_TTL = 3600.0
    # Se a consulta ao catálogo falhar, espera este tempo antes de tentar de
    # novo. Sem isso, cada mensagem enviada repetia o download do catálogo
    # (e esperava o timeout inteiro) antes mesmo de começar a conversa.
    _MODEL_CACHE_RETRY_AFTER = 60.0
    # Timeout só do catálogo — bem menor que o do chat: é um GET simples, e
    # ele fica no caminho crítico da primeira mensagem.
    _MODEL_CATALOG_TIMEOUT = 20

    # Retry com backoff exponencial para falhas transitórias (timeout, queda
    # de conexão, 429/5xx do provedor). Só é acionado quando NENHUM token da
    # resposta chegou ainda — se o streaming já começou, tentar de novo criaria
    # texto duplicado/fora de ordem, então nesse caso o erro sobe direto.
    _MAX_RETRY_ATTEMPTS = 3
    _RETRY_BASE_DELAY = 2.0  # segundos; dobra a cada tentativa (2s, 4s, 8s...)

    def __init__(self, config: Config) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._inflight = False
        self._cancel = threading.Event()
        # Um catálogo por provedor ("openrouter" / "maritaca"): os IDs e os
        # metadados vêm de APIs diferentes e expiram de forma independente.
        self._model_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._model_cache_time: Dict[str, float] = {}
        self._model_cache_failed_at: Dict[str, float] = {}
        self._model_cache_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Estado                                                               #
    # ------------------------------------------------------------------ #

    def is_busy(self) -> bool:
        with self._lock:
            return self._inflight

    def cancel(self) -> None:
        self._cancel.set()

    @staticmethod
    def _inject_capabilities(messages: List[Any]) -> List[Any]:
        """Acrescenta as instruções de formato de planilha/gráfico e de
        apresentação (ver sheet_gen.capabilities_prompt() e
        slide_gen.capabilities_prompt()) à mensagem de sistema, sem tocar
        no ``system_prompt`` que o usuário edita em Preferências.

        Gerado a cada envio (não uma vez só) porque reflete os backends
        realmente instalados agora — o texto muda se o usuário instalar ou
        remover odfpy/openpyxl/matplotlib sem reiniciar o app. Devolve uma
        lista NOVA: a lista original pode ser reusada pelo chamador (ex.:
        reenviar o histórico após editar uma mensagem) e não deve carregar
        esse texto interno.
        """
        addendum = "\n\n".join(
            part for part in (
                capabilities_prompt(),
                slide_gen.capabilities_prompt(),
                file_gen.capabilities_prompt(),
            )
            if part
        )
        if not addendum:
            return messages

        result = list(messages)
        for index, message in enumerate(result):
            if isinstance(message, dict) and message.get("role") == "system":
                content = message.get("content", "")
                if isinstance(content, str):
                    merged = dict(message)
                    merged["content"] = f"{content}\n\n{addendum}" if content else addendum
                    result[index] = merged
                    return result
                # Mensagem de sistema em formato multimodal (lista de
                # blocos): não deveria acontecer na prática, mas se
                # acontecer é mais seguro deixar intacta a acrescentar uma
                # nova mensagem de sistema do que arriscar corromper o
                # formato esperado pelo provedor.
                break

        result.insert(0, {"role": "system", "content": addendum})
        return result

    def _build_client(self, model: Optional[str] = None) -> OpenRouterClient:
        """Cliente do provedor que atende ``model``. Sem modelo, devolve o
        do OpenRouter (comportamento antigo)."""
        if model and is_maritaca_model(model):
            return self._build_maritaca_client()
        return OpenRouterClient(
            api_key=self.config.api_key,
            site_url=self.config.site_url,
            site_name=self.config.site_name,
        )

    def _build_maritaca_client(self) -> MaritacaClient:
        return MaritacaClient(api_key=self.config.maritaca_api_key)

    @staticmethod
    def _provider_of(client: OpenRouterClient) -> str:
        return "maritaca" if isinstance(client, MaritacaClient) else "openrouter"

    @staticmethod
    def _is_image_model(model: str) -> bool:
        """Detecta modelos de geração/edição de imagem pelo padrão de ID
        usado no catálogo do OpenRouter (ex.: ``google/gemini-3.1-flash-
        image``, ``google/gemini-2.5-flash-image``).

        Desde o lançamento da Unified Image API do OpenRouter (final de
        junho de 2026), a chamada de chat completions só recebe a imagem de
        volta se o pedido incluir explicitamente ``modalities: ["image",
        "text"]``. Sem isso, o modelo tenta representar a imagem como uma
        sequência gigantesca de tokens de texto e a requisição estoura o
        limite de contexto do provedor (erro HTTP 400 "maximum context
        length"). É o mesmo passo que o site do OpenRouter faz quando você
        "ativa a ferramenta de geração de imagem" no chat deles.
        """
        return "-image" in model.lower()

    # ------------------------------------------------------------------ #
    # Cálculo automático de max_tokens                                     #
    # ------------------------------------------------------------------ #
    #
    # `max_tokens` limita a resposta (saída), mas conta dentro da mesma
    # janela de contexto do prompt (entrada). Um valor fixo alto (ex.:
    # herdado de um provedor com contexto enorme) estoura em modelos com
    # janela menor — foi exatamente o bug relatado com modelos ":free".
    #
    # A solução: consultar no catálogo do OpenRouter (`list_models`) o
    # `context_length` e o `top_provider.max_completion_tokens` do modelo
    # escolhido, estimar quantos tokens o prompt atual já ocupa, e usar o
    # que sobrar (com uma margem de segurança) como teto — sem nunca
    # ultrapassar o que o modelo de fato aceita.

    def _get_model_entry(
        self, client: OpenRouterClient, model: str
    ) -> Optional[Dict[str, Any]]:
        """Retorna a entrada crua do catálogo do provedor do ``client`` pro
        modelo, usando um cache de até 1h pra não bater na API a cada envio.
        Se a consulta falhar (sem rede, chave inválida etc.), devolve None."""
        provider = self._provider_of(client)
        with self._model_cache_lock:
            now = time.monotonic()
            cached = self._model_cache.get(provider) or {}
            cached_at = self._model_cache_time.get(provider, 0.0)
            failed_at = self._model_cache_failed_at.get(provider, 0.0)
            expired = (now - cached_at) > self._MODEL_CACHE_TTL
            recently_failed = failed_at and (now - failed_at) < self._MODEL_CACHE_RETRY_AFTER
            if (expired or not cached) and not recently_failed:
                try:
                    raw = client.list_models(timeout=self._MODEL_CATALOG_TIMEOUT)
                except OpenRouterError as exc:
                    logger.info("Catálogo de modelos (%s) indisponível: %s", provider, exc)
                    raw = None
                    self._model_cache_failed_at[provider] = time.monotonic()
                if raw is not None:
                    self._model_cache_failed_at[provider] = 0.0
                    cache: Dict[str, Dict[str, Any]] = {}
                    for entry in raw:
                        if isinstance(entry, dict) and entry.get("id"):
                            cache[str(entry["id"])] = entry
                    self._model_cache[provider] = cache
                    self._model_cache_time[provider] = time.monotonic()
                    cached = cache
            return cached.get(model)

    def prewarm_model_cache(self) -> None:
        """Baixa o catálogo de modelos em segundo plano.

        O catálogo é necessário para calcular max_tokens de cada envio. Sem
        o pré-carregamento, a PRIMEIRA mensagem de cada sessão do app
        esperava o download do catálogo inteiro antes de começar a falar com
        o modelo — um atraso que o usuário percebia como "a IA demora".
        """
        if not self.config.is_configured():
            return

        clients: List[OpenRouterClient] = []
        if self.config.has_openrouter_key:
            clients.append(self._build_client())
        if self.config.has_maritaca_key:
            clients.append(self._build_maritaca_client())

        def worker() -> None:
            for client in clients:
                try:
                    self._get_model_entry(client, "")
                except Exception:  # pylint: disable=broad-except
                    logger.debug("Pré-carregamento do catálogo falhou", exc_info=True)

        threading.Thread(target=worker, daemon=True).start()

    def _get_model_limits(
        self, client: OpenRouterClient, model: str
    ) -> Tuple[Optional[int], Optional[int]]:
        """Retorna (context_length, max_completion_tokens) do modelo (ver
        ``_get_model_entry`` pro comportamento do cache)."""
        return self._extract_limits(self._get_model_entry(client, model))

    @staticmethod
    def _model_supports_reasoning_control(entry: Optional[Dict[str, Any]]) -> bool:
        """True se o catálogo indica que o modelo aceita o parâmetro unificado
        ``reasoning`` do OpenRouter (campo ``supported_parameters``). Usado
        pra decidir se vale a pena capar ``reasoning.max_tokens`` — mandar
        esse campo pra um modelo que não suporta reasoning é inofensivo (o
        OpenRouter ignora), mas só faz sentido gastar esse cuidado quando
        sabemos que o modelo de fato usa um orçamento de "pensamento"
        separado do texto final."""
        if not isinstance(entry, dict):
            return False
        supported = entry.get("supported_parameters")
        return isinstance(supported, list) and "reasoning" in supported

    @staticmethod
    def _rejects_param(exc: Exception, name: str) -> bool:
        """True se o erro é um HTTP 400 dizendo que o parâmetro ``name`` não
        é aceito pelo modelo (formato da API da OpenAI, que a Maritaca
        segue: "Unsupported value: 'temperature' ..." ou "Unsupported
        parameter: 'temperature' ...")."""
        message = str(exc)
        lower = message.lower()
        return (
            "HTTP 400" in message
            and name in message
            and ("unsupported" in lower or "not support" in lower)
        )

    def model_supports_reasoning(self, model: str) -> Optional[bool]:
        """Diz, SEM acessar a rede, se o modelo aceita controle de
        raciocínio: True/False pelo catálogo já baixado (ou pela regra da
        Maritaca), ou None quando o catálogo ainda não chegou ou não conhece
        o modelo. Usado pela UI
        para desativar o botão 💭 nos modelos que não pensam.

        Não pega ``_model_cache_lock`` de propósito: esse lock fica preso
        durante o download do catálogo, e a UI travaria esperando. Ler o
        dicionário sem ele é seguro — o cache de cada provedor é trocado
        inteiro, nunca alterado aos pedaços."""
        if not model:
            return None
        if is_maritaca_model(model):
            # Na Maritaca a regra é fixa (só o S5 ajusta), não vem do catálogo.
            return supports_reasoning_effort(model)
        entry = (self._model_cache.get("openrouter") or {}).get(model)
        if entry is None:
            return None
        return self._model_supports_reasoning_control(entry)

    @staticmethod
    def _build_reasoning_param(
        effort: str, entry: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """Monta o parâmetro ``reasoning`` a partir da preferência do usuário.

        """
        if effort == "auto":
            return None
        if entry is None:
            # Catálogo indisponível: não dá pra saber se "none" seria
            # recusado (modelos de raciocínio obrigatório respondem 400).
            return None if effort == "none" else {"effort": effort}
        if not ChatAssistant._model_supports_reasoning_control(entry):
            return None
        info = entry.get("reasoning")
        info = info if isinstance(info, dict) else {}
        if effort == "none" and info.get("mandatory"):
            supported = info.get("supported_efforts")
            if isinstance(supported, list) and supported:
                # Lista vem em ordem decrescente; o último é o mais leve.
                return {"effort": str(supported[-1])}
            return {"effort": "minimal"}
        return {"effort": effort}

    @staticmethod
    def _build_provider_param(
        provider_sort: str, privacy_filter: str
    ) -> Optional[Dict[str, Any]]:
        """Monta o objeto ``provider`` (provider routing do OpenRouter).

        * ``sort``: sem ele o OpenRouter balanceia pelos provedores mais
          BARATOS, que nem sempre são os mais rápidos (pesa bastante em
          modelos abertos: DeepSeek, Llama, GLM, Qwen...).
        * ``data_collection: "deny"``: só provedores que não guardam os
          prompts para treinar modelos (escudo amarelo ou verde no site).
        * ``zdr: true``: só endpoints com retenção zero (escudo verde). Por
          garantia vai junto com ``data_collection: "deny"``.

        """
        provider: Dict[str, Any] = {}
        if provider_sort:
            provider["sort"] = provider_sort
        if privacy_filter in ("no_training", "zdr"):
            provider["data_collection"] = "deny"
        if privacy_filter == "zdr":
            provider["zdr"] = True
        return provider or None

    def _explain_privacy_error(self, message: str, model: str = "") -> str:
        """Com o filtro de privacidade ligado, modelos sem nenhum provedor
        compatível falham com um erro genérico ("No endpoints found…").
        Acrescenta a causa provável para o usuário não ficar sem pista.
        O filtro é do OpenRouter; não se aplica aos modelos da Maritaca."""
        if not self.config.privacy_filter or is_maritaca_model(model):
            return message
        lowered = message.lower()
        if "endpoint" not in lowered and "data policy" not in lowered:
            return message
        level = (
            _("retenção zero")
            if self.config.privacy_filter == "zdr"
            else _("sem treino com os seus dados")
        )
        return message + "\n\n" + _(
            "Nenhum provedor deste modelo atende ao filtro de privacidade "
            "({level}). Escolha outro modelo ou afrouxe o filtro em "
            "Preferências ▸ OpenRouter ▸ Privacidade."
        ).format(level=level)

    @staticmethod
    def _extract_limits(
        entry: Optional[Dict[str, Any]],
    ) -> Tuple[Optional[int], Optional[int]]:
        if not isinstance(entry, dict):
            return None, None
        top_provider = entry.get("top_provider")
        top_provider = top_provider if isinstance(top_provider, dict) else {}

        context_length = entry.get("context_length")
        if context_length is None:
            context_length = top_provider.get("context_length")
        max_completion = top_provider.get("max_completion_tokens")

        def _to_int(value: Any) -> Optional[int]:
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                return None
            return parsed if parsed > 0 else None

        return _to_int(context_length), _to_int(max_completion)

    @staticmethod
    def _estimate_prompt_tokens(messages: List[Any]) -> int:
        """Estimativa grosseira (mas conservadora) do tamanho do prompt em
        tokens, sem depender de um tokenizador específico de cada modelo."""
        total_chars = 0
        image_count = 0
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                total_chars += len(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text":
                        total_chars += len(str(block.get("text", "")))
                    elif block.get("type") == "image_url":
                        image_count += 1
        # ~4 caracteres por token é uma aproximação razoável pra português/
        # inglês. Imagens custam uma quantidade de tokens que varia bastante
        # por modelo; usamos uma estimativa conservadora por imagem pra não
        # subestimar o gasto.
        return (total_chars // 4) + (image_count * 1500)

    def _resolve_max_tokens(
        self,
        client: OpenRouterClient,
        model: str,
        messages: List[Any],
    ) -> Optional[int]:
        configured = self.config.max_tokens  # None/0 em Preferências = automático
        context_length, max_completion = self._get_model_limits(client, model)

        limit_candidates: List[int] = []
        if max_completion:
            limit_candidates.append(max_completion)
        if context_length:
            prompt_estimate = self._estimate_prompt_tokens(messages)
            safety_margin = 256  # overhead de formatação, roles, etc.
            limit_candidates.append(max(context_length - prompt_estimate - safety_margin, 0))

        model_limit = min(limit_candidates) if limit_candidates else None

        if configured is None:
            # Modo automático: usa o maior valor seguro que o modelo aguenta.
            if model_limit is None:
                # Não conseguimos metadados do modelo (ex.: catálogo
                # indisponível): deixa o provedor aplicar seu próprio
                # padrão, em vez de arriscar um número inventado.
                return None
            return model_limit if model_limit >= 16 else None

        # Valor manual do usuário: nunca deixa passar do que o modelo aceita.
        if model_limit is not None:
            if model_limit < 16:
                return None
            return min(configured, model_limit)
        return configured

    # ------------------------------------------------------------------ #
    # Envio                                                                #
    # ------------------------------------------------------------------ #

    def send(
        self,
        model: str,
        messages: List[Any],
        on_delta: Callable[[str], None],
        # on_done(display, raw): `display` é o texto com os blocos de planilha
        # já trocados por links; `raw` é o texto original do modelo, com os
        # blocos intactos. São iguais quando não houve planilha na resposta.
        # O 3º argumento é a lista de fontes da pesquisa na web
        # ([{"url", "title"}, ...]; vazia quando não houve pesquisa).
        on_done: Callable[[str, str, List[Dict[str, str]]], None],
        on_error: Callable[[str], None],
        on_usage: Optional[Callable[[Dict[str, Any]], None]] = None,
        # on_reasoning(texto): chamado com os pedaços do raciocínio interno do
        # modelo (quando o modelo/provedor expõe isso), ANTES do conteúdo
        # final começar a chegar. Opcional — se None, o raciocínio é
        # simplesmente descartado, como no comportamento antigo.
        on_reasoning: Optional[Callable[[str], None]] = None,
        # on_retry(tentativa, total, espera_segundos): chamado quando uma
        # falha transitória (timeout, queda de conexão, 429/5xx) aciona uma
        # nova tentativa automática. Útil pra UI mostrar algo como
        # "Reconectando (tentativa 2/3)...".
        on_retry: Optional[Callable[[int, int, float], None]] = None,
        # web_search: liga a pesquisa na web (server tool do OpenRouter)
        # SÓ para este envio. Vem do botão ao lado do "Enviar", que volta a
        # ficar desligado depois de cada mensagem — de propósito, para a
        # busca (que tem custo extra) nunca ficar ligada por esquecimento.
        web_search: bool = False,
        # reasoning_effort: esforço de raciocínio da conversa (botão 💭 ao
        # lado do "Enviar", guardado em cada conversa). None = usa o padrão
        # da config.
        reasoning_effort: Optional[str] = None,
        # name_hint: título da conversa (o mesmo da barra lateral). Dá nome
        # às imagens, planilhas e pastas de arquivos geradas nesta resposta
        # ("dados-time-x_2026-11-30_1230.ods" em vez de "<uuid>.ods"). Ver
        # core/naming.py. None = nomes tirados só do conteúdo gerado.
        name_hint: Optional[str] = None,
    ) -> bool:
        with self._lock:
            if self._inflight:
                return False
            self._inflight = True
            self._cancel.clear()

        threading.Thread(
            target=self._worker,
            args=(model, messages, on_delta, on_done, on_error, on_usage, on_reasoning, on_retry),
            kwargs={
                "web_search": web_search,
                "reasoning_effort": reasoning_effort,
                "name_hint": name_hint,
            },
            daemon=True,
        ).start()
        return True

    # Resultados por pesquisa. Cada resultado aumenta o texto que o modelo
    # lê (tokens de entrada) e, no Exa, acima de 10 por pesquisa há custo
    # extra — 5 é o padrão do próprio OpenRouter.
    _WEB_SEARCH_MAX_RESULTS = 5

    _WEB_SEARCH_HINT = (
        "[O usuário ativou a pesquisa na web para esta mensagem. Use a "
        "ferramenta de pesquisa para basear a resposta em informações "
        "atuais. Não monte uma lista de fontes no fim da resposta: o "
        "aplicativo já mostra as páginas consultadas abaixo dela.]"
    )

    @staticmethod
    def _model_supports_tools(entry: Optional[Dict[str, Any]]) -> Optional[bool]:
        """True/False conforme o catálogo do OpenRouter diz que o modelo
        aceita ``tools``; None quando o catálogo não está disponível (aí
        deixamos o pedido seguir e o próprio OpenRouter decide)."""
        if not isinstance(entry, dict):
            return None
        supported = entry.get("supported_parameters")
        if not isinstance(supported, list):
            return None
        return "tools" in supported

    @staticmethod
    def _append_to_last_user(messages: List[Any], text: str) -> List[Any]:
        """Devolve uma cópia de ``messages`` com ``text`` acrescentado ao FIM
        da última mensagem do usuário.
        """
        result = list(messages)
        for index in range(len(result) - 1, -1, -1):
            message = result[index]
            if not (isinstance(message, dict) and message.get("role") == "user"):
                continue
            content = message.get("content", "")
            merged = dict(message)
            if isinstance(content, str):
                merged["content"] = f"{content}\n\n{text}" if content else text
            elif isinstance(content, list):
                # Mensagem multimodal (texto + imagens): acrescenta um bloco
                # de texto novo, sem tocar nos blocos existentes.
                merged["content"] = list(content) + [{"type": "text", "text": text}]
            else:
                break
            result[index] = merged
            return result
        result.append({"role": "user", "content": text})
        return result

    @staticmethod
    def _last_user_content(messages: List[Any]) -> Any:
        """``content`` da última mensagem do usuário ("" se não houver)."""
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                return message.get("content", "")
        return ""

    # Cache de prompt
    _CACHE_CONTROL = {"type": "ephemeral"}

    @staticmethod
    def _wants_cache_control(model: str) -> bool:
        return model.lower().startswith("anthropic/")

    def _worker(
        self,
        model: str,
        messages: List[Any],
        on_delta: Callable[[str], None],
        # on_done(display, raw): `display` é o texto com os blocos de planilha
        # já trocados por links; `raw` é o texto original do modelo, com os
        # blocos intactos. São iguais quando não houve planilha na resposta.
        # O 3º argumento é a lista de fontes da pesquisa na web
        # ([{"url", "title"}, ...]; vazia quando não houve pesquisa).
        on_done: Callable[[str, str, List[Dict[str, str]]], None],
        on_error: Callable[[str], None],
        on_usage: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        on_retry: Optional[Callable[[int, int, float], None]] = None,
        web_search: bool = False,
        reasoning_effort: Optional[str] = None,
        name_hint: Optional[str] = None,
    ) -> None:
        try:
            maritaca = is_maritaca_model(model)
            if maritaca and not self.config.has_maritaca_key:
                raise OpenRouterError(
                    _("Configure a chave da API da Maritaca em Preferências "
                      "para usar o modelo {model}.").format(model=model)
                )
            if not maritaca and not self.config.has_openrouter_key:
                raise OpenRouterError(
                    _("Configure a chave da API do OpenRouter em Preferências "
                      "para usar o modelo {model}.").format(model=model)
                )
            client = self._build_client(model)
            messages = self._inject_capabilities(messages)
            # Lembrete do "arquivo=" junto do pedido: com anexos longos, os
            # modelos menores esquecem a regra do system prompt e entregam o
            # arquivo numa cerca comum. Vai só neste envio, não no histórico.
            wants_file = (
                not self._is_image_model(model)
                and file_gen.user_wants_file(self._last_user_content(messages))
            )
            if wants_file:
                messages = self._append_to_last_user(messages, file_gen.request_reminder())
            extra: Dict[str, Any] = {}

            if web_search:
                if maritaca:
                    # A pesquisa é uma server tool do OpenRouter; a API da
                    # Maritaca não a executa.
                    raise OpenRouterError(
                        _("A pesquisa na web só está disponível nos modelos do "
                          "OpenRouter. Desative o botão de pesquisa ou escolha "
                          "outro modelo.")
                    )
                if self._is_image_model(model):
                    # Modelos de imagem não usam ferramentas; a busca seria
                    # ignorada ou recusada pelo provedor.
                    raise OpenRouterError(
                        _("A pesquisa na web não funciona com modelos de geração "
                          "de imagem. Desative o botão de pesquisa e envie de novo.")
                    )
                supports = self._model_supports_tools(self._get_model_entry(client, model))
                if supports is False:
                    raise OpenRouterError(
                        _("O modelo {model} não aceita ferramentas (tools), então "
                          "não consegue usar a pesquisa na web. Escolha outro "
                          "modelo ou desative o botão de pesquisa.").format(model=model)
                    )
                extra["tools"] = [web_search_tool(self._WEB_SEARCH_MAX_RESULTS)]
                messages = self._append_to_last_user(messages, self._WEB_SEARCH_HINT)
            if self._wants_cache_control(model):
                extra["cache_control"] = dict(self._CACHE_CONTROL)

            # Esforço de raciocínio da conversa (botão 💭); sem ele, o padrão
            # da config.
            effort = (
                reasoning_effort
                if reasoning_effort in REASONING_EFFORT_CHOICES
                else self.config.reasoning_effort
            )

            # Temperatura das Preferências. None = não mandar o campo (o
            # modelo usa o padrão dele).
            temperature: Optional[float] = self.config.temperature

            if maritaca:
                # A Maritaca recebe só parâmetros padrão da API da OpenAI
                # (temperature, max_tokens e, no S5, reasoning_effort).
                # ``reasoning`` e ``provider`` são extensões do OpenRouter e
                # ficam de fora. O S5 recusa temperatura diferente de 1.
                if not accepts_temperature(model):
                    temperature = None
                max_tokens = self._resolve_max_tokens(client, model, messages)
                maritaca_effort = reasoning_effort_param(model, effort)
                if maritaca_effort:
                    extra["reasoning_effort"] = maritaca_effort
            elif self._is_image_model(model):
                extra["modalities"] = ["image", "text"]
                # Não força max_tokens pra modelos de imagem: o valor
                # configurado em Preferências é pensado pra respostas de
                # texto e pode ser bem maior que a janela de contexto do
                # modelo de imagem, causando erro de limite de contexto
                # mesmo com a modalidade correta. Deixa o provedor decidir.
                max_tokens = None
            else:
                max_tokens = self._resolve_max_tokens(client, model, messages)
                # Ver _build_reasoning_param: o antigo reasoning.max_tokens
                # quase igual ao teto forçava raciocínio máximo em toda
                # mensagem. Agora só manda algo se o usuário escolher um
                # nível. Com um nível (effort), o próprio OpenRouter reserva
                # a fatia da resposta final (ex.: "high" usa ~80% do teto).
                reasoning = self._build_reasoning_param(
                    effort,
                    self._get_model_entry(client, model),
                )
                if reasoning:
                    extra["reasoning"] = reasoning

            provider = None
            if not maritaca:
                provider = self._build_provider_param(
                    self.config.provider_sort, self.config.privacy_filter
                )
            if provider:
                extra["provider"] = provider

            # Sinaliza se algum pedaço da resposta (raciocínio ou conteúdo)
            # já chegou a ser entregue à UI. Uma vez True, uma falha de rede
            # não pode mais ser resolvida com retry silencioso: o usuário já
            # está vendo uma resposta parcial, e reenviar do zero duplicaria
            # ou embaralharia o texto.
            got_data = False

            def _wrapped_on_delta(text: str) -> None:
                nonlocal got_data
                if text:
                    got_data = True
                GLib.idle_add(on_delta, text)

            def _wrapped_on_reasoning(text: str) -> None:
                nonlocal got_data
                if text:
                    got_data = True
                if on_reasoning is not None:
                    GLib.idle_add(on_reasoning, text)

            attempt = 0
            while True:
                attempt += 1
                try:
                    if self.config.stream:
                        full, images, usage, _reasoning = client.stream_chat(
                            model=model,
                            messages=messages,
                            on_delta=_wrapped_on_delta,
                            on_reasoning=_wrapped_on_reasoning,
                            should_cancel=self._cancel.is_set,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            **extra,
                        )
                    else:
                        full, images, usage, reasoning = client.chat(
                            model=model,
                            messages=messages,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            **extra,
                        )
                        # Sem streaming não há "ao vivo" possível, mas ainda
                        # mostramos o raciocínio completo antes da resposta
                        # final, caso o provedor o tenha devolvido.
                        if reasoning and on_reasoning is not None:
                            GLib.idle_add(on_reasoning, reasoning)
                        GLib.idle_add(on_delta, full)
                    break  # sucesso — sai do loop de tentativas
                except OpenRouterError as exc:
                    if self._cancel.is_set():
                        raise
                    # Garantia para modelos novos que a regra fixa ainda não
                    # conhece: se a API recusar a temperatura ou o esforço de
                    # raciocínio (HTTP 400 "Unsupported value/parameter"),
                    # reenvia uma vez sem o campo. Não conta como tentativa.
                    if not got_data:
                        if temperature is not None and self._rejects_param(exc, "temperature"):
                            logger.warning(
                                "%s recusou temperature=%s; reenviando sem o campo.",
                                model, temperature,
                            )
                            temperature = None
                            attempt -= 1
                            continue
                        if "reasoning_effort" in extra and self._rejects_param(exc, "reasoning_effort"):
                            logger.warning(
                                "%s recusou reasoning_effort=%s; reenviando sem o campo.",
                                model, extra["reasoning_effort"],
                            )
                            extra.pop("reasoning_effort")
                            attempt -= 1
                            continue
                    exhausted = attempt >= self._MAX_RETRY_ATTEMPTS
                    if not exc.retryable or got_data or exhausted:
                        raise
                    delay = self._RETRY_BASE_DELAY * (2 ** (attempt - 1))
                    logger.warning(
                        "Tentativa %d/%d falhou (%s); nova tentativa em %.0fs",
                        attempt,
                        self._MAX_RETRY_ATTEMPTS,
                        exc,
                        delay,
                    )
                    if on_retry is not None:
                        GLib.idle_add(on_retry, attempt, self._MAX_RETRY_ATTEMPTS, delay)
                    # Espera em passos curtos pra continuar respondendo a um
                    # cancelamento pedido pelo usuário durante a espera.
                    waited = 0.0
                    step = 0.2
                    while waited < delay:
                        if self._cancel.is_set():
                            raise OpenRouterError(_("Cancelado pelo usuário.")) from exc
                        time.sleep(step)
                        waited += step
                    continue

            if images:
                markdown_links = self._save_generated_images(images, name_hint)
                if markdown_links:
                    # Nome próprio: `extra` acima é o dict de kwargs da API.
                    suffix = ("\n\n" if full.strip() else "") + markdown_links
                    full += suffix
                    GLib.idle_add(on_delta, suffix)

            # Blocos com arquivo=, ```ods / ```xlsx / ```csv e ```odp viram
            # arquivos locais + link
            # clicável. Roda depois do streaming, então a bolha ainda mostra
            # o bloco cru — o `on_done` substitui o texto pela versão
            # processada.
            #
            # O texto ANTES da conversão é devolvido junto: é o que permite a
            # janela reenviar a spec ao modelo num pedido de ajuste ("troca a
            # cor", "adiciona uma coluna"). Sem ele o histórico só teria o
            # link file://, e o modelo reinventaria a planilha do zero.
            truncated = getattr(client, "last_finish_reason", None) == "length"
            # Com o botão Parar não há finish_reason, mas um bloco aberto
            # também é um arquivo pela metade.
            interrupted = truncated or self._cancel.is_set()
            if full:
                # Modelo que entregou o arquivo sem o "arquivo=": acrescenta.
                # Em `full`, e não só em `display`, para o histórico reenviado
                # mostrar ao modelo o formato certo.
                full = file_gen.tag_unnamed_files(
                    full, truncated=interrupted, wants_file=wants_file
                )
            display = full
            if full:
                # Arquivos primeiro: depois deles não sobra nenhuma cerca com
                # "arquivo=" para os conversores seguintes interpretarem.
                display = file_gen.save_generated_files(
                    display, GLib.get_user_data_dir(),
                    lambda path: GLib.filename_to_uri(path, None),
                    truncated=interrupted,
                    name_hint=name_hint,
                )
                display = ChatAssistant._save_generated_spreadsheets(display, name_hint)
                display = ChatAssistant._save_generated_presentations(display, name_hint)
                display = ChatAssistant._save_untagged_specs(display, name_hint)

            # Resposta cortada pelo limite de tokens: uma planilha ou
            # apresentação longa chega com o JSON pela metade e fica crua na
            # bolha. Sem o aviso, parecia que o app tinha falhado na conversão.
            # Vai só no texto exibido; o histórico reenviado continua igual.
            if truncated and not self._cancel.is_set():
                display = (display.rstrip() + "\n\n" if display.strip() else "") + "_⚠️ " + _(
                    "A resposta foi cortada pelo limite de tokens do modelo antes de "
                    "terminar. Se era um arquivo, planilha ou apresentação, peça uma "
                    "versão mais curta, aumente o limite em Preferências ou use outro "
                    "modelo."
                ) + "_"

            if usage and on_usage is not None:
                GLib.idle_add(on_usage, usage)

            # Páginas citadas pela pesquisa na web (vazio sem pesquisa).
            # Vão separadas do texto: a janela as guarda num campo próprio
            # da mensagem e as mostra num bloco "Fontes" abaixo da resposta,
            # sem misturar com o que é reenviado ao modelo no histórico.
            sources = list(client.last_citations) if web_search else []

            GLib.idle_add(on_done, display, full, sources)
        except OpenRouterError as exc:
            GLib.idle_add(on_error, self._explain_privacy_error(str(exc), model))
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Erro inesperado no chat")
            GLib.idle_add(on_error, str(exc))
        finally:
            with self._lock:
                self._inflight = False

    # ------------------------------------------------------------------ #
    # Modelos                                                              #
    # ------------------------------------------------------------------ #

    def fetch_models(
        self,
        on_done: Callable[[List[str]], None],
        on_error: Callable[[str], None],
    ) -> None:
        """Atualiza os catálogos dos provedores com chave configurada.

        ``on_done`` recebe só os IDs do OpenRouter (a janela grava em
        ``config.models``). Os da Maritaca vão direto para
        ``config.maritaca_models`` antes de ``on_done`` ser chamado. Sem
        chave do OpenRouter, ``on_done`` recebe a lista atual, sem mudança.
        Se só um dos provedores falhar, o outro é atualizado mesmo assim.
        """
        has_openrouter = self.config.has_openrouter_key
        has_maritaca = self.config.has_maritaca_key

        def worker() -> None:
            openrouter_ids: Optional[List[str]] = None
            maritaca_ids: Optional[List[str]] = None
            errors: List[str] = []

            if has_openrouter:
                try:
                    client = self._build_client()
                    openrouter_ids = self._ids_from(client.list_models())
                    if self.config.privacy_filter == "zdr":
                        openrouter_ids = self._keep_zdr_models(client, openrouter_ids)
                except OpenRouterError as exc:
                    errors.append(str(exc))
                except Exception as exc:  # pylint: disable=broad-except
                    logger.exception("Erro ao buscar modelos do OpenRouter")
                    errors.append(str(exc))

            if has_maritaca:
                try:
                    maritaca_ids = self._ids_from(self._build_maritaca_client().list_models())
                except OpenRouterError as exc:
                    errors.append(str(exc))
                except Exception as exc:  # pylint: disable=broad-except
                    logger.exception("Erro ao buscar modelos da Maritaca")
                    errors.append(f"Maritaca: {exc}")

            if openrouter_ids is None and maritaca_ids is None:
                GLib.idle_add(on_error, "\n".join(errors) or _("Nenhum provedor configurado."))
                return
            for message in errors:
                logger.warning("Atualização parcial do catálogo: %s", message)

            def finish() -> bool:
                # Roda na thread da interface: é seguro mexer na config aqui.
                if maritaca_ids:
                    self.config.maritaca_models = maritaca_ids
                ids = openrouter_ids if openrouter_ids is not None else self.config.models
                on_done(ids)
                return False

            GLib.idle_add(finish)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _ids_from(raw: List[Dict[str, Any]]) -> List[str]:
        return sorted(
            {
                str(item.get("id")).strip()
                for item in raw
                if isinstance(item, dict) and item.get("id")
            }
        )

    # O roteador automático não é um modelo com provedores próprios (ele
    # escolhe um modelo na hora do envio), então não aparece na lista ZDR.
    # Fica no seletor; se não houver opção compatível, o envio avisa.
    _ZDR_ALWAYS_KEEP = ("openrouter/auto",)

    @classmethod
    def _keep_zdr_models(cls, client: OpenRouterClient, ids: List[str]) -> List[str]:
        """Deixa só os modelos com pelo menos um provedor de retenção zero.

        Sem a lista ZDR não dá para saber quais modelos funcionariam; em vez
        de mostrar o catálogo inteiro (e o usuário só descobrir no erro do
        envio), a atualização falha com uma mensagem clara."""
        try:
            zdr_ids = client.list_zdr_model_ids()
        except OpenRouterError as exc:
            raise OpenRouterError(
                _("Não foi possível obter a lista de provedores com retenção "
                  "zero, então o catálogo não foi atualizado: {error}").format(error=exc),
                retryable=exc.retryable,
            ) from exc
        return [i for i in ids if i in zdr_ids or i in cls._ZDR_ALWAYS_KEEP]

    # ------------------------------------------------------------------ #
    # Suporte a anexos                                                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def is_image(path: str) -> bool:
        return os.path.splitext(path)[1].lower() in _IMAGE_EXTENSIONS

    @staticmethod
    def is_svg(path: str) -> bool:
        return os.path.splitext(path)[1].lower() in _SVG_EXTENSIONS

    @staticmethod
    def is_html(path: str) -> bool:
        return os.path.splitext(path)[1].lower() in _HTML_EXTENSIONS

    @staticmethod
    def supported_attachment(path: str) -> bool:
        ext = os.path.splitext(path)[1].lower()
        if ext in _TEXT_EXTENSIONS:
            return True
        if ext in _HTML_EXTENSIONS:
            # Só biblioteca padrão: sempre disponível.
            return True
        if ext in _IMAGE_EXTENSIONS:
            return True
        if ext in _SVG_EXTENSIONS:
            # Sem o rasterizador o SVG ainda vai como texto.
            return True
        if ext == ".pdf":
            return bool(PDF_AVAILABLE)
        if ext == ".odt":
            return bool(ODT_AVAILABLE)
        if ext == ".ods":
            return bool(ODT_AVAILABLE)
        if ext == ".odp":
            return bool(ODT_AVAILABLE)
        if ext == ".xlsx":
            return bool(XLSX_AVAILABLE)
        return False

    @staticmethod
    def unsupported_reason(path: str) -> str:
        ext = os.path.splitext(path)[1].lower()
        if ext == ".pdf" and not PDF_AVAILABLE:
            return _("Instale python3-pypdf para anexar PDFs.")
        if ext == ".odt" and not ODT_AVAILABLE:
            return _("Instale python3-odfpy para anexar arquivos ODT.")
        if ext == ".ods" and not ODT_AVAILABLE:
            return _("Instale python3-odfpy para anexar arquivos ODS.")
        if ext == ".odp" and not ODT_AVAILABLE:
            return _("Instale python3-odfpy para anexar arquivos ODP.")
        if ext == ".pptx":
            return _("Arquivos .pptx não são suportados. Salve como .odp no "
                     "LibreOffice Impress e anexe de novo.")
        if ext == ".xlsx" and not XLSX_AVAILABLE:
            return _("Instale python3-openpyxl para anexar arquivos XLSX.")
        if ext == ".docx":
            return _("Arquivos .docx não são suportados. Converta para .odt ou .txt.")
        return _("Tipo de arquivo não suportado.")

    @staticmethod
    def read_text_attachment(path: str) -> str:
        """Extrai texto de documentos (PDF, ODT, ODS, ODP, XLSX, HTML, texto puro)."""
        ext = os.path.splitext(path)[1].lower()
        if ext in _HTML_EXTENSIONS:
            return html_reader.read_html(path)
        if ext == ".pdf":
            return ChatAssistant._read_pdf(path)
        if ext == ".odt":
            return ChatAssistant._read_odt(path)
        if ext == ".ods":
            return ChatAssistant._read_ods(path)
        if ext == ".odp":
            return ChatAssistant._read_odp(path)
        if ext == ".xlsx":
            return ChatAssistant._read_xlsx(path)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as exc:
            raise RuntimeError(_("Erro ao ler arquivo: {error}").format(error=exc)) from exc
        if ext in _SVG_EXTENSIONS:
            text = ChatAssistant._strip_svg_data_uris(text)
        return text

    # Alias para compatibilidade com código existente.
    read_attachment = read_text_attachment

    # Assinaturas (magic numbers) dos formatos de imagem suportados. A
    # extensão do arquivo (.jpg, .png etc.) é só um nome escolhido pelo
    # usuário — nada garante que os bytes reais batem com ela. É comum uma
    # captura de tela sair como PNG e depois ser renomeada para .jpg (ou
    # vice-versa). Se a data URI declarar um MIME que não bate com os bytes
    # de fato, o provedor tenta decodificar no formato errado, falha e em
    # vez de dar erro claro alguns pipelines simplesmente repassam o blob
    # bruto ao modelo como texto — que aí "vê" só ruído/caracteres
    # repetidos. Por isso sempre inspecionamos os bytes primeiro.
    _MAGIC_SIGNATURES = (
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
    )

    @staticmethod
    def _sniff_mime(data: bytes, fallback: str) -> str:
        for signature, mime in ChatAssistant._MAGIC_SIGNATURES:
            if data.startswith(signature):
                return mime
        # WEBP: RIFF....WEBP — os 4 primeiros bytes são "RIFF", só nos
        # bytes 8-12 é que aparece o marcador "WEBP" de fato.
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        # Formato não reconhecido pela assinatura: cai para o palpite feito
        # pela extensão do arquivo, em vez de travar o envio.
        return fallback

    @staticmethod
    def read_image_attachment(path: str) -> Dict[str, Any]:
        """
        Lê uma imagem e devolve o bloco multimodal para a API:
        {"type": "image_url", "image_url": {"url": "data:<mime>;base64,..."}}
        """
        guessed, _encoding = mimetypes.guess_type(path)
        if not guessed:
            ext = os.path.splitext(path)[1].lower().lstrip(".")
            # jpg → jpeg para compatibilidade com o padrão MIME
            ext = "jpeg" if ext == "jpg" else ext
            guessed = f"image/{ext}"
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError as exc:
            raise RuntimeError(_("Erro ao ler imagem: {error}").format(error=exc)) from exc
        # A extensão é só um palpite; os bytes reais mandam.
        mime = ChatAssistant._sniff_mime(raw, guessed)
        data = base64.b64encode(raw).decode("ascii")
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{data}"},
        }

    # ------------------------------------------------------------------ #
    # SVG                                                                  #
    # ------------------------------------------------------------------ #

    # Lado maior do PNG gerado a partir do SVG. Vetor não tem tamanho
    # "real": ícones de 16-24 px seriam ilegíveis para o modelo, e desenhos
    # de 5000 px gastariam tokens à toa. 1024 é nítido e barato.
    _SVG_RASTER_SIZE = 1024

    # Imagens embutidas (<image href="data:image/png;base64,...">) podem
    # deixar um SVG exportado com megabytes de base64, que como texto
    # custariam uma fortuna em tokens e não dizem nada ao modelo. No código
    # enviado elas viram um marcador; no PNG continuam aparecendo.
    _RE_SVG_DATA_URI = re.compile(
        r"data:([\w.+-]+/[\w.+-]+)((?:;[\w.+-]+=[^;,\s\"']*)*);base64,[A-Za-z0-9+/=\s]+"
    )

    @staticmethod
    def _strip_svg_data_uris(text: str) -> str:
        return ChatAssistant._RE_SVG_DATA_URI.sub(
            lambda m: f"data:{m.group(1)};base64,[imagem embutida omitida]", text
        )

    @staticmethod
    def rasterize_svg(path: str) -> Dict[str, Any]:
        """Renderiza um SVG em PNG e devolve o bloco multimodal ``image_url``.

        O fundo transparente é achatado sobre branco: muitos SVGs (ícones,
        diagramas) são traços escuros sobre fundo transparente, e alguns
        provedores tratam a transparência como preto — o modelo veria uma
        imagem toda preta.
        """
        if not svg_raster_available():
            raise RuntimeError(
                _("Rasterização de SVG indisponível (falta o loader de SVG da "
                  "librsvg para o gdk-pixbuf).")
            )
        size = ChatAssistant._SVG_RASTER_SIZE
        try:
            # Com preserve_aspect_ratio=True o SVG é escalado (para cima ou
            # para baixo) até caber num quadrado size x size.
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, size, size, True)
            if pixbuf.get_has_alpha():
                width, height = pixbuf.get_width(), pixbuf.get_height()
                # Xadrez com as duas cores brancas = fundo branco liso.
                pixbuf = pixbuf.composite_color_simple(
                    width, height, GdkPixbuf.InterpType.BILINEAR,
                    255, max(width, height), 0xFFFFFF, 0xFFFFFF,
                )
            ok, data = pixbuf.save_to_bufferv("png", [], [])
        except Exception as exc:  # GLib.Error, SVG malformado etc.
            raise RuntimeError(_("Erro ao rasterizar SVG: {error}").format(error=exc)) from exc
        if not ok or not data:
            raise RuntimeError(_("Erro ao rasterizar SVG: PNG vazio."))
        encoded = base64.b64encode(bytes(data)).decode("ascii")
        return {
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{encoded}"},
        }

    @staticmethod
    def read_svg_attachment(path: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Lê um SVG e devolve ``(código, bloco_png)``.

        O código vai como texto (o modelo pode ler e editar o desenho) e o
        PNG como imagem (o modelo vê o resultado). Se a rasterização falhar
        — loader ausente, SVG que a librsvg não entende —, devolve só o
        código, com ``None`` no lugar do PNG, em vez de impedir o envio.
        """
        text = ChatAssistant.read_text_attachment(path)
        try:
            image = ChatAssistant.rasterize_svg(path)
        except RuntimeError as exc:
            logger.info("SVG enviado só como texto (%s): %s", path, exc)
            image = None
        return text, image

    _RE_DATA_URI = re.compile(r"^data:([^;]+);base64,(.+)$", re.DOTALL)

    # Blocos de planilha gerados pelo modelo.
    #
    # O group(1) é o formato (ods/xlsx) e o group(2) é o JSON — o formato
    # vem da cerca porque é assim que o modelo sinaliza a escolha pedida no
    # system prompt, sem precisar de mais uma chave dentro da spec.
    #
    # O `[ \t]*` tolera espaço em volta do nome da linguagem e o `\r?` cobre
    # quebra de linha estilo Windows. O `(?:```|\Z)` no fim aceita bloco sem
    # cerca de fechamento: modelos esquecem de fechar com frequência quando
    # o bloco é a última coisa da resposta, e sem essa tolerância o JSON
    # inteiro vazaria cru para a bolha.
    _RE_SHEET_BLOCK = re.compile(
        r"```[ \t]*(ods|xlsx)[ \t]*\r?\n(.*?)(?:```|\Z)", re.DOTALL | re.IGNORECASE
    )
    _RE_CSV_BLOCK = re.compile(
        r"```[ \t]*csv[ \t]*\r?\n(.*?)(?:```|\Z)", re.DOTALL | re.IGNORECASE
    )
    # Apresentações: mesma tolerância das planilhas. ```pptx é aceito só
    # como rede de segurança (o prompt pede odp) e também vira .odp.
    _RE_SLIDES_BLOCK = re.compile(
        r"```[ \t]*(?:odp|pptx)[ \t]*\r?\n(.*?)(?:```|\Z)", re.DOTALL | re.IGNORECASE
    )

    @staticmethod
    def _save_generated_images(image_urls: List[str], name_hint: Optional[str] = None) -> str:
        """Salva imagens geradas pelo modelo (data URIs base64) em disco e
        devolve um bloco Markdown com links clicáveis para cada uma.

        O nome vem do título da conversa: "Desenhe um gato astronauta" →
        ``gato-astronauta_2026-11-30_1230.png`` (``-2``, ``-3``... quando o
        modelo devolve várias imagens de uma vez)."""
        if not image_urls:
            return ""
        images_dir = os.path.join(GLib.get_user_data_dir(), "por-ai", "images")
        try:
            os.makedirs(images_dir, exist_ok=True)
        except OSError:
            return ""

        subject = naming.pick_subject(sentence=name_hint, fallback=_("Imagem gerada"))
        links: List[str] = []
        for url in image_urls:
            if not isinstance(url, str):
                continue
            match = ChatAssistant._RE_DATA_URI.match(url)
            if not match:
                if url.startswith(("http://", "https://")):
                    links.append(f"[{_('Imagem gerada')}]({url})")
                continue
            mime, b64data = match.group(1), match.group(2)
            ext = mimetypes.guess_extension(mime) or ".png"
            if ext == ".jpe":
                ext = ".jpg"
            try:
                raw = base64.b64decode(b64data)
            except Exception:
                continue
            path = naming.unique_path(images_dir, subject, ext)
            try:
                with open(path, "wb") as f:
                    f.write(raw)
            except OSError:
                continue
            links.append(f"[{_('Imagem gerada')}]({GLib.filename_to_uri(path, None)})")
        return "\n".join(links)

    @staticmethod
    def _spreadsheets_dir() -> Optional[str]:
        """Cria (se preciso) e devolve o diretório das planilhas geradas.
        Devolve None se não for possível criar — o chamador então deixa a
        resposta intacta."""
        path = os.path.join(GLib.get_user_data_dir(), "por-ai", "spreadsheets")
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            logger.warning("Não foi possível criar %s: %s", path, exc)
            return None
        return path

    @staticmethod
    def _save_generated_spreadsheets(text: str, name_hint: Optional[str] = None) -> str:
        """Converte blocos de planilha da resposta em arquivos locais.

        Três formatos são aceitos:

        * ```ods — JSON com dados e estilo, gera .ods formatado (cores,
          negrito, larguras). É o formato pedido no system prompt.
        * ```xlsx — mesma spec, saída em .xlsx. O system prompt só pede
          este quando o usuário menciona Excel explicitamente.
        * ```csv — texto puro, gera .csv sem formatação. Mantido porque
          nem todo modelo segue a instrução, e é melhor entregar uma
          planilha sem cor do que não entregar nada.

        Quando um bloco não pode ser convertido — JSON malformado, spec sem
        colunas, nenhum backend instalado, erro de escrita — o bloco
        original é preservado na resposta. Sumir com os dados do usuário
        por causa de uma falha de conversão seria pior do que mostrá-los
        crus.

        ``name_hint`` (título da conversa) dá nome ao arquivo quando a spec
        não traz um nome útil — ver _sheet_link.
        """
        directory = ChatAssistant._spreadsheets_dir()
        if directory is None:
            return text

        def _save_sheet(match: re.Match) -> str:
            raw = match.group(2).strip()
            if not raw:
                return match.group(0)
            spec = ChatAssistant._load_json_lenient(raw)
            if not isinstance(spec, dict):
                logger.info("Bloco de planilha com JSON inválido")
                return match.group(0)
            link = ChatAssistant._sheet_link(spec, match.group(1).lower(), name_hint)
            return link or match.group(0)

        def _save_csv(match: re.Match) -> str:
            content = match.group(1).strip()
            if not content:
                return match.group(0)
            # CSV não tem título nem nome de aba: só a conversa nomeia.
            subject = naming.pick_subject(sentence=name_hint, fallback=_("Planilha"))
            path = naming.unique_path(directory, subject, "csv")
            try:
                with open(path, "w", encoding="utf-8", newline="") as handle:
                    handle.write(content)
            except OSError as exc:
                logger.info("Falha ao gravar planilha csv: %s", exc)
                return match.group(0)
            uri = GLib.filename_to_uri(path, None)
            return "[" + _("Baixar planilha (.{ext})").format(ext="csv") + f"]({uri})"

        text = ChatAssistant._RE_SHEET_BLOCK.sub(_save_sheet, text)
        return ChatAssistant._RE_CSV_BLOCK.sub(_save_csv, text)

    @staticmethod
    def _sheet_link(
        spec: Dict[str, Any], fmt: str = "", name_hint: Optional[str] = None
    ) -> Optional[str]:
        """Gera a planilha descrita por ``spec`` e devolve o link Markdown,
        ou None se não for possível (o chamador mantém o bloco original).
        ``fmt`` vazio = formato preferido (ods).

        Nome do arquivo, primeiro que for útil: ``title`` da spec (se o
        modelo mandar), ``sheet_name``, título do gráfico, título da
        conversa. Nomes padrão como "Planilha1" ou "Sheet" são pulados:
        ``vendas-q3_2026-11-30_1230.ods``.
        """
        formats = available_formats()
        if not formats:
            return None
        directory = ChatAssistant._spreadsheets_dir()
        if directory is None:
            return None
        # Se o backend do formato pedido não existe, entrega no outro em
        # vez de devolver JSON cru: planilha no formato "errado" ainda é
        # uma planilha, e o usuário converte em dois cliques.
        if fmt not in formats:
            if fmt:
                logger.info("Backend %s ausente, gerando em %s", fmt, formats[0])
            fmt = formats[0]
        chart = spec.get("chart") if isinstance(spec.get("chart"), dict) else {}
        subject = naming.pick_subject(
            spec.get("title"), spec.get("sheet_name"), chart.get("title"),
            sentence=name_hint, fallback=_("Planilha"),
        )
        path = naming.unique_path(directory, subject, fmt)
        try:
            build_sheet(spec, path, fmt)
        except (SheetSpecError, OSError, ValueError) as exc:
            logger.info("Falha ao gerar planilha: %s", exc)
            return None
        uri = GLib.filename_to_uri(path, None)
        return "[" + _("Baixar planilha (.{ext})").format(ext=fmt) + f"]({uri})"

    @staticmethod
    def _presentations_dir() -> Optional[str]:
        """Como _spreadsheets_dir, para as apresentações geradas."""
        path = os.path.join(GLib.get_user_data_dir(), "por-ai", "presentations")
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            logger.warning("Não foi possível criar %s: %s", path, exc)
            return None
        return path

    @staticmethod
    def _presentation_link(spec: Any, name_hint: Optional[str] = None) -> Optional[str]:
        """Gera a apresentação descrita por ``spec`` e devolve o link
        Markdown, ou None se não for possível.

        O nome do arquivo vem do título da apresentação ("Resultados Q3" →
        resultados-q3_2026-11-30_1230.odp): é o nome que a pessoa vê ao
        anexar o arquivo num e-mail. Sem título útil, vale o da conversa.
        A data e hora (mais ``-2``, ``-3`` se preciso) evitam sobrescrever
        a versão anterior quando ela pede ajustes, e as mantêm em ordem.
        """
        if not slide_gen.available():
            return None
        directory = ChatAssistant._presentations_dir()
        if directory is None:
            return None
        try:
            title, _theme, _slides = slide_gen.parse_spec(spec)
            subject = naming.pick_subject(
                title, sentence=name_hint, fallback=_("Apresentação")
            )
            path = naming.unique_path(directory, subject, "odp")
            slide_gen.build_presentation(spec, path)
        except (slide_gen.SlideSpecError, OSError, ValueError) as exc:
            logger.info("Falha ao gerar apresentação: %s", exc)
            return None
        uri = GLib.filename_to_uri(path, None)
        return "[" + _("Baixar apresentação (.{ext})").format(ext="odp") + f"]({uri})"

    @staticmethod
    def _save_generated_presentations(text: str, name_hint: Optional[str] = None) -> str:
        """Converte blocos ```odp da resposta em arquivos .odp locais.

        Mesmas regras de _save_generated_spreadsheets: se o bloco não puder
        ser convertido (JSON malformado, spec sem slides, odfpy ausente,
        erro de escrita), ele fica intacto na resposta.
        """
        if not slide_gen.available():
            return text

        def _save(match: re.Match) -> str:
            raw = match.group(1).strip()
            if not raw:
                return match.group(0)
            spec = ChatAssistant._load_json_lenient(raw)
            if spec is None:
                logger.info("Bloco de apresentação com JSON inválido")
                return match.group(0)
            return ChatAssistant._presentation_link(spec, name_hint) or match.group(0)

        return ChatAssistant._RE_SLIDES_BLOCK.sub(_save, text)

    # Qualquer bloco cercado, com a linguagem (pode ser vazia) no group(1).
    # Casa o bloco inteiro de uma vez, para a cerca de FECHAMENTO de um
    # bloco ```python nunca ser confundida com a abertura de outro.
    # O `[^\n]*` engole o resto da linha de abertura (ex.: "arquivo=x.py"):
    # sem ele, um bloco com algo além da linguagem não casava, e a cerca de
    # fechamento dele passava a ser lida como abertura de outro bloco.
    _RE_ANY_FENCE = re.compile(
        r"```[ \t]*([\w+-]*)[^\n]*\r?\n(.*?)(?:```|\Z)", re.DOTALL
    )
    _UNTAGGED_JSON_LANGS = {"", "json", "jsonc", "json5"}
    # JSON solto, sem cerca: um objeto que começa no início de uma linha.
    _RE_BARE_JSON_START = re.compile(r"(?m)^[ \t]*\{")

    @staticmethod
    def _classify_spec(spec: Any) -> Optional[str]:
        """'slides' ou 'sheet' quando o JSON tem claramente o formato de uma
        das specs; None para qualquer outro JSON (que fica como código)."""
        if not isinstance(spec, dict):
            return None
        slides = spec.get("slides")
        if isinstance(slides, list) and any(isinstance(item, dict) for item in slides):
            return "slides"
        columns = spec.get("columns")
        if isinstance(columns, list) and columns and isinstance(spec.get("rows"), list):
            return "sheet"
        return None

    @staticmethod
    def _spec_link(spec: Any, name_hint: Optional[str] = None) -> Optional[str]:
        kind = ChatAssistant._classify_spec(spec)
        if kind == "slides":
            return ChatAssistant._presentation_link(spec, name_hint)
        if kind == "sheet":
            return ChatAssistant._sheet_link(spec, name_hint=name_hint)
        return None

    @staticmethod
    def _save_untagged_specs(text: str, name_hint: Optional[str] = None) -> str:
        """Rede de segurança para modelos que não seguem a cerca pedida.

        Os modelos da Maritaca, por exemplo, tendem a cercar o JSON com
        ```json (ou sem linguagem) em vez de ```odp / ```ods, e às vezes
        mandam o JSON sem cerca nenhuma. Aqui esses blocos são convertidos
        SÓ quando o conteúdo tem o formato exato de uma spec (``slides``
        com objetos, ou ``columns`` + ``rows``); qualquer outro JSON —
        um exemplo de API, um config — continua como código.

        Roda depois dos conversores específicos, então só vê o que eles
        deixaram passar.
        """
        def _fenced(match: re.Match) -> str:
            if match.group(1).lower() not in ChatAssistant._UNTAGGED_JSON_LANGS:
                return match.group(0)
            raw = match.group(2).strip()
            if not raw.startswith("{"):
                return match.group(0)
            spec = ChatAssistant._load_json_lenient(raw)
            return ChatAssistant._spec_link(spec, name_hint) or match.group(0)

        if "```" in text:
            return ChatAssistant._RE_ANY_FENCE.sub(_fenced, text)

        # Sem nenhuma cerca: procura um objeto JSON solto no texto.
        for start in ChatAssistant._RE_BARE_JSON_START.finditer(text):
            begin = text.index("{", start.start())
            parsed = ChatAssistant._load_json_lenient(text[begin:], with_end=True)
            if parsed is None:
                continue
            spec, length = parsed
            link = ChatAssistant._spec_link(spec, name_hint)
            if link:
                return text[:begin] + link + text[begin + length:]
        return text

    _RE_TRAILING_COMMA = re.compile(r",(\s*[\]}])")

    @staticmethod
    def _load_json_lenient(raw: str, with_end: bool = False) -> Any:
        """``json.loads`` tolerante aos deslizes mais comuns de LLM:

        * quebra de linha ou tab literal dentro de string (``strict=False``);
        * texto depois do objeto (comentário, frase) — ignorado;
        * vírgula sobrando antes de ``]`` ou ``}``.

        Devolve None se nada disso bastar. Com ``with_end=True`` devolve
        ``(objeto, tamanho_consumido)`` — só na tentativa sem correções,
        porque a correção de vírgulas muda as posições do texto.
        """
        decoder = json.JSONDecoder(strict=False)
        text = raw.lstrip("\ufeff").strip()
        offset = len(raw) - len(raw.lstrip("\ufeff").lstrip())
        candidates = [text]
        if not with_end:
            fixed = ChatAssistant._RE_TRAILING_COMMA.sub(r"\1", text)
            if fixed != text:
                candidates.append(fixed)
        for candidate in candidates:
            try:
                obj, end = decoder.raw_decode(candidate)
            except ValueError:
                continue
            return (obj, offset + end) if with_end else obj
        return None

    # ------------------------------------------------------------------ #
    # Leitores específicos                                                 #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _read_pdf(path: str) -> str:
        if not PDF_AVAILABLE.load():
            raise RuntimeError(_("Instale python3-pypdf para ler PDFs."))
        try:
            reader = PdfReader(path)
            parts = [p.extract_text() for p in reader.pages if p.extract_text()]
            text = "\n".join(parts)
        except Exception as exc:
            raise RuntimeError(_("Erro ao ler PDF: {error}").format(error=exc)) from exc
        if not text.strip():
            raise RuntimeError(
                _("Não foi possível extrair texto do PDF "
                  "(pode ser imagem ou estar vazio).")
            )
        return text

    @staticmethod
    def _read_odt(path: str) -> str:
        if not ODT_AVAILABLE.load():
            raise RuntimeError(_("Instale python3-odfpy para ler ODT."))
        try:
            doc = odf_load(path)
            paragraphs = doc.getElementsByType(P)
            lines = []
            for para in paragraphs:
                text = "".join(
                    node.data
                    for node in para.childNodes
                    if node.nodeType == node.TEXT_NODE
                )
                lines.append(text)
            return "\n".join(lines)
        except Exception as exc:
            raise RuntimeError(_("Erro ao ler ODT: {error}").format(error=exc)) from exc

    @staticmethod
    def _read_ods(path: str) -> str:
        if not ODT_AVAILABLE.load():
            raise RuntimeError(_("Instale python3-odfpy para ler arquivos ODS."))
        try:
            from odf.table import Table, TableRow, TableCell
            doc = odf_load(path)
            lines = []
            for table in doc.getElementsByType(Table):
                for row in table.getElementsByType(TableRow):
                    cells = []
                    for cell in row.getElementsByType(TableCell):
                        text = "".join(
                            node.data
                            for node in cell.childNodes
                            if node.nodeType == node.TEXT_NODE
                        )
                        cells.append(text)
                    lines.append("\t".join(cells))
            return "\n".join(lines)
        except Exception as exc:
            raise RuntimeError(_("Erro ao ler ODS: {error}").format(error=exc)) from exc

    @staticmethod
    def _read_odp(path: str) -> str:
        """Lê uma apresentação .odp como texto, slide por slide, com as
        notas do apresentador separadas. É o que permite anexar uma
        apresentação e pedir "melhora esses slides": o modelo lê o texto e
        devolve um bloco ```odp novo."""
        if not ODT_AVAILABLE.load():
            raise RuntimeError(_("Instale python3-odfpy para ler arquivos ODP."))
        try:
            from odf import teletype
            from odf.draw import Page
            from odf.presentation import Notes
            doc = odf_load(path)
            blocks = []
            for number, page in enumerate(doc.getElementsByType(Page), start=1):
                note_paragraphs = set()
                notes = []
                for note in page.getElementsByType(Notes):
                    for para in note.getElementsByType(P):
                        note_paragraphs.add(id(para))
                        line = teletype.extractText(para).strip()
                        if line:
                            notes.append(line)
                lines = [
                    teletype.extractText(para).strip()
                    for para in page.getElementsByType(P)
                    if id(para) not in note_paragraphs
                ]
                lines = [line for line in lines if line]
                block = f"# Slide {number}\n" + "\n".join(lines)
                if notes:
                    block += "\n[Notas] " + " ".join(notes)
                blocks.append(block)
        except Exception as exc:
            raise RuntimeError(_("Erro ao ler ODP: {error}").format(error=exc)) from exc
        if not blocks:
            raise RuntimeError(_("A apresentação está vazia."))
        return "\n\n".join(blocks)

    @staticmethod
    def _read_xlsx(path: str) -> str:
        """Lê uma planilha .xlsx como texto tabulado, uma linha por linha da
        planilha. ``data_only=True`` traz o resultado das fórmulas em vez da
        fórmula em si — é o que interessa ao modelo."""
        if not XLSX_AVAILABLE.load():
            raise RuntimeError(_("Instale python3-openpyxl para ler arquivos XLSX."))
        try:
            workbook = load_workbook(path, data_only=True, read_only=True)
            blocks = []
            for sheet in workbook.worksheets:
                lines = []
                for row in sheet.iter_rows(values_only=True):
                    if row is None:
                        continue
                    cells = ["" if value is None else str(value) for value in row]
                    if any(cell.strip() for cell in cells):
                        lines.append("\t".join(cells))
                if lines:
                    blocks.append(f"# {sheet.title}\n" + "\n".join(lines))
            workbook.close()
        except Exception as exc:
            raise RuntimeError(_("Erro ao ler XLSX: {error}").format(error=exc)) from exc
        if not blocks:
            raise RuntimeError(_("A planilha está vazia."))
        return "\n\n".join(blocks)
