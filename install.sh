#!/usr/bin/env sh
# LuxBot 1-Command Installer for macOS & Linux
# Usage: curl -fsSL https://raw.githubusercontent.com/LuxBot-CEX/LuxBot/main/install.sh | sh

set -eu

REPO_TAR_URL="${LUXBOT_ARCHIVE_URL:-https://github.com/LuxBot-CEX/LuxBot/archive/refs/heads/main.tar.gz}"
LUX_HOME="${LUXBOT_HOME:-$HOME/.luxbot}"
APP_DIR="$LUX_HOME/app"
BIN_DIR="${LUXBOT_BIN_DIR:-$HOME/.local/bin}"

printf "\nInstalling LuxBot (Local CEX Futures Execution Client)...\n"

PY_BIN=""
for cand in python3 python python3.13 python3.12 python3.11 python3.10; do
  if command -v "$cand" >/dev/null 2>&1; then
    resolved=$("$cand" -c 'import sys; print(sys.executable if sys.version_info >= (3, 10) else "")' 2>/dev/null || true)
    if [ -n "$resolved" ]; then
      PY_BIN="$resolved"
      break
    fi
  fi
done

if [ -z "$PY_BIN" ]; then
  printf "ERROR: Python 3.10 or newer is required.\n" >&2
  printf "Install Python 3.10+ (e.g. 'brew install python' or 'sudo apt install python3') and re-run.\n" >&2
  exit 1
fi

PY_VER=$("$PY_BIN" -c 'import platform; print(platform.python_version())')
printf "  Python   : %s (v%s)\n" "$PY_BIN" "$PY_VER"

TMP_DIR=$(mktemp -d 2>/dev/null || mktemp -d -t 'luxbot')
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

ARCHIVE="$TMP_DIR/luxbot.tar.gz"
printf "  Download : %s\n" "$REPO_TAR_URL"
if command -v curl >/dev/null 2>&1; then
  curl -fsSL "$REPO_TAR_URL" -o "$ARCHIVE"
elif command -v wget >/dev/null 2>&1; then
  wget -qO "$ARCHIVE" "$REPO_TAR_URL"
else
  "$PY_BIN" -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$REPO_TAR_URL" "$ARCHIVE"
fi

mkdir -p "$APP_DIR" "$BIN_DIR" "$LUX_HOME/bin"

"$PY_BIN" - "$ARCHIVE" "$TMP_DIR/unz" "$APP_DIR" <<'PY_EXTRACT'
import os
import shutil
import sys
import tarfile
from pathlib import Path

archive_path, unz_dir, app_dir = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
unz_dir.mkdir(parents=True, exist_ok=True)

with tarfile.open(archive_path, "r:gz") as tf:
    for member in tf.getmembers():
        dest = (unz_dir / member.name).resolve()
        if not str(dest).startswith(str(unz_dir.resolve())):
            raise RuntimeError(f"Unsafe path in archive: {member.name}")
    try:
        tf.extractall(unz_dir, filter="data")
    except TypeError:
        tf.extractall(unz_dir)

roots = [p for p in unz_dir.iterdir() if p.is_dir()]
if not roots or not (roots[0] / "luxbot" / "__init__.py").is_file():
    raise RuntimeError("Archive missing luxbot package")

src_root = roots[0]
target_pkg = app_dir / "luxbot"
if target_pkg.exists():
    shutil.rmtree(target_pkg)
shutil.copytree(src_root / "luxbot", target_pkg)

for meta in ("README.md", "LICENSE", "SECURITY.md", "pyproject.toml", "config.example.json"):
    mpath = src_root / meta
    if mpath.is_file():
        shutil.copy2(mpath, app_dir / meta)
PY_EXTRACT

for shim in "$BIN_DIR/luxbot" "$LUX_HOME/bin/luxbot"; do
  cat >"$shim" <<EOF
#!/usr/bin/env sh
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export PYTHONPATH="$APP_DIR"
exec "$PY_BIN" -m luxbot "\$@"
EOF
  chmod 755 "$shim"
done

PATH_ADDED=0
case ":${PATH:-}:" in
  *":$BIN_DIR:"*) ;;
  *)
    if [ "${LUXBOT_NO_PATH:-0}" != "1" ]; then
      for rc in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.profile"; do
        if [ -f "$rc" ]; then
          if ! grep -F "$BIN_DIR" "$rc" >/dev/null 2>&1; then
            printf '\nexport PATH="%s:$PATH"\n' "$BIN_DIR" >>"$rc"
            PATH_ADDED=1
          fi
        fi
      done
    fi
    ;;
esac

INSTALLED_VER=$("$BIN_DIR/luxbot" --version)
printf "\n=============================================================\n"
printf "  LuxBot installed successfully! (%s)\n" "$INSTALLED_VER"
printf "  App Path : %s\n" "$APP_DIR"
printf "  Launcher : %s/luxbot\n" "$BIN_DIR"
printf "=============================================================\n"
if [ "$PATH_ADDED" = "1" ]; then
  printf "Reload your shell or run:  export PATH=\"%s:\$PATH\"\n" "$BIN_DIR"
fi
printf "Run 'luxbot' to launch ('/' for commands, '/lang' for EN/VI).\n\n"
