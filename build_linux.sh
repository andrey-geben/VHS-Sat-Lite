#!/usr/bin/env bash
# Reproducible Ubuntu x86_64 release build: PyInstaller onedir + tar.gz + sha256.
# Run on the target Linux family. FFmpeg is taken from PATH on Linux; the APK is
# included in downloads/ when present (same convention as build.ps1).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PY="${PYTHON:-}"
if [[ -z "$PY" ]]; then
  if [[ -x ".venv/bin/python" ]]; then PY=".venv/bin/python"; else PY="python3"; fi
fi
if ! "$PY" -m PyInstaller --version >/dev/null 2>&1; then
  echo "PyInstaller не установлен. Создайте venv: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pyinstaller" >&2
  exit 1
fi

VERSION="$("$PY" -c 'import re,pathlib; s=pathlib.Path("config.py").read_text(encoding="utf-8"); print(re.search(r"\"about\"\s*:\s*\{[\s\S]*?\"version\"\s*:\s*\"([^\"]+)\"", s).group(1))')"
NAME="VHS-Sat-Lite-${VERSION}-ubuntu-x86_64"
echo "=== Ubuntu x86_64 release: $NAME ==="
rm -rf build/linux-release "dist/$NAME" "dist/$NAME.tar.gz" "dist/$NAME.tar.gz.sha256"
"$PY" -m PyInstaller --noconfirm --clean \
  --distpath dist/linux-release --workpath build/linux-release VHS-Sat-Lite.spec

mv "dist/linux-release/VHS-Sat-Lite" "dist/$NAME"
mkdir -p "dist/$NAME/data/hls" "dist/$NAME/data/pip" "dist/$NAME/logs" "dist/$NAME/downloads"
cp README.md CHANGELOG.md config.example.yaml LICENSE "dist/$NAME/"
if compgen -G "downloads/*.apk" >/dev/null; then
  cp downloads/*.apk "dist/$NAME/downloads/"
fi
cat > "dist/$NAME/README-LINUX.txt" <<'EOF'
VHS-Sat-Lite for Ubuntu x86_64 (portable PyInstaller onedir)

1. sudo apt install ffmpeg      # if ffmpeg/ffprobe are not installed
2. ./VHS-Sat-Lite
3. Open http://localhost:8300 and create the admin (password >= 6 characters).

Admin: http://localhost:8300    Viewer/API: http://localhost:8301
The APK for Android TV, when included, is in downloads/ and served at /download.
The onedir build bundles Python and dependencies; config.yaml, data and logs are
created next to the executable. Run as an unprivileged service user under systemd.
Set WorkingDirectory to this folder and ExecStart to this folder/VHS-Sat-Lite.
EOF

tar -C dist -czf "dist/$NAME.tar.gz" "$NAME"
(cd dist && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256")
ls -lh "dist/$NAME.tar.gz" "dist/$NAME.tar.gz.sha256"
cat "dist/$NAME.tar.gz.sha256"
