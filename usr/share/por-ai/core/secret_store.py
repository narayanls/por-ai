"""
Armazenamento de segredos do POR.ai.

Guarda as credenciais (chave da API do OpenRouter e da Maritaca) fora do
``config.json``, em ``<config_dir>/secrets.json``:

- nativo (Arch/deb):  ``~/.config/por-ai/secrets.json``
- Flatpak:            ``~/.var/app/io.github.narayanls.PorAi/config/por-ai/secrets.json``

O arquivo é criado já com permissão 0600 (somente o dono lê/escreve) e
gravado de forma atômica. Assim o ``config.json`` pode ser copiado, mandado
num relato de bug ou colocado em backup/dotfiles sem expor as chaves.

Sem dependências externas: só a biblioteca padrão.

O arquivo é relido sempre que muda no disco (comparando mtime e tamanho),
então várias instâncias de Config — ou duas janelas do app — enxergam sempre
o valor mais recente, sem reler e reparsear o JSON a cada consulta (as
propriedades de chave são consultadas muitas vezes ao montar o seletor de
modelos).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

SECRETS_FILENAME = "secrets.json"

# Cache por caminho: (mtime_ns, tamanho) -> conteúdo já parseado.
_cache: Dict[str, Tuple[Tuple[int, int], Dict[str, str]]] = {}
# As respostas da API chegam em threads; serializa leitura+gravação para que
# duas gravações simultâneas não percam uma à outra.
_lock = threading.RLock()


def secrets_path(config_dir: str) -> str:
    """Caminho completo do secrets.json dentro de ``config_dir``."""
    return os.path.join(config_dir, SECRETS_FILENAME)


def _read_all(config_dir: str) -> Dict[str, str]:
    path = secrets_path(config_dir)
    with _lock:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            _cache.pop(path, None)
            return {}
        except OSError as exc:
            logger.warning("Falha ao acessar segredos (%s).", exc)
            return {}

        signature = (st.st_mtime_ns, st.st_size)
        cached = _cache.get(path)
        if cached is not None and cached[0] == signature:
            return dict(cached[1])

        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            logger.warning("Falha ao ler segredos (%s).", exc)
            return {}
        if not isinstance(data, dict):
            logger.warning("secrets.json com formato inesperado; ignorando.")
            return {}

        clean = {str(k): str(v).strip() for k, v in data.items() if v and str(v).strip()}
        _cache[path] = (signature, clean)
        return dict(clean)


def _write_all(config_dir: str, data: Dict[str, str]) -> None:
    """
    Grava de forma atômica e já com permissão 0600.

    O temporário é criado com ``os.open(..., 0o600)``, então em nenhum
    momento o conteúdo fica legível para outros usuários (nem mesmo com um
    umask frouxo). Depois, ``os.replace`` troca o arquivo de uma vez.
    """
    path = secrets_path(config_dir)
    os.makedirs(config_dir, mode=0o700, exist_ok=True)
    tmp_path = f"{path}.tmp"

    # Sobra de uma gravação interrompida pode ter outra permissão: remove.
    try:
        os.unlink(tmp_path)
    except FileNotFoundError:
        pass

    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

    # Garante 0600 mesmo se o arquivo já existia com permissão mais aberta.
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass

    # Invalida o cache: a próxima leitura pega o arquivo novo.
    _cache.pop(path, None)


def get_secret(config_dir: str, key: str) -> str:
    """Retorna o segredo, ou string vazia se não existir."""
    return _read_all(config_dir).get(key, "")


def set_secret(config_dir: str, key: str, value: Optional[str]) -> bool:
    """
    Grava o segredo. Valor vazio ou None remove a chave.

    Retorna True se o secrets.json ficou com o valor pedido (inclusive quando
    nada precisou ser gravado porque o valor já era o mesmo).
    """
    value = str(value).strip() if value else ""
    with _lock:
        data = _read_all(config_dir)

        if value:
            if data.get(key) == value:
                return True
            data[key] = value
        else:
            if key not in data:
                return True
            data.pop(key, None)

        try:
            _write_all(config_dir, data)
            return True
        except OSError as exc:
            logger.error("Falha ao gravar segredos: %s", exc)
            return False


def migrate_from_config(
    config_dir: str, config_dict: dict, keys: Iterable[str]
) -> List[str]:
    """
    Move segredos em texto puro do dicionário de configuração para o
    secrets.json e os remove do dicionário.

    Retorna a lista de chaves removidas do dicionário (o chamador deve então
    regravar o config.json para que ele fique limpo). Se a gravação no
    secrets.json falhar, a chave é mantida no config para não perder a
    credencial do usuário.

    Se o secrets.json já tiver um valor para a chave, ele prevalece: o que
    está no config.json é um resto antigo (por exemplo, de um backup
    restaurado por cima) e é apenas descartado.
    """
    removed: List[str] = []
    with _lock:
        for key in keys:
            if key not in config_dict:
                continue
            value = str(config_dict.get(key) or "").strip()
            if value and not get_secret(config_dir, key):
                if not set_secret(config_dir, key, value):
                    continue
            config_dict.pop(key, None)
            removed.append(key)
    return removed
