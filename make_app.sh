#!/bin/bash
# 「Media Viewer.app」を作り直すスクリプト（Swift のネイティブアプリ。外部の依存なし）
#
#   ./make_app.sh            # このフォルダに Media Viewer.app を作る
#
# 中身: macapp/MediaViewer.swift を swiftc でビルドし、mediaviewer/（Python のサーバーと画面）を同梱する。
# アプリはリポジトリの隣に mediaviewer/ があればそちらを優先して使う（無ければ同梱のもの）。
set -euo pipefail
cd "$(dirname "$0")"
APP="Media Viewer.app"
WORK="$(mktemp -d)"  # 作業用（OS の一時フォルダ。古い .app もここへよける）

ARCH="$(uname -m)"
swiftc -O -swift-version 5 -target "$ARCH-apple-macos12.0" \
  -framework Cocoa -framework WebKit \
  macapp/MediaViewer.swift -o "$WORK/MediaViewer"

# アイコン
swiftc -swift-version 5 macapp/make_icon.swift -o "$WORK/make_icon"
"$WORK/make_icon" "$WORK/icon.png"
ICONSET="$WORK/AppIcon.iconset"
mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$WORK/icon.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) "$WORK/icon.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$WORK/AppIcon.icns"

# 組み立て（古い .app は一時フォルダへよけてから作り直す）
if [ -d "$APP" ]; then mv "$APP" "$WORK/old.app"; fi
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp macapp/Info.plist "$APP/Contents/Info.plist"
printf 'APPL????' > "$APP/Contents/PkgInfo"
cp "$WORK/MediaViewer" "$APP/Contents/MacOS/MediaViewer"
cp "$WORK/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
rsync -a --exclude '__pycache__' --exclude '*.pyc' mediaviewer "$APP/Contents/Resources/"

# ローカル用の簡易署名
codesign --force --deep --sign - "$APP" >/dev/null
# Finder / Dock / 右クリックメニューに知らせる
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" || true
/System/Library/CoreServices/pbs -update 2>/dev/null || true
echo "作成: $APP"
