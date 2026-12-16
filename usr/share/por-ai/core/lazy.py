"""Importação tardia de módulos pesados.

Nada aqui é necessário para abrir a janela, e importar tudo de uma vez
atrasava a abertura em ~0,4 s (mais o cache de fontes do matplotlib, que na
primeira execução depois de instalar ou atualizar leva segundos):

- ``requests`` (com urllib3) custa ~90 ms e só é usado quando uma requisição
  de rede é feita. ``requests`` aqui é um módulo "de mentira" que faz o
  import real no primeiro acesso a um atributo, então ``requests.get(...)`` e
  ``except requests.Timeout`` continuam iguais.
- matplotlib (com numpy), openpyxl, pypdf e odfpy só são usados ao gerar ou
  ler planilhas, slides e PDFs. ``OptionalBackend`` responde "está
  instalado?" sem importar nada (``importlib.util.find_spec`` só procura o
  pacote no disco) e faz o import de verdade no primeiro uso.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import threading
from types import ModuleType
from typing import Callable, Optional

logger = logging.getLogger(__name__)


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


def module_available(name: str) -> bool:
    """True se o módulo ``name`` existe nesta instalação, SEM importá-lo.

    Para nomes com ponto (``"odf.text"``) o pacote-pai é importado pelo
    próprio ``find_spec``; por isso os chamadores passam só o nome de topo
    (``"odf"``, ``"openpyxl"``...), que não importa nada.
    """
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


class OptionalBackend:
    """Biblioteca opcional que só é importada quando alguém vai usá-la.

    ``bool(backend)`` diz se a biblioteca está instalada — é barato e pode
    ser chamado na thread da interface (ex.: para montar o prompt de
    capacidades ou decidir se um anexo é aceito). ``backend.load()`` faz o
    import de verdade, chamando ``loader`` (que normalmente preenche as
    variáveis globais do módulo que o usa), e devolve se deu certo.

    O pacote pode estar no disco e mesmo assim falhar ao importar (uma
    dependência dele faltando ou quebrada). Nesse caso ``load()`` registra o
    erro, devolve False e o backend passa a contar como indisponível — o
    mesmo efeito que o antigo ``try: import ... except ImportError`` tinha,
    só que descoberto no primeiro uso em vez de na abertura do app.

    Seguro entre threads: a geração de planilhas e a leitura de anexos rodam
    fora da thread da interface.
    """

    def __init__(self, probe: str, loader: Callable[[], None], label: Optional[str] = None) -> None:
        self._probe = probe
        self._loader = loader
        self._label = label or probe
        self._present = module_available(probe)
        self._loaded = False
        self._lock = threading.Lock()

    def __bool__(self) -> bool:
        return self._present

    @property
    def loaded(self) -> bool:
        return self._loaded

    def load(self) -> bool:
        """Importa a biblioteca (só na primeira chamada). True se está pronta."""
        if self._loaded:
            return True
        if not self._present:
            return False
        with self._lock:
            if self._loaded:
                return True
            if not self._present:
                return False
            try:
                self._loader()
            except Exception:  # pylint: disable=broad-except
                # ImportError é o caso comum, mas um import pode falhar de
                # outros jeitos (ex.: cache de fontes do matplotlib sem
                # permissão). Antes isso derrubava o app na abertura; agora
                # só desliga o recurso.
                logger.warning(
                    "Biblioteca opcional %s instalada, mas falhou ao importar; "
                    "recurso desativado.", self._label, exc_info=True,
                )
                self._present = False
                return False
            self._loaded = True
            return True

    def __repr__(self) -> str:
        state = "carregado" if self._loaded else ("disponível" if self._present else "ausente")
        return f"<OptionalBackend {self._label}: {state}>"
