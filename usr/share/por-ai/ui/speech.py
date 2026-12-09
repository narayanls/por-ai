"""
Leitura em voz alta das respostas (TTS) — a cola entre a interface, o
cliente de TTS (core/tts.py) e o reprodutor (ui/audio_player.py).

Fluxo de uma leitura:

1. O botão "Ouvir" da bolha chama ``toggle(row)``.
2. O texto é limpo (``speakable_text``) e dividido em pedaços
   (``split_text``); o 1º é curto para o som começar logo.
3. Uma thread gera os pedaços em ordem — do cache, quando já existem — e
   cada arquivo pronto entra na fila do reprodutor pela thread principal.
4. Ao fim da fila o botão volta ao normal. Clicar de novo, em qualquer
   momento, interrompe tudo (inclusive o download em andamento).

Só uma leitura existe por vez: começar outra cancela a anterior.

Quem recebe o estado ("dono") é qualquer objeto com
``set_speak_state(estado)``, onde estado é "idle", "loading" ou "playing" —
a bolha (``MessageRow``) ou o botão "Testar voz" das Preferências.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, List, Optional

from gi.repository import GLib

from core import tts
from core.config import Config
from core.i18n import _, resolve_language
from core.openrouter import OpenRouterError
from ui.audio_player import AudioPlayer

logger = logging.getLogger(__name__)

ModelsCallback = Callable[[List[tts.SpeechModel], Optional[str]], None]


class SpeechController:
    _MODELS_TTL = 3600.0

    def __init__(
        self,
        config: Config,
        on_error: Optional[Callable[[str], None]] = None,
        on_setup_needed: Optional[Callable[[], None]] = None,
    ) -> None:
        self.config = config
        self._on_error = on_error
        self._on_setup_needed = on_setup_needed
        self._player = AudioPlayer(
            on_started=self._on_player_started,
            on_drained=self._on_player_drained,
            on_error=self._report_error,
        )
        self._cache = tts.SpeechCache(
            os.path.join(GLib.get_user_cache_dir(), "por-ai", "tts")
        )
        self._language = resolve_language()

        # Leitura atual.
        self._job = 0
        self._cancel: Optional[threading.Event] = None
        self._owner: Any = None

        # Catálogo de modelos de voz (memória; recarregado a cada hora).
        self._models: List[tts.SpeechModel] = []
        self._models_at = 0.0
        self._models_lock = threading.Lock()
        self._models_waiters: List[ModelsCallback] = []
        self._models_loading = False

    # ------------------------------------------------------------------ #
    # Estado                                                               #
    # ------------------------------------------------------------------ #

    def is_available(self) -> bool:
        """Mostrar o botão "Ouvir"? Precisa da chave do OpenRouter, da
        preferência ligada e de algum jeito de tocar áudio."""
        return (
            self.config.has_openrouter_key
            and self.config.tts_show_button
            and self._player.available
        )

    def is_configured(self) -> bool:
        return bool(self.config.tts_model)

    def is_speaking(self, owner: Any = None) -> bool:
        if self._cancel is None:
            return False
        return owner is None or owner is self._owner

    # ------------------------------------------------------------------ #
    # Leitura                                                              #
    # ------------------------------------------------------------------ #

    def toggle(self, owner: Any, text: str) -> None:
        """Liga/desliga a leitura de ``text`` (botão "Ouvir" da bolha)."""
        if self.is_speaking(owner):
            self.stop()
            return
        if not self.is_configured():
            if self._on_setup_needed:
                self._on_setup_needed()
            return
        self.speak_text(text, owner=owner)

    def speak_text(
        self,
        text: str,
        owner: Any = None,
        model: Optional[str] = None,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        api_key: Optional[str] = None,
    ) -> None:
        """Lê ``text``. Os parâmetros opcionais substituem a configuração
        (usado pelo "Testar voz", antes de as Preferências serem salvas)."""
        self.stop()
        model = (model if model is not None else self.config.tts_model).strip()
        if not model:
            self._report_error(_("Escolha um modelo de voz em Preferências ▸ Voz."))
            return
        if not self._player.available:
            self._report_error(
                _("Nenhum reprodutor de áudio encontrado. Instale o GStreamer "
                  "(gstreamer1.0-plugins-good) ou o mpv.")
            )
            return
        spoken = tts.speakable_text(text)
        chunks = tts.split_text(spoken)
        if not chunks:
            self._report_error(_("Não há texto para ler nesta resposta."))
            return

        self._job += 1
        job = self._job
        cancel = threading.Event()
        self._cancel = cancel
        self._owner = owner
        self._set_owner_state("loading")
        self._player.start_session()

        settings = {
            "model": model,
            "voice": self.config.tts_voice if voice is None else voice,
            "speed": self.config.tts_speed if speed is None else speed,
            "api_key": (api_key if api_key is not None else self.config.api_key).strip(),
            "can_play_mp3": self._player.can_play_mp3,
        }
        threading.Thread(
            target=self._worker, args=(job, cancel, chunks, settings),
            name="por-ai-tts", daemon=True,
        ).start()

    def stop(self) -> None:
        if self._cancel is not None:
            self._cancel.set()
        self._cancel = None
        self._job += 1
        self._player.stop()
        owner, self._owner = self._owner, None
        if owner is not None:
            self._call_owner(owner, "idle")

    def shutdown(self) -> None:
        self.stop()
        self._player.shutdown()

    # ------------------------------------------------------------------ #
    # Thread de geração                                                    #
    # ------------------------------------------------------------------ #

    def _client(self, api_key: str) -> tts.TTSClient:
        return tts.TTSClient(
            api_key,
            site_url=self.config.site_url,
            site_name=self.config.site_name,
            timeout=120,
        )

    def _worker(self, job: int, cancel: threading.Event, chunks: List[str], settings: dict) -> None:
        if not settings["api_key"]:
            GLib.idle_add(self._job_failed, job,
                          _("A leitura em voz alta usa o OpenRouter: configure a chave "
                            "do OpenRouter em Preferências."))
            return
        client = self._client(settings["api_key"])
        info = self._model_info_blocking(settings["model"], client)
        if info is not None:
            fmt = info.best_format(settings["can_play_mp3"])
            voice = info.pick_voice(settings["voice"], self._language)
            speed = info.clamp_speed(float(settings["speed"] or 1.0))
        else:
            # Catálogo indisponível: tenta com o que foi configurado.
            fmt = "mp3" if settings["can_play_mp3"] else "wav"
            voice = (settings["voice"] or "").strip() or None
            speed = None

        produced = 0
        for chunk in chunks:
            if cancel.is_set():
                return
            key = tts.SpeechCache.key(settings["model"], voice, speed, fmt, chunk)
            path = self._cache.lookup(key)
            if path is None:
                try:
                    audio = client.synthesize(
                        settings["model"], chunk, voice=voice, fmt=fmt,
                        speed=speed, cancel=cancel,
                    )
                except OpenRouterError as exc:
                    GLib.idle_add(self._job_failed, job, str(exc), produced > 0)
                    return
                except Exception as exc:  # pylint: disable=broad-except
                    logger.exception("Falha inesperada no TTS")
                    GLib.idle_add(self._job_failed, job, str(exc), produced > 0)
                    return
                if audio is None:  # cancelado no meio do download
                    return
                try:
                    path = self._cache.store(key, audio)
                except OSError as exc:
                    GLib.idle_add(self._job_failed, job,
                                  _("Não foi possível gravar o áudio: {error}").format(error=exc),
                                  produced > 0)
                    return
            produced += 1
            GLib.idle_add(self._chunk_ready, job, path)
        GLib.idle_add(self._job_input_done, job)
        self._cache.prune()

    # Callbacks na thread principal ---------------------------------------

    def _chunk_ready(self, job: int, path: str) -> bool:
        if job == self._job:
            self._player.enqueue(path)
        return False

    def _job_input_done(self, job: int) -> bool:
        if job == self._job:
            self._player.finish_input()
        return False

    def _job_failed(self, job: int, message: str, partial: bool = False) -> bool:
        if job != self._job:
            return False
        self._report_error(message)
        if partial:
            # O que já foi gerado continua tocando até o fim.
            self._player.finish_input()
        else:
            self.stop()
        return False

    def _on_player_started(self) -> None:
        self._set_owner_state("playing")

    def _on_player_drained(self) -> None:
        self._cancel = None
        owner, self._owner = self._owner, None
        if owner is not None:
            self._call_owner(owner, "idle")

    def _set_owner_state(self, state: str) -> None:
        if self._owner is not None:
            self._call_owner(self._owner, state)

    @staticmethod
    def _call_owner(owner: Any, state: str) -> None:
        setter = getattr(owner, "set_speak_state", None)
        if setter is None:
            return
        try:
            setter(state)
        except Exception:  # pylint: disable=broad-except
            # Dono destruído (bolha removida, Preferências fechadas).
            logger.debug("Dono da leitura não aceitou o estado %s", state, exc_info=True)

    def _report_error(self, message: str) -> None:
        logger.warning("TTS: %s", message)
        if self._on_error:
            self._on_error(message)

    # ------------------------------------------------------------------ #
    # Catálogo de modelos de voz                                           #
    # ------------------------------------------------------------------ #

    def cached_models(self) -> List[tts.SpeechModel]:
        with self._models_lock:
            return list(self._models)

    def model_info(self, model_id: str) -> Optional[tts.SpeechModel]:
        for model in self.cached_models():
            if model.id == model_id:
                return model
        return None

    def _model_info_blocking(self, model_id: str, client: tts.TTSClient) -> Optional[tts.SpeechModel]:
        """Na thread de geração: usa o catálogo em memória ou baixa agora."""
        with self._models_lock:
            fresh = self._models and time.time() - self._models_at < self._MODELS_TTL
        if not fresh:
            try:
                models = client.list_speech_models(timeout=15)
            except OpenRouterError as exc:
                logger.info("Catálogo de vozes indisponível: %s", exc)
                models = []
            if models:
                with self._models_lock:
                    self._models, self._models_at = models, time.time()
        return self.model_info(model_id)

    def load_models(self, callback: ModelsCallback, force: bool = False, api_key: str = "") -> None:
        """Entrega o catálogo a ``callback(modelos, erro)`` na thread
        principal — na hora, se já estiver em memória."""
        with self._models_lock:
            fresh = self._models and time.time() - self._models_at < self._MODELS_TTL
            models = list(self._models)
        if fresh and not force:
            GLib.idle_add(lambda: callback(models, None) and False)
            return
        self._models_waiters.append(callback)
        if self._models_loading:
            return
        self._models_loading = True
        key = (api_key or self.config.api_key).strip()

        def work() -> None:
            error: Optional[str] = None
            try:
                result = self._client(key).list_speech_models()
                with self._models_lock:
                    self._models, self._models_at = result, time.time()
            except OpenRouterError as exc:
                error = str(exc)
                result = self.cached_models()
            GLib.idle_add(self._deliver_models, result, error)

        threading.Thread(target=work, name="por-ai-tts-models", daemon=True).start()

    def _deliver_models(self, models: List[tts.SpeechModel], error: Optional[str]) -> bool:
        self._models_loading = False
        waiters, self._models_waiters = self._models_waiters, []
        for callback in waiters:
            try:
                callback(models, error)
            except Exception:  # pylint: disable=broad-except
                logger.debug("Callback do catálogo de vozes falhou", exc_info=True)
        return False
