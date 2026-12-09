"""
Reprodução de áudio do POR.ai (usada pela leitura em voz alta, ui/speech.py).

Toca uma FILA de arquivos (.mp3/.wav), um depois do outro: a resposta é
gerada em pedaços e cada pedaço entra na fila assim que fica pronto, então a
leitura começa antes de o áudio inteiro existir.

Backends, do preferido ao último recurso:

1. **GStreamer** (``gi.repository.Gst``, ``playbin``) — está no runtime GNOME
   do Flatpak e em praticamente todo desktop Linux. Toca mp3 com o plugin
   mpg123 (gst-plugins-good).
2. **Gtk.MediaFile** — a reprodução embutida do GTK 4. Também usa GStreamer
   por baixo, mas serve quando só faltam os bindings Python do Gst
   (gir1.2-gstreamer-1.0 no Debian/Ubuntu).
3. **Programa externo** — mpv, ffplay, mpg123, pw-play, paplay ou aplay,
   o primeiro que existir no PATH. Os três últimos só tocam wav com
   segurança, então ``can_play_mp3`` avisa o TTS para pedir wav/pcm.

Tudo aqui roda na thread principal (GLib); ninguém precisa de locks.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from collections import deque
from typing import Callable, Deque, List, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from core.i18n import _

logger = logging.getLogger(__name__)

try:
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    Gst.init(None)
    _GST_OK = Gst.ElementFactory.find("playbin") is not None
except (ImportError, ValueError, GLib.Error):  # pragma: no cover - depende do sistema
    Gst = None
    _GST_OK = False

# (comando, toca mp3?) — na ordem de preferência.
_EXTERNAL_PLAYERS = (
    (["mpv", "--no-video", "--really-quiet", "--no-terminal"], True),
    (["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"], True),
    (["mpg123", "-q"], True),
    (["pw-play"], False),
    (["paplay"], False),
    (["aplay", "-q"], False),
)


class AudioPlayer:
    """Fila de reprodução com início/fim notificados.

    ``on_started()``  — o 1º arquivo da fila começou a tocar;
    ``on_drained()``  — a fila esvaziou depois de ``finish_input()``;
    ``on_error(msg)`` — um arquivo não pôde ser tocado (a fila segue).
    """

    def __init__(
        self,
        on_started: Optional[Callable[[], None]] = None,
        on_drained: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._on_started = on_started
        self._on_drained = on_drained
        self._on_error = on_error
        self._queue: Deque[str] = deque()
        self._current_path: Optional[str] = None
        self._playing = False
        self._started = False
        self._input_done = False

        self._external_cmd: Optional[List[str]] = None
        self._external_mp3 = False
        for cmd, mp3 in _EXTERNAL_PLAYERS:
            if shutil.which(cmd[0]):
                self._external_cmd, self._external_mp3 = cmd, mp3
                break

        self._backend = "gst" if _GST_OK else ("gtk" if hasattr(Gtk, "MediaFile") else "external")
        self._pipeline = None
        self._bus_watch = 0
        self._media: Optional[Gtk.MediaFile] = None
        self._media_handlers: List[int] = []
        self._process: Optional[subprocess.Popen] = None
        self._poll_id = 0
        logger.info("Áudio: backend %s (externo: %s)", self._backend,
                    self._external_cmd[0] if self._external_cmd else "nenhum")

    # ------------------------------------------------------------------ #
    # Propriedades                                                         #
    # ------------------------------------------------------------------ #

    @property
    def available(self) -> bool:
        return self._backend in ("gst", "gtk") or self._external_cmd is not None

    @property
    def can_play_mp3(self) -> bool:
        if self._backend in ("gst", "gtk"):
            return True
        return self._external_mp3

    @property
    def active(self) -> bool:
        return self._playing or bool(self._queue)

    # ------------------------------------------------------------------ #
    # Fila                                                                 #
    # ------------------------------------------------------------------ #

    def start_session(self) -> None:
        """Começa uma leitura nova (descarta o que estava tocando)."""
        self.stop()
        self._started = False
        self._input_done = False

    def enqueue(self, path: str) -> None:
        self._queue.append(path)
        if not self._playing:
            self._play_next()

    def finish_input(self) -> None:
        """Nada mais vai entrar na fila desta leitura."""
        self._input_done = True
        if not self._playing and not self._queue:
            self._emit_drained()

    def stop(self) -> None:
        self._queue.clear()
        self._input_done = False
        self._playing = False
        self._stop_current()

    def shutdown(self) -> None:
        self.stop()
        if self._pipeline is not None:
            self._pipeline.set_state(Gst.State.NULL)
            if self._bus_watch:
                bus = self._pipeline.get_bus()
                bus.remove_signal_watch()
                self._bus_watch = 0
            self._pipeline = None

    # ------------------------------------------------------------------ #
    # Internos                                                             #
    # ------------------------------------------------------------------ #

    def _play_next(self) -> None:
        if not self._queue:
            self._playing = False
            if self._input_done:
                self._emit_drained()
            return
        path = self._queue.popleft()
        self._current_path = path
        self._playing = True
        try:
            if self._backend == "gst":
                self._play_gst(path)
            elif self._backend == "gtk":
                self._play_gtk(path)
            else:
                self._play_external(path)
        except Exception as exc:  # pylint: disable=broad-except
            self._fail(str(exc))
            return
        if not self._started:
            self._started = True
            if self._on_started:
                self._on_started()

    def _track_finished(self) -> bool:
        self._stop_current()
        self._play_next()
        return False

    def _fail(self, message: str) -> None:
        logger.warning("Falha ao tocar áudio (%s): %s", self._backend, message)
        if self._backend == "gtk":
            # Normalmente é o GTK sem módulo de mídia: passa para o programa
            # externo, a começar pelo próprio arquivo que falhou.
            self._backend = "external"
            if self._external_cmd and self._current_path:
                self._queue.appendleft(self._current_path)
                GLib.idle_add(self._track_finished)
                return
        if self._on_error:
            self._on_error(_("Não foi possível tocar o áudio: {error}").format(error=message))
        if not self.available:
            # Sem nenhum jeito de tocar: não adianta tentar o resto da fila.
            self._queue.clear()
        GLib.idle_add(self._track_finished)

    def _emit_drained(self) -> None:
        self._input_done = False
        if self._on_drained:
            self._on_drained()

    def _stop_current(self) -> None:
        if self._pipeline is not None:
            self._pipeline.set_state(Gst.State.NULL)
        if self._media is not None:
            for handler in self._media_handlers:
                self._media.disconnect(handler)
            self._media_handlers = []
            self._media.pause()
            self._media = None
        if self._poll_id:
            GLib.source_remove(self._poll_id)
            self._poll_id = 0
        if self._process is not None:
            if self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self._process.kill()
            self._process = None

    # GStreamer -----------------------------------------------------------

    def _play_gst(self, path: str) -> None:
        if self._pipeline is None:
            self._pipeline = Gst.ElementFactory.make("playbin", "por-ai-tts")
            # Só áudio: sem janela de vídeo nem legendas.
            fakevideo = Gst.ElementFactory.make("fakesink", None)
            if fakevideo is not None:
                self._pipeline.set_property("video-sink", fakevideo)
            bus = self._pipeline.get_bus()
            bus.add_signal_watch()
            self._bus_watch = bus.connect("message", self._on_gst_message)
        self._pipeline.set_state(Gst.State.NULL)
        self._pipeline.set_property("uri", Gst.filename_to_uri(os.path.abspath(path)))
        if self._pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError(_("o GStreamer recusou o arquivo"))

    def _on_gst_message(self, _bus, message) -> None:
        if not self._playing:
            return
        if message.type == Gst.MessageType.EOS:
            GLib.idle_add(self._track_finished)
        elif message.type == Gst.MessageType.ERROR:
            error, _debug = message.parse_error()
            self._pipeline.set_state(Gst.State.NULL)
            self._fail(error.message if error else "GStreamer")

    # Gtk.MediaFile -------------------------------------------------------

    def _play_gtk(self, path: str) -> None:
        media = Gtk.MediaFile.new_for_filename(path)
        self._media = media
        self._media_handlers = [
            media.connect("notify::ended", self._on_media_ended),
            media.connect("notify::error", self._on_media_error),
        ]
        # Sem módulo de mídia, o GTK devolve um GtkNoMediaFile que já nasce
        # com erro — o notify::error disparou antes de ser conectado.
        error = media.get_error()
        if error is not None:
            raise RuntimeError(error.message)
        media.play()

    def _on_media_ended(self, media, _pspec) -> None:
        if media is self._media and media.get_ended():
            GLib.idle_add(self._track_finished)

    def _on_media_error(self, media, _pspec) -> None:
        if media is not self._media:
            return
        error = media.get_error()
        if error is not None:
            self._fail(error.message)

    # Programa externo ----------------------------------------------------

    def _play_external(self, path: str) -> None:
        if not self._external_cmd:
            raise RuntimeError(
                _("nenhum reprodutor encontrado (instale GStreamer ou mpv)")
            )
        self._process = subprocess.Popen(
            self._external_cmd + [path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._poll_id = GLib.timeout_add(150, self._poll_external)

    def _poll_external(self) -> bool:
        if self._process is None:
            self._poll_id = 0
            return False
        code = self._process.poll()
        if code is None:
            return True
        self._poll_id = 0
        self._process = None
        if code != 0:
            logger.warning("%s terminou com código %s", self._external_cmd[0], code)
        GLib.idle_add(self._track_finished)
        return False
