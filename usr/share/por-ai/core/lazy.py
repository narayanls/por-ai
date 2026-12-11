"""Importação tardia de módulos pesados.

``requests`` (com urllib3) custa ~90 ms para importar e só é necessário quando
uma requisição de rede é feita — não na abertura da janela. ``requests`` aqui é
um módulo "de mentira" que faz o import real no primeiro acesso a um atributo,
então ``requests.get(...)`` e ``except requests.Timeout`` continuam iguais.
"""

from __future__ import annotations

import importlib
from types import ModuleType


class LazyModule:
    """Proxy que importa ``name`` só no primeiro uso."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._module: ModuleType | None = None

    def _load(self) -> ModuleType:
        if self._module is None:
            self._module = importlib.import_module(self._name)
        return self._module

    @property
    def loaded(self) -> bool:
        return self._module is not None

    def __getattr__(self, attr: str):
        return getattr(self._load(), attr)


requests = LazyModule("requests")
