"""
Armazenamento de conversas do POR.ai.

Cada conversa é um arquivo JSON em
``~/.local/share/por-ai/conversations/<id>.json`` (caminho XDG de dados).

Estrutura de uma conversa::

    {
      "id": "…",
      "title": "…",
      "created_at": 1719250000.0,
      "updated_at": 1719250500.0,
      "model": "openrouter/auto",
      "reasoning_effort": "auto",
      "token_saving": false,
      "messages": [
        {"role": "user", "content": "<enviado à API>", "display": "<mostrado>"},
        {"role": "assistant", "content": "…", "display": "…"}
      ]
    }

Para mensagens do usuário, ``content`` pode conter o texto dos arquivos
anexados, enquanto ``display`` mostra apenas o texto digitado + os nomes dos
anexos. Para o assistente, ``content`` e ``display`` são iguais.

``reasoning_effort`` é o esforço de raciocínio escolhido no botão 💭 para
aquela conversa (um dos valores de ``REASONING_EFFORT_CHOICES``). Conversas
antigas não têm o campo; nelas vale o padrão das conversas novas.

``token_saving`` liga a economia de tokens (botão 🪙) naquela conversa. Ausente
ou falso = histórico enviado completo.

Índice da barra lateral
-----------------------

A barra lateral só precisa de título e datas, mas para obtê-los era preciso
ler e decodificar o JSON INTEIRO de cada conversa — inclusive as que têm
megabytes de anexos e imagens. Com um histórico grande, isso pesava em toda
abertura do app. Por isso os metadados ficam também num índice em
``~/.cache/por-ai/conversations-index.json`` (pasta XDG de cache): na
abertura basta listar a pasta e conferir data/tamanho de cada arquivo; só as
conversas que mudaram desde a última vez são relidas. O índice é só um
atalho — pode ser apagado a qualquer momento e é refeito sozinho.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from gi.repository import GLib
from core.config import REASONING_EFFORT_CHOICES
from core.i18n import _

logger = logging.getLogger(__name__)


# Versão do formato do índice; trocar invalida índices antigos.
_INDEX_VERSION = 1
_INDEX_FILENAME = "conversations-index.json"
_META_KEYS = ("id", "title", "created_at", "updated_at", "model")


class ConversationStore:
    def __init__(self) -> None:
        self._dir = os.path.join(
            GLib.get_user_data_dir(), "por-ai", "conversations"
        )
        self._index_path = os.path.join(
            GLib.get_user_cache_dir(), "por-ai", _INDEX_FILENAME
        )
        # Metadados por arquivo: nome -> (mtime_ns, tamanho, meta). A barra
        # lateral é recarregada a cada mensagem salva, e reler (json.load)
        # TODAS as conversas a cada vez ficava lento quando algumas têm
        # megabytes (anexos, código gerado). Só o que mudou é relido. O
        # cache começa com o índice salvo no disco (ver docstring do módulo),
        # então isso vale também para a abertura do app.
        self._meta_cache: Dict[str, tuple] = self._load_index()
        # True quando o cache tem algo que o índice no disco ainda não tem.
        self._index_dirty = False
        try:
            os.makedirs(self._dir, exist_ok=True)
        except OSError as exc:
            logger.error("Falha ao criar pasta de conversas: %s", exc)

    # ------------------------------------------------------------------ #
    # Utilidades                                                           #
    # ------------------------------------------------------------------ #

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex

    def _path(self, conv_id: str) -> str:
        # Evita travessia de diretório: usa só o basename.
        safe = os.path.basename(conv_id)
        return os.path.join(self._dir, f"{safe}.json")

    # ------------------------------------------------------------------ #
    # Índice de metadados                                                  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _valid_meta(meta: Any) -> bool:
        return (
            isinstance(meta, dict)
            and all(key in meta for key in _META_KEYS)
            and isinstance(meta["id"], str)
            and isinstance(meta["title"], str)
            and isinstance(meta["created_at"], (int, float))
            and isinstance(meta["updated_at"], (int, float))
        )

    def _load_index(self) -> Dict[str, tuple]:
        """Lê o índice do disco. Qualquer problema = índice vazio (as
        conversas são relidas e o índice é refeito)."""
        try:
            with open(self._index_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.info("Índice de conversas ignorado (%s); será refeito.", exc)
            return {}
        if not isinstance(data, dict) or data.get("version") != _INDEX_VERSION:
            return {}
        entries = data.get("entries")
        if not isinstance(entries, dict):
            return {}
        cache: Dict[str, tuple] = {}
        for name, entry in entries.items():
            if not (isinstance(name, str) and isinstance(entry, list) and len(entry) == 3):
                continue
            mtime_ns, size, meta = entry
            if not (isinstance(mtime_ns, int) and isinstance(size, int)):
                continue
            if meta is not None and not self._valid_meta(meta):
                continue
            cache[name] = (mtime_ns, size, meta)
        return cache

    def _save_index(self) -> None:
        """Grava o índice (atômico). Falhar aqui não é grave: na próxima
        abertura as conversas são relidas, como antes do índice existir."""
        if not self._index_dirty:
            return
        data = {
            "version": _INDEX_VERSION,
            "entries": {
                name: [entry[0], entry[1], entry[2]]
                for name, entry in self._meta_cache.items()
            },
        }
        tmp = f"{self._index_path}.tmp"
        try:
            os.makedirs(os.path.dirname(self._index_path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self._index_path)
            self._index_dirty = False
        except OSError as exc:
            logger.debug("Falha ao gravar o índice de conversas: %s", exc)
            try:
                os.remove(tmp)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # Listagem / leitura / escrita / remoção                               #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _meta_from(data: Dict[str, Any]) -> Dict[str, Any]:
        # O título fica cru (pode ser vazio): o texto padrão traduzido é
        # posto só na hora de listar, para o índice não guardar o idioma.
        return {
            "id": str(data.get("id")),
            "title": str(data.get("title") or ""),
            "created_at": float(data.get("created_at", 0) or 0),
            "updated_at": float(data.get("updated_at", 0) or 0),
            "model": data.get("model", ""),
        }

    def list_meta(self) -> List[Dict[str, Any]]:
        """Lista metadados das conversas (sem as mensagens), mais recentes primeiro."""
        metas: List[Dict[str, Any]] = []
        seen = set()
        try:
            entries = list(os.scandir(self._dir))
        except OSError:
            return metas

        for entry in entries:
            name = entry.name
            if not name.endswith(".json"):
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            seen.add(name)
            cached = self._meta_cache.get(name)
            if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                if cached[2] is not None:
                    metas.append(dict(cached[2]))
                continue
            meta = None
            try:
                with open(entry.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and "id" in data:
                    meta = self._meta_from(data)
            except (ValueError, OSError, TypeError):
                pass
            # Arquivos inválidos também entram no cache (meta None), para
            # não serem relidos a cada recarga.
            self._meta_cache[name] = (stat.st_mtime_ns, stat.st_size, meta)
            self._index_dirty = True
            if meta is not None:
                metas.append(dict(meta))

        for name in list(self._meta_cache):
            if name not in seen:
                del self._meta_cache[name]
                self._index_dirty = True

        self._save_index()

        for meta in metas:
            if not meta["title"]:
                meta["title"] = _("Conversa")
        metas.sort(key=lambda m: m["updated_at"], reverse=True)
        return metas

    def load(self, conv_id: str) -> Optional[Dict[str, Any]]:
        try:
            with open(self._path(conv_id), "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (ValueError, OSError):
            logger.warning("Falha ao carregar conversa %s", conv_id)
        return None

    def save(self, conversation: Dict[str, Any]) -> None:
        conv_id = conversation.get("id")
        if not conv_id:
            return
        conversation["updated_at"] = time.time()
        self._write(conversation)

    def update_fields(self, conv_id: str, fields: Dict[str, Any]) -> bool:
        """Grava ``fields`` numa conversa já salva SEM mexer em
        ``updated_at``: trocar uma opção (ex.: o esforço de raciocínio) não
        deve fazer a conversa pular para o topo da lista. Devolve False se a
        conversa não existir em disco."""
        data = self.load(conv_id)
        if data is None:
            return False
        data.update(fields)
        self._write(data)
        return True

    @staticmethod
    def clean_reasoning_effort(value: Any) -> Optional[str]:
        """Devolve ``value`` se for um esforço de raciocínio válido; senão
        None (conversa antiga ou arquivo editado à mão)."""
        if isinstance(value, str) and value.strip().lower() in REASONING_EFFORT_CHOICES:
            return value.strip().lower()
        return None

    def _write(self, conversation: Dict[str, Any]) -> None:
        conv_id = conversation.get("id")
        if not conv_id:
            return
        path = self._path(conv_id)
        try:
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(conversation, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            # Já sabemos os metadados: evita reler o arquivo recém-gravado.
            stat = os.stat(path)
            self._meta_cache[os.path.basename(path)] = (
                stat.st_mtime_ns, stat.st_size, self._meta_from(conversation)
            )
            # O índice no disco é atualizado na próxima list_meta() (a barra
            # lateral é recarregada logo depois de salvar).
            self._index_dirty = True
        except OSError as exc:
            logger.error("Falha ao salvar conversa %s: %s", conv_id, exc)

    def delete(self, conv_id: str) -> None:
        try:
            os.remove(self._path(conv_id))
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.error("Falha ao remover conversa %s: %s", conv_id, exc)

    # ------------------------------------------------------------------ #
    # Exportação / importação                                              #
    # ------------------------------------------------------------------ #

    # Marca gravada no arquivo exportado. A importação também aceita os
    # arquivos crus da pasta de conversas (sem essa marca).
    EXPORT_FORMAT = "por-ai-conversation"
    EXPORT_VERSION = 1

    _VALID_ROLES = ("user", "assistant", "system")

    def export_to_file(self, conversation: Dict[str, Any], path: str) -> None:
        """Grava ``conversation`` como JSON em ``path``.

        Lança ``OSError`` se não conseguir escrever o arquivo.
        """
        data = {
            "format": self.EXPORT_FORMAT,
            "version": self.EXPORT_VERSION,
            "exported_at": time.time(),
            "conversation": {
                "id": conversation.get("id"),
                "title": conversation.get("title") or _("Conversa"),
                "created_at": conversation.get("created_at"),
                "updated_at": conversation.get("updated_at"),
                "model": conversation.get("model", ""),
                "reasoning_effort": conversation.get("reasoning_effort"),
                "token_saving": bool(conversation.get("token_saving", False)),
                "messages": conversation.get("messages", []),
            },
        }
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    @classmethod
    def _clean_message(cls, raw: Any) -> Optional[Dict[str, Any]]:
        """Valida uma mensagem importada; devolve ``None`` se for inválida."""
        if not isinstance(raw, dict):
            return None
        role = raw.get("role")
        content = raw.get("content")
        if role not in cls._VALID_ROLES:
            return None
        # O conteúdo pode ser texto ou uma lista de partes (texto + imagens).
        if not isinstance(content, (str, list)):
            return None
        display = raw.get("display")
        if not isinstance(display, str):
            display = content if isinstance(content, str) else ""
        message: Dict[str, Any] = {
            "role": role,
            "content": content,
            "display": display,
        }
        for key in ("tokens", "cost", "sources", "web_searches", "cached_tokens"):
            if raw.get(key) is not None:
                message[key] = raw[key]
        return message

    def import_from_file(self, path: str) -> Dict[str, Any]:
        """Lê uma conversa exportada e salva como uma conversa nova.

        Sempre gera um ``id`` novo, para nunca sobrescrever uma conversa
        existente (importar o mesmo arquivo duas vezes cria duas cópias).
        Devolve a conversa salva. Lança ``ValueError`` se o arquivo não for
        uma conversa válida e ``OSError`` se não puder ser lido.
        """
        with open(path, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
            except ValueError as exc:
                raise ValueError(_("O arquivo não é um JSON válido.")) from exc

        if isinstance(data, dict) and data.get("format") == self.EXPORT_FORMAT:
            data = data.get("conversation")
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            raise ValueError(_("O arquivo não contém uma conversa do POR.ai."))

        messages = [
            m for m in (self._clean_message(raw) for raw in data["messages"]) if m
        ]
        if not messages:
            raise ValueError(_("A conversa importada não tem mensagens."))

        try:
            created_at = float(data.get("created_at") or 0) or time.time()
        except (TypeError, ValueError):
            created_at = time.time()

        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            title = _("Conversa importada")

        model = data.get("model")
        conversation: Dict[str, Any] = {
            "id": self.new_id(),
            "title": title.strip()[:200],
            "created_at": created_at,
            "updated_at": time.time(),
            "model": model if isinstance(model, str) else "",
            "messages": messages,
        }
        effort = self.clean_reasoning_effort(data.get("reasoning_effort"))
        if effort is not None:
            conversation["reasoning_effort"] = effort
        if data.get("token_saving") is True:
            conversation["token_saving"] = True
        self.save(conversation)
        return conversation
