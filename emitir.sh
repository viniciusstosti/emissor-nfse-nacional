#!/usr/bin/env bash
# Atalho para macOS e Linux: prepara o ambiente Python (na primeira vez ou quando
# requirements.txt mudar) e roda o emissor. Todos os argumentos são repassados.
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 não encontrado. Instale o Python 3.9 ou mais novo: https://www.python.org/downloads/" >&2
  exit 1
fi

if [ ! -d .venv ]; then
  echo "Preparando o ambiente Python (só na primeira vez)..."
  python3 -m venv .venv
fi
if ! cmp -s requirements.txt .venv/requirements.instalado 2>/dev/null; then
  echo "Instalando dependências..."
  .venv/bin/python -m pip install --quiet --upgrade pip
  .venv/bin/python -m pip install --quiet -r requirements.txt
  cp requirements.txt .venv/requirements.instalado
fi

exec .venv/bin/python emitir_nfse.py "$@"
