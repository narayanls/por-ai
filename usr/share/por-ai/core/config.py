"""
Gerenciamento de configuração do POR.ai.

A configuração fica em ``~/.config/por-ai/config.json`` (caminho XDG) e guarda
o modelo padrão, o prompt de sistema e as demais preferências.

As chaves da API (OpenRouter e Maritaca) NÃO ficam no config.json: vão para
``~/.config/por-ai/secrets.json`` (ver ``core/secret_store.py``), criado já com
permissão 0600. Assim o config.json pode ser copiado, compartilhado num relato
de bug ou versionado em dotfiles sem expor credenciais. Quem vem de uma versão
anterior tem as chaves movidas automaticamente na primeira execução, e o
config.json é regravado sem elas.

Os dois arquivos são gravados com permissão 0600 (somente o dono lê/escreve).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional

from gi.repository import GLib

from core import secret_store
from core.maritaca import MARITACA_FALLBACK_MODELS, is_maritaca_model, to_app_id
from core.i18n import N_, _

logger = logging.getLogger(__name__)

APP_DIRNAME = "por-ai"
CONFIG_FILENAME = "config.json"

# Chaves guardadas no secrets.json em vez do config.json.
# "api_key"          -> chave do OpenRouter.
# "maritaca_api_key" -> chave da Maritaca AI (modelos Sabiá). Opcional: o app
#                       funciona com qualquer uma das duas chaves, ou com as duas.
SECRET_KEYS = ("api_key", "maritaca_api_key")

# Prompt de sistema padrão. Pode ser alterado em Preferências.
# O texto original (português) fica guardado à parte: quem trocou o idioma do
# sistema e tem o padrão antigo gravado continua reconhecido como "padrão".
DEFAULT_SYSTEM_PROMPT_SOURCE = N_(
    "Você é um assistente útil, direto e honesto. Responda no idioma do "
    "usuário, a menos que o usuário peça outro idioma. Quando o usuário enviar "
    "um arquivo para análise, não o "
    "reescreva sem ser solicitado. Quando não souber a resposta de uma pergunta "
    "informe o usuário de sua limitação e o oriente de como pode encontrar a resposta."
)
DEFAULT_SYSTEM_PROMPT = _(DEFAULT_SYSTEM_PROMPT_SOURCE)

# Textos que já foram o prompt padrão em versões anteriores do app. Quem
# nunca editou o prompt tem um deles gravado no config.json (as Preferências
# gravavam o texto da caixa ao fechar, mesmo sem alteração); ao carregar, ele
# é reconhecido como "padrão" e passa a seguir o DEFAULT_SYSTEM_PROMPT atual.
# Ao mudar o padrão, acrescente aqui o texto antigo, exatamente como era.
LEGACY_SYSTEM_PROMPTS: tuple = (
)

# Lista inicial de modelos favoritos exibidos no seletor. O usuário pode
# atualizar a lista completa do catálogo do OpenRouter pelo menu do app.
DEFAULT_MODELS: List[str] = [
    "openrouter/auto",
    "anthropic/claude-haiku-5.5",
    "google/gemini-3.5-flash-lite",
    "deepseek/deepseek-v4.1-flash-1017",
    "z-ai/glm-5.3-flash",
    "moonshotai/kimi-k2.6",
]

# Modelos da Maritaca exibidos no seletor (quando há chave da Maritaca). Ficam
# numa lista separada porque "Atualizar modelos do OpenRouter" substitui a
# lista ``models`` inteira pelo catálogo do OpenRouter.
DEFAULT_MARITACA_MODELS: List[str] = [to_app_id(m) for m in MARITACA_FALLBACK_MODELS]

# As chaves da API não aparecem aqui: ficam no secrets.json (ver SECRET_KEYS).
DEFAULTS: Dict[str, Any] = {
    "maritaca_models": DEFAULT_MARITACA_MODELS,
    "default_model": "openrouter/auto",
    "models": DEFAULT_MODELS,
    "site_url": "",
    "site_name": "POR.ai",
    # None = usar o DEFAULT_SYSTEM_PROMPT da versão instalada. Só fica um
    # texto gravado aqui quando o usuário personaliza o prompt; assim, mudar
    # o padrão no código chega a quem nunca o alterou.
    "system_prompt": None,
    "temperature": 1.0,
    "max_tokens": None,  # None = Automático (calculado por modelo)
    "stream": True,
    "show_tray_icon": False,
    # Esforço de raciocínio ("pensamento") pedido ao modelo. "auto" = não
    # manda o parâmetro e deixa cada modelo usar o próprio padrão — é o que
    # mais se aproxima do comportamento do chat no navegador.
    "reasoning_effort": "auto",
    # Critério de escolha do provedor no OpenRouter. "" = padrão do
    # OpenRouter (prioriza preço); "throughput" = mais tokens/s;
    # "latency" = primeira resposta mais rápida.
    "provider_sort": "",
    # Filtro de privacidade dos provedores (provider routing do OpenRouter).
    # "" = sem filtro; "no_training" = só provedores que não treinam com os
    # prompts (podem reter temporariamente — escudo amarelo ou verde no
    # site); "zdr" = só provedores com retenção zero (escudo verde).
    "privacy_filter": "",
    # Atualiza o catálogo de modelos sozinho, no máximo 1x a cada 24h.
    "auto_update_models": False,
    # Momento (time.time()) da última atualização bem-sucedida do catálogo.
    "models_updated_at": 0,
    # Leitura em voz alta (TTS, ver core/tts.py e ui/speech.py). Usa os
    # modelos de voz do OpenRouter, então só aparece com a chave dele.
    # Botão "Ouvir" no topo de cada resposta.
    "tts_show_button": True,
    # ID do modelo de voz ("" = nenhum escolhido: o botão abre as
    # Preferências na página Voz).
    "tts_model": "",
    # Voz do modelo ("" = a primeira voz do idioma da interface). Nos
    # modelos sem lista fixa de vozes, é uma descrição livre.
    "tts_voice": "",
    # Multiplicador de velocidade (só enviado aos modelos que o aceitam).
    "tts_speed": 1.0,
    # Lê cada resposta assim que ela termina de chegar.
    "tts_auto_read": False,
}

# Valores aceitos em "reasoning_effort". "none" desliga o raciocínio (em
# modelos onde ele é obrigatório o app troca pelo menor nível aceito).
REASONING_EFFORT_CHOICES = ("auto", "none", "minimal", "low", "medium", "high")

# Valores aceitos em "provider_sort" (ver provider routing do OpenRouter).
PROVIDER_SORT_CHOICES = ("", "throughput", "latency", "price")
# Valores aceitos em "privacy_filter".
PRIVACY_FILTER_CHOICES = ("", "no_training", "zdr")
# Intervalo mínimo entre atualizações automáticas do catálogo (segundos).
AUTO_UPDATE_MODELS_INTERVAL = 24 * 60 * 60


class Config:
    """Lê e grava a configuração do app em disco."""

    def __init__(self) -> None:
        self._dir = os.path.join(GLib.get_user_config_dir(), APP_DIRNAME)
        self._path = os.path.join(self._dir, CONFIG_FILENAME)
        self._data: Dict[str, Any] = dict(DEFAULTS)
        self.load()

    # ------------------------------------------------------------------ #
    # Leitura / escrita                                                    #
    # ------------------------------------------------------------------ #

    def load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                stored = json.load(handle)
        except FileNotFoundError:
            logger.info("Config inexistente; usando padrões.")
            return
        except (ValueError, OSError) as exc:
            logger.warning("Falha ao ler config (%s); usando padrões.", exc)
            return

        if not isinstance(stored, dict):
            return

        # Versões anteriores gravavam as chaves da API no config.json: move
        # para o secrets.json. Se a gravação falhar, a chave continua no
        # dicionário (e ainda funciona, ver _get_secret) e uma nova tentativa
        # acontece no próximo save().
        migrated = secret_store.migrate_from_config(self._dir, stored, SECRET_KEYS)

        # Mescla com os defaults para tolerar versões antigas do arquivo.
        merged = dict(DEFAULTS)
        merged.update(stored)
        self._data = merged
        # Prompt igual a um padrão (atual ou antigo) vira None, para
        # acompanhar as próximas mudanças do padrão.
        if self._is_default_prompt(self._data.get("system_prompt")):
            self._data["system_prompt"] = None

        if migrated:
            logger.info(
                "Chaves movidas do config.json para o %s: %s",
                secret_store.SECRETS_FILENAME, ", ".join(migrated),
            )
            # Regrava já, para o texto puro sumir do config.json agora.
            self.save()

    def save(self) -> None:
        # Nunca grava segredo no config.json. Uma chave só continua em
        # self._data se não deu para gravá-la no secrets.json; tenta de novo.
        secret_store.migrate_from_config(self._dir, self._data, SECRET_KEYS)
        tmp_path = f"{self._path}.tmp"
        try:
            os.makedirs(self._dir, mode=0o700, exist_ok=True)
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            # Criado já com 0600 (somente o dono lê e escreve), sem depender
            # do umask nem de um chmod posterior.
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self._path)
            # Garante 0600 também num config.json antigo com permissão aberta.
            os.chmod(self._path, 0o600)
        except OSError as exc:
            logger.error("Falha ao gravar config: %s", exc)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # Segredos (secrets.json)                                              #
    # ------------------------------------------------------------------ #

    @property
    def secrets_path(self) -> str:
        """Caminho do secrets.json (útil para mostrar nas Preferências)."""
        return secret_store.secrets_path(self._dir)

    def _get_secret(self, key: str) -> str:
        value = secret_store.get_secret(self._dir, key)
        if value:
            return value
        # Só há valor aqui se a migração/gravação no secrets.json falhou.
        return str(self._data.get(key) or "").strip()

    def _set_secret(self, key: str, value: Any) -> None:
        value = str(value or "").strip()
        if secret_store.set_secret(self._dir, key, value):
            self._data.pop(key, None)
        else:
            # Não perde a chave digitada: fica em memória e o save() tenta
            # gravá-la de novo no secrets.json.
            self._data[key] = value

    # ------------------------------------------------------------------ #
    # Acesso genérico                                                      #
    # ------------------------------------------------------------------ #

    def get(self, key: str, default: Any = None) -> Any:
        if key in SECRET_KEYS:
            return self._get_secret(key) or (default if default is not None else "")
        return self._data.get(key, DEFAULTS.get(key, default))

    def set(self, key: str, value: Any) -> None:
        if key in SECRET_KEYS:
            self._set_secret(key, value)
            return
        self._data[key] = value

    # ------------------------------------------------------------------ #
    # Acessos tipados (conveniência)                                       #
    # ------------------------------------------------------------------ #

    @property
    def api_key(self) -> str:
        """Chave do OpenRouter (lida do secrets.json)."""
        return self._get_secret("api_key")

    @api_key.setter
    def api_key(self, value: str) -> None:
        # Grava direto no secrets.json; não depende de save().
        self._set_secret("api_key", value)

    @property
    def maritaca_api_key(self) -> str:
        """Chave da Maritaca AI (lida do secrets.json)."""
        return self._get_secret("maritaca_api_key")

    @maritaca_api_key.setter
    def maritaca_api_key(self, value: str) -> None:
        self._set_secret("maritaca_api_key", value)

    @property
    def has_openrouter_key(self) -> bool:
        return bool(self.api_key)

    @property
    def has_maritaca_key(self) -> bool:
        return bool(self.maritaca_api_key)

    @staticmethod
    def provider_for_model(model: str) -> str:
        """"maritaca" ou "openrouter", conforme o prefixo do ID do modelo."""
        return "maritaca" if is_maritaca_model(model) else "openrouter"

    def api_key_for_model(self, model: str) -> str:
        """Chave da API que atende ``model`` ("" se ela não foi configurada)."""
        if self.provider_for_model(model) == "maritaca":
            return self.maritaca_api_key
        return self.api_key

    def is_model_available(self, model: str) -> bool:
        """True se há chave configurada para o provedor do modelo."""
        return bool(model) and bool(self.api_key_for_model(model))

    @property
    def default_model(self) -> str:
        """Modelo padrão gravado. Se o provedor dele estiver sem chave (ex.:
        só a chave da Maritaca foi configurada e o padrão é
        ``openrouter/auto``), devolve o primeiro modelo disponível."""
        stored = str(self.get("default_model", "")).strip() or "openrouter/auto"
        if self.is_model_available(stored):
            return stored
        available = self.available_models
        return available[0] if available else stored

    @default_model.setter
    def default_model(self, value: str) -> None:
        self.set("default_model", (value or "").strip())

    @property
    def models(self) -> List[str]:
        value = self.get("models", DEFAULT_MODELS)
        if not isinstance(value, list):
            return list(DEFAULT_MODELS)
        # Remove vazios e duplicados preservando a ordem.
        seen: Dict[str, None] = {}
        for item in value:
            item = str(item).strip()
            if item and item not in seen:
                seen[item] = None
        return list(seen.keys()) or list(DEFAULT_MODELS)

    @models.setter
    def models(self, value: List[str]) -> None:
        self.set("models", [str(v).strip() for v in value if str(v).strip()])

    @property
    def maritaca_models(self) -> List[str]:
        """Modelos da Maritaca, sempre com o prefixo ``maritaca/``."""
        value = self.get("maritaca_models", DEFAULT_MARITACA_MODELS)
        if not isinstance(value, list):
            return list(DEFAULT_MARITACA_MODELS)
        seen: Dict[str, None] = {}
        for item in value:
            item = str(item).strip()
            if item:
                seen[to_app_id(item)] = None
        return list(seen.keys()) or list(DEFAULT_MARITACA_MODELS)

    @maritaca_models.setter
    def maritaca_models(self, value: List[str]) -> None:
        self.set(
            "maritaca_models",
            [to_app_id(str(v).strip()) for v in value if str(v).strip()],
        )

    @property
    def available_models(self) -> List[str]:
        """Lista do seletor: modelos do OpenRouter (se houver chave) seguidos
        dos da Maritaca (se houver chave). Sem nenhuma chave, devolve a lista
        do OpenRouter para o seletor não ficar vazio."""
        result: List[str] = []
        if self.has_openrouter_key:
            # IDs "maritaca/..." digitados na lista do OpenRouter seguem para
            # a Maritaca; só entram aqui se houver chave dela.
            result += [m for m in self.models if self.is_model_available(m)]
        if self.has_maritaca_key:
            result += self.maritaca_models
        if not result:
            return self.models
        seen: Dict[str, None] = {}
        for item in result:
            seen.setdefault(item, None)
        return list(seen.keys())

    @property
    def site_url(self) -> str:
        return str(self.get("site_url", "")).strip()

    @property
    def site_name(self) -> str:
        return str(self.get("site_name", "")).strip()

    @staticmethod
    def _is_default_prompt(value: Any) -> bool:
        """True se ``value`` é None ou o texto de um prompt padrão (atual ou
        de versões anteriores), ignorando espaços nas pontas."""
        if value is None:
            return True
        text = str(value).strip()
        if text in (DEFAULT_SYSTEM_PROMPT.strip(), DEFAULT_SYSTEM_PROMPT_SOURCE.strip()):
            return True
        return any(
            text == old.strip() for old in LEGACY_SYSTEM_PROMPTS
        )

    @property
    def system_prompt(self) -> str:
        value = self._data.get("system_prompt")
        if self._is_default_prompt(value):
            return DEFAULT_SYSTEM_PROMPT
        return str(value)

    @system_prompt.setter
    def system_prompt(self, value: Optional[str]) -> None:
        # Texto igual ao padrão não é gravado: fica None e acompanha o padrão.
        # Texto vazio é uma escolha válida (sem prompt) e é mantido.
        self.set("system_prompt", None if self._is_default_prompt(value) else value)

    @property
    def system_prompt_is_default(self) -> bool:
        return self._is_default_prompt(self._data.get("system_prompt"))

    @property
    def temperature(self) -> float:
        try:
            return float(self.get("temperature", 1.0))
        except (TypeError, ValueError):
            return 1.0

    @property
    def max_tokens(self) -> Optional[int]:
        """None => modo Automático (o ChatAssistant calcula o teto a partir
        da janela de contexto do modelo escolhido)."""
        value = self.get("max_tokens", None)
        if value in (None, "", 0):
            return None
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None
 
    @max_tokens.setter
    def max_tokens(self, value: Any) -> None:
        if value in (None, "", 0):
            self.set("max_tokens", None)
            return
        try:
            self.set("max_tokens", int(value))
        except (TypeError, ValueError):
            self.set("max_tokens", None)

    @property
    def stream(self) -> bool:
        return bool(self.get("stream", True))

    @property
    def show_tray_icon(self) -> bool:
        return bool(self.get("show_tray_icon", False))

    @property
    def reasoning_effort(self) -> str:
        value = str(self.get("reasoning_effort", "auto") or "auto").strip().lower()
        return value if value in REASONING_EFFORT_CHOICES else "auto"

    @reasoning_effort.setter
    def reasoning_effort(self, value: str) -> None:
        value = str(value or "auto").strip().lower()
        self.set("reasoning_effort", value if value in REASONING_EFFORT_CHOICES else "auto")

    @property
    def provider_sort(self) -> str:
        value = str(self.get("provider_sort", "") or "").strip().lower()
        return value if value in PROVIDER_SORT_CHOICES else ""

    @provider_sort.setter
    def provider_sort(self, value: str) -> None:
        value = str(value or "").strip().lower()
        self.set("provider_sort", value if value in PROVIDER_SORT_CHOICES else "")


    @property
    def privacy_filter(self) -> str:
        value = str(self.get("privacy_filter", "") or "").strip().lower()
        return value if value in PRIVACY_FILTER_CHOICES else ""

    @privacy_filter.setter
    def privacy_filter(self, value: str) -> None:
        value = str(value or "").strip().lower()
        self.set("privacy_filter", value if value in PRIVACY_FILTER_CHOICES else "")

    @property
    def auto_update_models(self) -> bool:
        return bool(self.get("auto_update_models", False))

    @property
    def models_updated_at(self) -> float:
        try:
            return float(self.get("models_updated_at", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def models_update_due(self, now: float) -> bool:
        """True se a atualização automática está ligada e já se passaram 24h
        desde a última atualização do catálogo."""
        if not self.auto_update_models:
            return False
        last = self.models_updated_at
        return last <= 0 or last > now or (now - last) >= AUTO_UPDATE_MODELS_INTERVAL

    # ------------------------------------------------------------------ #
    # Leitura em voz alta (TTS)                                            #
    # ------------------------------------------------------------------ #

    @property
    def tts_show_button(self) -> bool:
        return bool(self.get("tts_show_button", True))

    @property
    def tts_model(self) -> str:
        return str(self.get("tts_model", "") or "").strip()

    @property
    def tts_voice(self) -> str:
        return str(self.get("tts_voice", "") or "").strip()

    @property
    def tts_speed(self) -> float:
        try:
            value = float(self.get("tts_speed", 1.0))
        except (TypeError, ValueError):
            return 1.0
        return min(max(value, 0.25), 4.0)

    @property
    def tts_auto_read(self) -> bool:
        return bool(self.get("tts_auto_read", False))

    def is_configured(self) -> bool:
        """True se há pelo menos uma chave (OpenRouter ou Maritaca)."""
        return self.has_openrouter_key or self.has_maritaca_key
