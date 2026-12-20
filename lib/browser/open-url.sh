#!/usr/bin/env bash
# URL を Windows の既定のブラウザで開く。colab drivemount に BROWSER=open-url.sh として渡す。
# Python の webbrowser は BROWSER を引数に分けないので、このフォルダーを PATH の先頭に足して名前で呼ばせる。
url="$1"
[[ -n "$url" ]] || exit 1
if command -v cmd.exe >/dev/null 2>&1; then
    cd /mnt/c 2>/dev/null || true
    exec cmd.exe /c start "" "${url//&/^&}" </dev/null >/dev/null 2>&1
fi
if command -v xdg-open >/dev/null 2>&1; then
    exec xdg-open "$url" </dev/null >/dev/null 2>&1
fi
exit 1
