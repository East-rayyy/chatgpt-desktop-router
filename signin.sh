#!/bin/sh
# Browser and callback remain inside the disposable app container.
set -eu
umask 077
mkdir -p "$XDG_DATA_HOME/applications" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$CODEX_HOME"
if [ "${1:-}" = --sandbox-check ]; then
    exec /opt/google/chrome/chrome --headless --disable-setuid-sandbox --disable-gpu \
        --no-first-run --no-default-browser-check --disable-background-networking \
        --user-data-dir="$HOME/browser-test" --dump-dom chrome://sandbox
fi
cat > "$XDG_DATA_HOME/applications/lab-browser.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Lab Browser
Exec=/opt/google/chrome/chrome --disable-setuid-sandbox --disable-gpu --no-first-run --no-default-browser-check --user-data-dir=/home/lab/browser %U
MimeType=x-scheme-handler/http;x-scheme-handler/https;
EOF
cat > "$XDG_DATA_HOME/applications/lab-codex.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=ChatGPT Lab
Exec=/usr/lib/chatgpt/codex-launcher --disable-setuid-sandbox --disable-gpu --user-data-dir=/home/lab/chromium %U
MimeType=x-scheme-handler/codex;
EOF
cat > "$XDG_CONFIG_HOME/mimeapps.list" <<'EOF'
[Default Applications]
x-scheme-handler/http=lab-browser.desktop
x-scheme-handler/https=lab-browser.desktop
x-scheme-handler/codex=lab-codex.desktop
EOF
export BROWSER=lab-browser.desktop
ulimit -c 0
openbox >/dev/null 2>&1 &
wm=$!
trap 'kill "$wm" 2>/dev/null || true' EXIT
while ! wmctrl -m >/dev/null 2>&1; do kill -0 "$wm"; sleep 0.2; done
/usr/lib/chatgpt/codex-launcher --disable-setuid-sandbox --disable-gpu \
    --user-data-dir="$HOME/chromium" >/dev/null 2>&1
