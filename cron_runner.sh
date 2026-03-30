#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -x "$PROJECT_DIR/venv/bin/python" ]; then
  PYTHON="$PROJECT_DIR/venv/bin/python"
elif [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
  PYTHON="$PROJECT_DIR/.venv/bin/python"
else
  echo "ERROR: virtualenv python not found. Expected:"
  echo "  $PROJECT_DIR/venv/bin/python"
  echo "  or $PROJECT_DIR/.venv/bin/python"
  exit 1
fi

LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"

echo "=== $(date '+%Y-%m-%d %H:%M:%S') Start pb_importer ==="
cd "$PROJECT_DIR"
"$PYTHON" pb_importer.py
echo "=== pb_importer done ==="

echo "=== $(date '+%Y-%m-%d %H:%M:%S') Start egrul_sync_missing_from_companies ==="
"$PYTHON" egrul_sync_missing_from_companies.py --headless
echo "=== egrul_sync_missing_from_companies done ==="

echo "=== $(date '+%Y-%m-%d %H:%M:%S') Start egrul_pdf_extractor ==="
"$PYTHON" egrul_pdf_extractor.py
echo "=== egrul_pdf_extractor done ==="

echo "=== $(date '+%Y-%m-%d %H:%M:%S') All done ==="
