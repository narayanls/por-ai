"""
Texto para fala (TTS) do POR.ai.

Usa o endpoint dedicado do OpenRouter, ``POST /api/v1/audio/speech``
(compatível com a Audio Speech API da OpenAI): manda texto, recebe os bytes
do áudio. Os modelos de voz (ElevenLabs, Gemini TTS, Voxtral, MAI-Voice,
Qwen TTS...) são independentes do modelo de chat — por isso a leitura em voz
alta funciona para qualquer resposta, inclusive as dos modelos da Maritaca,
desde que haja chave do OpenRouter.

O catálogo ``GET /api/v1/audio/speech/models`` diz, para cada modelo, o que
ele aceita em ``output_modalities[].supported_parameters``:

* ``voice``: ``{"type": "enum", "values": [...]}`` ou ``{"type": "unknown"}``
  (modelos "guiados por descrição", sem lista fixa de vozes);
* ``response_format``: subconjunto de ``mp3``, ``wav`` e ``pcm``;
* ``speed``: ``{"type": "range", "min": ..., "max": ...}`` quando ajustável;
* ``instructions``: presente quando o modelo aceita instruções de entonação.

Este módulo não depende de GTK: só ``requests`` e a biblioteca padrão. A
reprodução fica em ``ui/audio_player.py`` e a orquestração (fila, cache,
botões) em ``ui/speech.py``.

Custos: TTS é cobrado por caractere de entrada. Por isso o texto é limpo
antes (blocos de código, URLs e marcação de Markdown não são lidos) e o
áudio fica em cache — ouvir a mesma resposta de novo não gera cobrança.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.lazy import requests

from core.i18n import _
from core.openrouter import OpenRouterClient, OpenRouterError

logger = logging.getLogger(__name__)

SPEECH_PATH = "/audio/speech"
SPEECH_MODELS_PATH = "/audio/speech/models"

# Formatos que o endpoint aceita, na ordem de preferência. mp3 é menor (o
# cache cresce bem menos); wav e pcm são a saída para quem não tem
# decodificador de mp3 (ou para os modelos que só geram esses).
_FORMAT_PREFERENCE = ("mp3", "wav", "pcm")
_FORMAT_EXTENSION = {"mp3": ".mp3", "wav": ".wav", "pcm": ".wav"}  # pcm vira wav

# Taxa de amostragem do PCM cru quando a resposta não informa. A maioria dos
# provedores gera 24 kHz mono 16 bits; a documentação cita 44,1 kHz para a
# HeyGen. Só importa para modelos que não oferecem mp3 nem wav.
_PCM_DEFAULT_RATE = 24000
_PCM_RATE_BY_PREFIX = {"heygen/": 44100}

# Tamanho dos pedaços enviados ao TTS. Alguns modelos limitam a entrada
# (Seed Audio: 3.000 caracteres e 120 s de áudio por pedido), e pedaços
# menores deixam a leitura começar antes: o 1º pedaço é curto de propósito,
# para o som sair em poucos segundos enquanto o resto é gerado.
CHUNK_CHARS = 1400
FIRST_CHUNK_CHARS = 280


class TTSError(OpenRouterError):
    """Falha ao gerar a fala (mesma semântica de ``retryable``)."""


# ── Catálogo ─────────────────────────────────────────────────────────────────

@dataclass
class SpeechModel:
    id: str
    name: str = ""
    description: str = ""
    voices: List[str] = field(default_factory=list)
    formats: List[str] = field(default_factory=list)
    speed_min: Optional[float] = None
    speed_max: Optional[float] = None
    instructions: bool = False
    languages: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.name or self.id

    @property
    def has_voice_list(self) -> bool:
        return bool(self.voices)

    @property
    def has_speed(self) -> bool:
        return self.speed_min is not None and self.speed_max is not None

    def clamp_speed(self, speed: float) -> Optional[float]:
        """Velocidade a enviar, ou None para não mandar o parâmetro (1.0 ou
        modelo sem faixa publicada — mandar assim mesmo pode dar HTTP 400)."""
        if not self.has_speed or abs(speed - 1.0) < 0.01:
            return None
        return round(min(max(speed, self.speed_min), self.speed_max), 2)

    def best_format(self, can_play_mp3: bool = True) -> str:
        offered = [f for f in _FORMAT_PREFERENCE if f in self.formats] or ["mp3"]
        if not can_play_mp3:
            offered = [f for f in offered if f != "mp3"] or offered
        return offered[0]

    def pick_voice(self, wanted: str, language: str = "") -> Optional[str]:
        """Voz a usar: a escolhida, se o modelo a oferece (ou se ele não tem
        lista fixa); senão a primeira voz do idioma da interface; senão a
        primeira da lista. None = não mandar ``voice`` (padrão do modelo)."""
        wanted = (wanted or "").strip()
        if not self.voices:
            return wanted or None
        if wanted in self.voices:
            return wanted
        ordered = sort_voices(self.voices, language)
        return ordered[0] if ordered else None


def _language_patterns(language: str) -> Tuple[str, ...]:
    language = (language or "").lower()
    if language.startswith("pt"):
        return ("pt-br", "pt_br", "ptbr", "brazil", "brasil", "pt-", "pt_", "portug")
    if language.startswith("es"):
        return ("es-", "es_", "spanish", "españ", "espan")
    if language.startswith("en"):
        return ("en-us", "en_us", "en-", "en_", "english")
    return ()


def sort_voices(voices: Iterable[str], language: str = "") -> List[str]:
    """Vozes do idioma da interface primeiro (pela convenção de nomes dos
    provedores: ``pt-BR-Francisca``, ``pt_br_...``), resto na ordem original."""
    voices = list(voices)
    patterns = _language_patterns(language)
    if not patterns:
        return voices

    def rank(voice: str) -> int:
        lowered = voice.lower()
        for index, pattern in enumerate(patterns):
            if lowered.startswith(pattern) or f":{pattern}" in lowered or f"_{pattern}" in lowered:
                return index
        return len(patterns)

    return sorted(voices, key=rank)  # sorted é estável: empate mantém a ordem


def _enum_values(spec: Any) -> List[str]:
    if isinstance(spec, dict) and spec.get("type") == "enum":
        values = spec.get("values")
        if isinstance(values, list):
            return [str(v) for v in values if isinstance(v, (str, int)) and str(v).strip()]
    return []


def parse_speech_model(entry: Any) -> Optional[SpeechModel]:
    """Converte um item de ``/audio/speech/models`` (ou de
    ``/models?output_modalities=speech``). Tolerante a campos ausentes."""
    if not isinstance(entry, dict):
        return None
    model_id = entry.get("id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None

    params: Dict[str, Any] = {}
    for modality in entry.get("output_modalities") or []:
        if isinstance(modality, dict) and modality.get("type") == "speech":
            supported = modality.get("supported_parameters")
            if isinstance(supported, dict):
                params = supported
            break

    speed = params.get("speed") if isinstance(params.get("speed"), dict) else {}
    speed_min = speed_max = None
    if speed.get("type") == "range":
        try:
            speed_min, speed_max = float(speed["min"]), float(speed["max"])
            if speed_min > speed_max:
                speed_min, speed_max = speed_max, speed_min
        except (KeyError, TypeError, ValueError):
            speed_min = speed_max = None

    languages = entry.get("languages")
    return SpeechModel(
        id=model_id.strip(),
        name=str(entry.get("name") or "").strip(),
        description=str(entry.get("description") or "").strip(),
        voices=_enum_values(params.get("voice")),
        formats=[f for f in _enum_values(params.get("response_format")) if f in _FORMAT_PREFERENCE],
        speed_min=speed_min,
        speed_max=speed_max,
        instructions="instructions" in params,
        languages=[str(lang) for lang in languages] if isinstance(languages, list) else [],
    )


# ── Preparo do texto ─────────────────────────────────────────────────────────

_RE_FENCE = re.compile(r"```[^\n]*\n.*?(?:```|\Z)", re.DOTALL)
_RE_REASONING_LINE = re.compile(r"^_?💭[^\n]*_?$", re.MULTILINE)
_RE_MD_LINK = re.compile(r"!?\[([^\]\n]*)\]\([^)\s]+\)")
_RE_BARE_URL = re.compile(r"(?:https?|file)://\S*[^\s.,;:!?)\]]")
_RE_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_RE_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+", re.MULTILINE)
_RE_BLOCKQUOTE = re.compile(r"^[ \t]*>[ \t]?", re.MULTILINE)
_RE_LIST_BULLET = re.compile(r"^[ \t]*[-*+•][ \t]+", re.MULTILINE)
_RE_HR = re.compile(r"^[ \t]*([-*_])(?:[ \t]*\1){2,}[ \t]*$", re.MULTILINE)
_RE_TABLE_SEPARATOR = re.compile(r"^[ \t]*\|?[ \t:]*-{2,}[-| \t:]*$", re.MULTILINE)
_RE_EMPHASIS = re.compile(r"(\*\*|__|~~)(.+?)\1|(?<![\w*])\*(?!\s)([^*\n]+?)\*(?![\w*])|(?<![\w_])_(?!\s)([^_\n]+?)_(?![\w_])")
_RE_HTML_TAG = re.compile(r"</?[a-zA-Z][^>\n]*>")
# Emoji e pictogramas: a maioria dos motores lê o nome ("rosto sorrindo"),
# o que só atrapalha numa resposta lida em voz alta.
_RE_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF"
    "\u2300-\u23FF\u2B00-\u2BFF\uFE0F\u200D\u20E3]+"
)
_RE_SPACES = re.compile("[ \t\u00a0]+")
_RE_MANY_NEWLINES = re.compile(r"\n{3,}")
_RE_SPACE_BEFORE_PUNCT = re.compile(r"[ \t]+([.,;:!?])")


def speakable_text(markdown: str) -> str:
    """Transforma a resposta (Markdown) em texto para ser falado.

    Blocos de código viram um aviso curto — ler código em voz alta é inútil
    e caro. Links ficam só com o texto; URLs soltas somem. Tabelas viram
    frases com vírgulas.
    """
    if not markdown:
        return ""
    text = markdown.replace("\r\n", "\n")
    code_note = " " + _("(trecho de código omitido)") + " "
    text = _RE_FENCE.sub(lambda _m: f"\n{code_note}\n", text)
    text = _RE_REASONING_LINE.sub("", text)
    text = _RE_MD_LINK.sub(lambda m: m.group(1), text)
    text = _RE_BARE_URL.sub("", text)
    text = _RE_INLINE_CODE.sub(lambda m: m.group(1), text)
    text = _RE_HR.sub("", text)
    text = _RE_TABLE_SEPARATOR.sub("", text)
    text = _RE_HEADING.sub("", text)
    text = _RE_BLOCKQUOTE.sub("", text)
    text = _RE_LIST_BULLET.sub("", text)
    for _round in range(2):  # **_aninhado_**
        text = _RE_EMPHASIS.sub(lambda m: m.group(2) or m.group(3) or m.group(4) or "", text)
    text = _RE_HTML_TAG.sub("", text)
    text = _RE_EMOJI.sub("", text)

    lines: List[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("|") or stripped.count("|") >= 2:
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            stripped = ", ".join(c for c in cells if c)
            if stripped and stripped[-1] not in ".!?:;":
                stripped += "."
        stripped = _RE_SPACE_BEFORE_PUNCT.sub(r"\1", _RE_SPACES.sub(" ", stripped))
        # Títulos e itens de lista não têm ponto final; sem ele, a voz
        # emenda uma linha na outra sem pausa.
        if stripped and stripped[-1].isalnum():
            stripped += "."
        lines.append(stripped)
    text = "\n".join(lines)
    return _RE_MANY_NEWLINES.sub("\n\n", text).strip()


_RE_SENTENCE_END = re.compile(r"(?<=[.!?…:;])\s+")


def _hard_wrap(sentence: str, limit: int) -> List[str]:
    pieces: List[str] = []
    while len(sentence) > limit:
        cut = sentence.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = sentence.rfind(",", 0, limit) + 1 or limit
        pieces.append(sentence[:cut].strip())
        sentence = sentence[cut:].strip()
    if sentence:
        pieces.append(sentence)
    return pieces


def split_text(
    text: str,
    max_chars: int = CHUNK_CHARS,
    first_chars: int = FIRST_CHUNK_CHARS,
) -> List[str]:
    """Divide o texto em pedaços que terminam em fim de frase (ou de
    parágrafo), cada um com no máximo ``max_chars`` caracteres — o primeiro
    com no máximo ``first_chars``, para a leitura começar logo."""
    text = (text or "").strip()
    if not text:
        return []

    # Unidades = frases (frases longas demais são quebradas nos espaços).
    # O booleano marca a última frase de cada parágrafo, para preservar a
    # pausa entre parágrafos quando dois deles caem no mesmo pedaço.
    units: List[Tuple[str, bool]] = []
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = " ".join(paragraph.split())
        if not paragraph:
            continue
        pieces: List[str] = []
        for sentence in _RE_SENTENCE_END.split(paragraph):
            if sentence.strip():
                pieces.extend(_hard_wrap(sentence.strip(), max_chars))
        for index, piece in enumerate(pieces):
            units.append((piece, index == len(pieces) - 1))

    chunks: List[str] = []
    current = ""
    paragraph_break = False
    for unit, ends_paragraph in units:
        limit = first_chars if not chunks else max_chars
        joiner = "\n\n" if paragraph_break else " "
        candidate = f"{current}{joiner}{unit}" if current else unit
        if current and len(candidate) > limit:
            chunks.append(current)
            current = unit
        else:
            current = candidate
        paragraph_break = ends_paragraph
    if current:
        chunks.append(current)
    return chunks


# ── Áudio ────────────────────────────────────────────────────────────────────

def pcm_to_wav(data: bytes, rate: int = _PCM_DEFAULT_RATE, channels: int = 1, width: int = 2) -> bytes:
    """Embrulha PCM cru (16 bits little-endian) num WAV, que qualquer
    player toca sem precisar saber a taxa de amostragem."""
    if len(data) % (channels * width):
        data = data[: len(data) - len(data) % (channels * width)]
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(data)
    return buffer.getvalue()


def _pcm_rate(content_type: str, model: str) -> int:
    match = re.search(r"rate\s*=\s*(\d+)", content_type or "")
    if match:
        return int(match.group(1))
    for prefix, rate in _PCM_RATE_BY_PREFIX.items():
        if model.startswith(prefix):
            return rate
    return _PCM_DEFAULT_RATE


@dataclass
class SpeechAudio:
    data: bytes
    extension: str  # ".mp3" ou ".wav"
    generation_id: str = ""


class SpeechCache:
    """Áudios já gerados, um arquivo por pedaço de texto. A chave inclui
    modelo, voz e velocidade: mudar qualquer um gera áudio novo."""

    MAX_BYTES = 300 * 1024 * 1024

    def __init__(self, directory: str) -> None:
        self.directory = directory

    @staticmethod
    def key(model: str, voice: Optional[str], speed: Optional[float], fmt: str, text: str) -> str:
        raw = json.dumps([model, voice or "", speed or 1.0, fmt, text], ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]

    def path_for(self, key: str, extension: str) -> str:
        return os.path.join(self.directory, f"{key}{extension}")

    def lookup(self, key: str) -> Optional[str]:
        for extension in (".mp3", ".wav"):
            path = self.path_for(key, extension)
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                try:
                    os.utime(path)  # "usado agora": sobrevive à limpeza
                except OSError:
                    pass
                return path
        return None

    def store(self, key: str, audio: SpeechAudio) -> str:
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        path = self.path_for(key, audio.extension)
        tmp = f"{path}.part"
        with open(tmp, "wb") as handle:
            handle.write(audio.data)
        os.replace(tmp, path)
        return path

    def prune(self) -> None:
        """Apaga os áudios menos usados quando o cache passa do limite."""
        try:
            entries = [
                os.path.join(self.directory, name)
                for name in os.listdir(self.directory)
                if name.endswith((".mp3", ".wav", ".part"))
            ]
            stats = sorted(((os.stat(p), p) for p in entries), key=lambda item: item[0].st_mtime)
        except OSError:
            return
        total = sum(st.st_size for st, _p in stats)
        for st, path in stats:
            if total <= self.MAX_BYTES:
                break
            try:
                os.unlink(path)
                total -= st.st_size
            except OSError:
                pass


# ── Cliente ──────────────────────────────────────────────────────────────────

class TTSClient(OpenRouterClient):
    """Fala com os endpoints de TTS do OpenRouter. Reaproveita do cliente de
    chat os cabeçalhos (chave, X-Title) e o tratamento de erros HTTP."""

    _MAX_ATTEMPTS = 2

    def list_speech_models(self, timeout: float = 20) -> List[SpeechModel]:
        """Catálogo público de modelos de voz. Não exige chave."""
        url = f"{self.BASE_URL}{SPEECH_MODELS_PATH}"
        headers = self._headers() if self.api_key else {"Accept": "application/json"}
        try:
            response = requests.get(url, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            raise TTSError(
                _("Falha ao buscar os modelos de voz: {error}").format(error=exc),
                retryable=True,
            ) from exc
        response.encoding = "utf-8"
        self._raise_for_status(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise TTSError(_("{provider} retornou JSON inválido.").format(provider=self.PROVIDER_NAME)) from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        models = [m for m in (parse_speech_model(e) for e in (data or [])) if m]
        models.sort(key=lambda m: m.label.lower())
        return models

    def synthesize(
        self,
        model: str,
        text: str,
        voice: Optional[str] = None,
        fmt: str = "mp3",
        speed: Optional[float] = None,
        instructions: Optional[str] = None,
        cancel: Optional[threading.Event] = None,
    ) -> Optional[SpeechAudio]:
        """Gera a fala de ``text``. Devolve None se ``cancel`` for acionado
        no meio do download. Levanta ``TTSError``/``OpenRouterError``."""
        payload: Dict[str, Any] = {"model": model, "input": text, "response_format": fmt}
        if voice:
            payload["voice"] = voice
        if speed is not None:
            payload["speed"] = speed
        if instructions:
            payload["instructions"] = instructions

        last_error: Optional[Exception] = None
        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            if cancel is not None and cancel.is_set():
                return None
            try:
                return self._synthesize_once(model, payload, fmt, cancel)
            except OpenRouterError as exc:
                last_error = exc
                if not exc.retryable or attempt == self._MAX_ATTEMPTS:
                    raise
                time.sleep(1.5 * attempt)
        raise last_error or TTSError(_("Erro desconhecido."))

    def _synthesize_once(
        self,
        model: str,
        payload: Dict[str, Any],
        fmt: str,
        cancel: Optional[threading.Event],
    ) -> Optional[SpeechAudio]:
        url = f"{self.BASE_URL}{SPEECH_PATH}"
        try:
            response = requests.post(
                url, headers=self._headers(), json=payload,
                timeout=(15, self.timeout), stream=True,
            )
        except requests.Timeout as exc:
            raise TTSError(
                _("Tempo de espera esgotado ao gerar a fala: {error}").format(error=exc),
                retryable=True,
            ) from exc
        except requests.RequestException as exc:
            raise TTSError(
                _("Falha de conexão ao gerar a fala: {error}").format(error=exc),
                retryable=True,
            ) from exc

        with response:
            if response.status_code >= 400:
                response.encoding = "utf-8"
                self._raise_for_status(response)
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "json" in content_type or "event-stream" in content_type:
                # Não pedimos URL assinada nem SSE; se vier JSON, é erro.
                response.encoding = "utf-8"
                raise TTSError(
                    _("Resposta inesperada do TTS: {body}").format(body=(response.text or "")[:300])
                )
            chunks: List[bytes] = []
            try:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if cancel is not None and cancel.is_set():
                        return None
                    if chunk:
                        chunks.append(chunk)
            except requests.RequestException as exc:
                raise TTSError(
                    _("A conexão caiu durante o download do áudio: {error}").format(error=exc),
                    retryable=True,
                ) from exc
            data = b"".join(chunks)
            generation_id = response.headers.get("X-Generation-Id", "")

        if not data:
            raise TTSError(_("O modelo de voz devolveu um áudio vazio."), retryable=True)

        is_pcm = fmt == "pcm" or "pcm" in content_type or "l16" in content_type
        if is_pcm and not data.startswith(b"RIFF"):
            data = pcm_to_wav(data, _pcm_rate(content_type, model))
            return SpeechAudio(data, ".wav", generation_id)
        if data.startswith(b"RIFF") or "wav" in content_type:
            return SpeechAudio(data, ".wav", generation_id)
        return SpeechAudio(data, ".mp3", generation_id)
