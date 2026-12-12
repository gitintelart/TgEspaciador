#!/usr/bin/env bash
# Ejecuta todas las pruebas (sin token ni red externa).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

echo "== lógica pura =="
python3 tests/test_logic.py

echo
echo "== handlers =="
python3 tests/test_handlers.py

echo
echo "== integración (API de Telegram simulada) =="
python3 tests/test_e2e.py
