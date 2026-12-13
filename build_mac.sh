#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

python3 -m pip install --upgrade -r requirements.txt
python3 -m PyInstaller \
  --noconfirm \
  --clean \
  --windowed \
  --name "Abdita" \
  --copy-metadata apple_compress \
  --recursive-copy-metadata pymobiledevice3 \
  --collect-submodules pymobiledevice3 \
  --collect-submodules webview \
  main.py

cat <<'DONE'

Build complete.
The macOS app bundle is in: dist/Abdita.app
DONE
