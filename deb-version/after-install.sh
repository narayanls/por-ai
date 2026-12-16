#!/bin/sh
# Executado pelo dpkg após instalar o por-ai.
chmod 755 /usr/bin/por-ai /usr/share/por-ai/main.py

# Gera o bytecode (.pyc) com o Python DESTA máquina. Sem ele, o Python
# recompila todos os módulos do app a cada abertura (~0,1 s), porque
# /usr/share/por-ai pertence ao root e o cache não pode ser gravado lá quando
# o app roda como usuário comum. É feito aqui, e não ao montar o .deb, porque
# a versão do Python de quem instala pode ser diferente da de quem empacota.
# Os __pycache__ são apagados em before-remove.sh. Uma falha aqui não impede
# a instalação: o app só abre um pouco mais devagar.
if command -v python3 >/dev/null 2>&1; then
    python3 -m compileall -q -f --invalidation-mode checked-hash \
        /usr/share/por-ai >/dev/null 2>&1 || true
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications
fi

if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
fi
