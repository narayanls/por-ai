#!/bin/sh
# Executado pelo dpkg antes de remover o por-ai — e também antes de atualizar
# para uma versão nova, quando o after-install.sh da versão nova gera tudo
# de novo.
#
# Apaga o bytecode (.pyc) criado pelo after-install.sh. Esses arquivos não
# fazem parte do pacote, então o dpkg não os remove sozinho: sem isso, as
# pastas __pycache__ (e as próprias pastas do app) sobrariam no sistema.
if [ -d /usr/share/por-ai ]; then
    find /usr/share/por-ai -type d -name '__pycache__' -prune \
        -exec rm -rf {} + 2>/dev/null || true
fi
