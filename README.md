<div align="center">

<img src="https://raw.githubusercontent.com/narayanls/por-ai/main/usr/share/icons/hicolor/scalable/apps/por-ai.svg" width="96" height="96" alt="POR.ai icon"/>

# POR.ai

**Personal Own Router AI**

**Português** | [English](README.en.md)

Chat com modelos de IA via [OpenRouter](https://openrouter.ai) e [Maritaca AI](https://www.maritaca.ai), rodando localmente no seu Linux e usando a velocidade e potência dos servidores dos modelos.  
Construído com Python + GTK4/Adwaita.

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)](https://www.python.org)
[![GTK4](https://img.shields.io/badge/GTK-4-green?logo=gnome&logoColor=white)](https://gtk.org)
[![OpenRouter](https://img.shields.io/badge/OpenRouter-API-purple)](https://openrouter.ai)
[![Maritaca AI](https://img.shields.io/badge/Maritaca-API-orange)](https://www.maritaca.ai)
[![Downloads](https://img.shields.io/github/downloads/narayanls/por-ai/total?label=downloads&color=brightgreen)](https://github.com/narayanls/por-ai/releases)

</div>
<div align="center">


https://github.com/user-attachments/assets/b95d7ac0-5257-49f7-b5f3-f9c3728cc042



</div>

---
## Disclaimer
Fiz este aplicativo para uso pessoal usando IA para geração de código. Porém, como acredito que todo conhecimento é mais interessante quando compartilhado, decidi criar o repositório no Github sob licença GPL-3.0. Sendo assim, fique a vontade para reescrever todo o código sem IA, se preferir, ou adicionar qualquer outra função que lhe seja útil.


## Não se esqueça

Você precisa de pelo menos uma chave de API para usar este aplicativo. Pode usar uma das duas ou as duas ao mesmo tempo:

- **OpenRouter** — acesse o site clicando [aqui.](https://openrouter.ai) Existem **modelos PAGOS** e gratuitos, a maior parte é pago. Adicione saldo no site do OpenRouter ou pesquise por modelos grátis.
- **Maritaca AI** — empresa brasileira, criadora dos modelos **Sabiá**, treinados com foco no português. Crie a chave na [plataforma da Maritaca](https://plataforma.maritaca.ai). Os modelos são **pagos**, com preços em reais; veja a [tabela de preços](https://docs.maritaca.ai/pt/precos).


## 🚀 Primeiro uso

1. Abra o **Menu ▸ Preferências** e **cole sua chave da API**:
   - na aba **OpenRouter**, a chave do [OpenRouter](https://openrouter.ai/keys);
   - na aba **Maritaca**, a chave da [Maritaca AI](https://plataforma.maritaca.ai).
2. Escolha quais provedores do OpenRouter podem receber suas mensagens: **Todos**, **Sem treino** ou **Retenção zero** (dá para mudar depois em Preferências; veja [Sobre privacidade](#-sobre-privacidade))
3. Carregue os modelos: **Atualizar agora**, ou **Deixar automático** para o app manter a lista atualizada sozinho. Depois, **Menu ▸ Atualizar modelos** puxa o catálogo completo a qualquer momento (atualiza os dois provedores)
4. Clique no seletor de modelo no cabeçalho e escolha o modelo desejado. Os modelos da Maritaca aparecem com o prefixo `maritaca/`
5. **Enter** envia a mensagem — **Shift+Enter** quebra linha

Os passos 2 e 3 aparecem como balões logo depois de você confirmar a chave.

<div align="left">
<img width="398" height="238" alt="satty-20261018-192109" src="https://github.com/user-attachments/assets/bf787f38-6ac9-44bb-b3a6-a3107e056da5" />
</div>

<img width="376" height="227" alt="satty-20261018-192130" src="https://github.com/user-attachments/assets/fa951ee8-2ace-4afe-baf1-0989973f22b0" />

> **Observação:** pesquisa na web, filtro de privacidade, prioridade do provedor, esforço de raciocínio e o custo em $ no rodapé das respostas são recursos do OpenRouter. Nos modelos da Maritaca, o rodapé mostra apenas o número de tokens.


## ✨ Funcionalidades

- **Histórico persistente** — conversas salvas localmente em `~/.local/share/por-ai/`; renomeie, continue ou exclua quando quiser
- **Busca de modelos** — acesso ao catálogo completo do OpenRouter com busca por substring (ex.: digitar `kimi` encontra `moonshotai/kimi`)
- **Modelos brasileiros** — com a chave da Maritaca, os modelos Sabiá (`maritaca/sabia-4`, `maritaca/sabiazinho-4`…) aparecem no mesmo seletor, ao lado dos modelos do OpenRouter
- **Streaming em tempo real** — respostas aparecem sendo escritas, com botão para interromper
- **Markdown renderizado** — negrito, itálico, código, títulos.
- **Anexos** — até 8 arquivos por mensagem: PDF, ODT, TXT, MD, ODS, ODP, XLSX, CSV, JSON, PY, RS, TOML, KDL, LUA, SH, BASH, FISH, HTML e imagens (PNG, JPG, WebP, SVG). O HTML vai como código-fonte, para o modelo revisar ou editar a página; páginas salvas do navegador muito grandes são enxugadas (scripts, estilos e imagens embutidas saem) e, no limite, vão só com o texto visível
- **Multimodal** — envie imagens como entrada para modelos
  compatíveis analisarem (GPT-4o, Claude, Gemini, etc.)
- **Pesquisa na web com fontes** — o botão 🌐 ao lado de "Enviar" liga a pesquisa na web do OpenRouter (`openrouter:web_search`) só para a próxima mensagem; as páginas consultadas aparecem numeradas, com link, no fim da resposta. O botão desliga sozinho após cada envio, porque a pesquisa tem custo extra. Funciona com modelos que aceitam ferramentas (tools), ex. Deepseek, Claude, Gemini, Qwen, Zai.
- **Apresentações** — peça slides no chat e receba um arquivo `.odp` (LibreOffice Impress; o PowerPoint também abre). O app cuida do layout: ajusta a fonte, divide slides com texto demais, gera tabelas nativas, gráficos e notas do apresentador. Anexe um `.odp` para pedir ajustes numa apresentação existente.
- **Arquivos completos** — quando o modelo entrega um script ou arquivo inteiro, ele vem como link de download já com o nome certo (`html_gen.py`, `index.html`…), em vez de código para copiar da bolha. O app avisa se a resposta foi cortada pelo limite de tokens ou se o modelo abreviou algum trecho com "...".
- **Links clicáveis** — URLs nas respostas são renderizadas como links (imagens, planilhas, apresentações e arquivos). As imagens ficam salvas em `/home/user/.local/share/por-ai/images`, as planilhas em `/home/user/.local/share/por-ai/spreadsheets`, as apresentações em `/home/user/.local/share/por-ai/presentations` e os arquivos em `/home/user/.local/share/por-ai/files`
- **Filtro de privacidade** — escolha se o OpenRouter pode usar qualquer provedor, só os que não treinam com seus prompts, ou só os de retenção zero; neste último caso, a lista de modelos mostra apenas os compatíveis.
- **Atualização automática do catálogo** — opcional, uma vez a cada 24 horas ao abrir o app
- **Interface nativa** — GTK4 + Adwaita, integrada ao tema do sistema (modo escuro/claro automático). É possível personalizar escolhendo entre diversos temas como Dracula, Nord, Everforest.
- **Idiomas** — a interface está em português, inglês e espanhol e segue o idioma do sistema.
 
Exemplo de temas:

<img width="460" height="560" alt="Imagem colada (15)" src="https://github.com/user-attachments/assets/1d1f0b1b-b544-4c7a-ba2d-9e387a2c33e1" />


---

## 📦 Instalação

### Arch Linux e derivados

Baixe o `.pkg.tar.zst` na [página de releases](https://github.com/narayanls/por-ai/releases/latest) e instale com:

```sh
sudo pacman -U por-ai-*.pkg.tar.zst
```

**Dependências** (instaladas automaticamente pelo pacman):
`gtk4` `libadwaita` `python-gobject` `python-requests` `python-pypdf` `python-odfpy` `gtksourceview5` `libspelling` `hunspell` `hunspell-pt-br` `python-matplotlib`

---

### Debian e derivados

Baixe o `.deb` na [página de releases](https://github.com/narayanls/por-ai/releases/latest) e instale com **duplo clique** no arquivo ou com:

```sh
sudo apt install ./por-ai_*.deb
```

**Dependências** (instaladas automaticamente pelo apt):
`libgtk-4-1` `libadwaita-1-0` `gir1.2-gtk-4.0` `gir1.2-adw-1` `python3-gi` `python3-requests` `python3-pypdf` `python3-odf` `gir1.2-gtksource-5` `libgtksourceview-5-0` `libspelling-1-1` `gir1.2-spelling-1` `hunspell` `hunspell-pt-br` `python3-matplotlib`

---

### Pacote universal Flatpak
Baixe o `.flatpak` na [página de releases](https://github.com/narayanls/por-ai/releases/latest) e instale com:
```sh
flatpak install --user ./por-ai*.flatpak
```

---
### Rodando direto do código-fonte

```sh
git clone https://github.com/narayanls/por-ai.git
cd por-ai
python3 usr/share/por-ai/main.py
```

---

## 🔒 Sobre privacidade

O POR.ai roda no seu computador, mas depende da conexão com a internet — sem telemetria, sem servidor intermediário próprio. As conversas são salvas localmente em `~/.local/share/por-ai/` e as chaves da API ficam em `~/.config/por-ai/config.json` (permissão `0600`).

O conteúdo das mensagens e dos arquivos anexados vai para o provedor do modelo escolhido: o **OpenRouter** ou a **Maritaca**.

### OpenRouter

O OpenRouter encaminha as mensagens ao provedor do modelo escolhido. Cada provedor tem sua política de dados, indicada no site do OpenRouter por um escudo: **verde** não retém as conversas nem as usa para treinar IAs; **amarelo** pode reter, mas não treina com elas; **vermelho** retém e treina. Nas configurações da sua conta OpenRouter, ou pelo próprio app (abaixo), você pode restringir os provedores que treinam com dados dos usuários.

#### Pelo próprio app

Em **Preferências ▸ OpenRouter ▸ Privacidade ▸ Provedores permitidos**, escolha:

- **Todos** — qualquer provedor (a política da sua conta no OpenRouter continua valendo);
- **Sem treino** — só provedores que não treinam com seus prompts (escudos amarelo e verde). A lista de modelos não muda; se um modelo não tiver provedor compatível, o app avisa no envio;
- **Retenção zero** — só provedores que não retêm nem treinam com seus prompts (escudo verde). A lista de modelos passa a mostrar apenas os compatíveis.

Ao mudar essa opção, o app recarrega a lista de modelos automaticamente. A pesquisa na web (botão 🌐) usa um serviço de busca à parte, que não passa por esse filtro.

<img width="635" height="367" alt="satty-20261018-192242" src="https://github.com/user-attachments/assets/96ac2208-e950-4c46-a396-b9c3f89ca81b" />

### Maritaca

Com os modelos da Maritaca, as mensagens vão direto para a API da Maritaca, sem passar pelo OpenRouter. Esse filtro do app não se aplica aqui, porque a política abaixo já vale por padrão, sem nada para configurar:

- **Sem treino** — os dados enviados pela API (prompts, respostas, históricos de conversa e arquivos) não são usados para treinar os modelos da Maritaca;
- **Sem armazenamento do conteúdo** — prompts e respostas são descartados depois que a resposta é gerada, com duas ressalvas:
  - logs de erro e de observabilidade podem conter o conteúdo da requisição e são excluídos em até **30 dias**;
  - registros técnicos (IP, data/hora e contagem de tokens) ficam guardados por até **18 meses**, sem o conteúdo dos prompts e das respostas;
- **Processamento no Brasil** — os modelos com final `-br-sp` processam tudo em território brasileiro.

Detalhes na página de [Tratamento de Dados e Segurança](https://www.maritaca.ai/tratamento-de-dados/) da Maritaca.


---

## 🛠️ Construído com

- [Python 3](https://www.python.org) + [PyGObject](https://pygobject.gnome.org)
- [GTK4](https://gtk.org) + [Adwaita (libadwaita)](https://gnome.pages.gitlab.gnome.org/libadwaita/)
- [OpenRouter API](https://openrouter.ai/docs)
- [Maritaca AI API](https://docs.maritaca.ai/pt/api/comeco-rapido)

- Vibe Coding:
  Claude Sonnet foi usada para geração de código. O programa foi revisado e testado por humanos.
---

## 📄 Licença

Distribuído sob a licença [GPL-3.0](LICENSE).
