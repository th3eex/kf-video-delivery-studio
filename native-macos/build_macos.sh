#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WORKSPACE_ROOT="$(cd "$PROJECT_ROOT/.." && pwd)"
APP_NAME="K&F Video Delivery Studio.app"
APP_BUNDLE="$WORKSPACE_ROOT/$APP_NAME"
MODULE_CACHE="/tmp/swift_cache"
BUNDLE_BRAND=0
MAKE_RELEASE_ZIP=0
MAKE_UPDATE_ZIP=0

for arg in "$@"; do
  case "$arg" in
    --bundle-brand)   BUNDLE_BRAND=1 ;;
    --release-zip)    MAKE_RELEASE_ZIP=1 ;;
    --release-update) MAKE_UPDATE_ZIP=1 ;;
  esac
done

# Read version & build from VERSION.json (Single Source of Truth)
APP_VERSION=$(python3 -c "import json; print(json.load(open('$PROJECT_ROOT/VERSION.json'))['version'])")
APP_BUILD=$(python3 -c "import json; print(json.load(open('$PROJECT_ROOT/VERSION.json'))['build'])")

mkdir -p "$PROJECT_ROOT/bin" "$MODULE_CACHE"

MIN_MACOS_TARGET="arm64-apple-macos12.0"

echo "[1/5] Compiling native CoreText subtitle engine (text-renderer, min macOS 12.0)..."
swiftc -O -target "$MIN_MACOS_TARGET" -module-cache-path "$MODULE_CACHE" \
  "$SCRIPT_DIR/text_renderer.swift" \
  -o "$PROJECT_ROOT/bin/text-renderer"

echo "[2/5] Compiling native macOS AppKit/WKWebView desktop host (min macOS 12.0)..."
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

swiftc -O -target "$MIN_MACOS_TARGET" -module-cache-path "$MODULE_CACHE" \
  "$SCRIPT_DIR/app_main.swift" \
  -framework AppKit -framework WebKit -framework UserNotifications \
  -o "$APP_BUNDLE/Contents/MacOS/KFVideoDeliveryStudio"

echo "[3/5] Installing K&F native AppIcon.icns..."
if [[ -f "$PROJECT_ROOT/assets/AppIcon.icns" ]]; then
  cp "$PROJECT_ROOT/assets/AppIcon.icns" "$APP_BUNDLE/Contents/Resources/AppIcon.icns"
fi

echo "[4/5] Embedding self-contained engine, UI, version manifest & renderer for team sharing..."
EMBED_DIR="$APP_BUNDLE/Contents/Resources/kf-delivery-studio"
rm -rf "$EMBED_DIR"
mkdir -p "$EMBED_DIR/bin"
cp -R "$PROJECT_ROOT/engine" "$EMBED_DIR/engine"
cp -R "$PROJECT_ROOT/ui" "$EMBED_DIR/ui"
cp -X "$PROJECT_ROOT/bin/text-renderer" "$EMBED_DIR/bin/text-renderer"
if [[ -x "$PROJECT_ROOT/bin/ffmpeg" ]]; then
  echo "      Bundling standalone static arm64 ffmpeg inside .app (zero Homebrew required)..."
  cp -X "$PROJECT_ROOT/bin/ffmpeg" "$EMBED_DIR/bin/ffmpeg"
  chmod 755 "$EMBED_DIR/bin/ffmpeg"
fi
if [[ -x "$PROJECT_ROOT/bin/ffprobe" ]]; then
  echo "      Bundling standalone static arm64 ffprobe inside .app (zero Homebrew required)..."
  cp -X "$PROJECT_ROOT/bin/ffprobe" "$EMBED_DIR/bin/ffprobe"
  chmod 755 "$EMBED_DIR/bin/ffprobe"
fi
cp "$PROJECT_ROOT/VERSION.json" "$EMBED_DIR/VERSION.json"
cp "$PROJECT_ROOT/CHANGELOG.md" "$EMBED_DIR/CHANGELOG.md"
# Clean any __pycache__ inside the embedded bundle
find "$EMBED_DIR" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

if [[ "$BUNDLE_BRAND" -eq 1 && -d "$WORKSPACE_ROOT/K&F中英文视频LOGO" ]]; then
  echo "      Bundling K&F brand assets inside .app..."
  mkdir -p "$EMBED_DIR/brand_assets"
  cp -RX "$WORKSPACE_ROOT/K&F中英文视频LOGO" "$EMBED_DIR/brand_assets/K&F中英文视频LOGO"
fi

echo "[5/5] Writing Info.plist (v$APP_VERSION / build $APP_BUILD)..."
cat > "$APP_BUNDLE/Contents/Info.plist" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>K&amp;F Video Delivery Studio</string>
  <key>CFBundleDisplayName</key>
  <string>K&amp;F Video Delivery Studio</string>
  <key>CFBundleIdentifier</key>
  <string>com.kfconcept.video-delivery-studio</string>
  <key>CFBundleVersion</key>
  <string>$APP_BUILD</string>
  <key>CFBundleShortVersionString</key>
  <string>$APP_VERSION</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleExecutable</key>
  <string>KFVideoDeliveryStudio</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
</dict>
</plist>
EOF

# Ad-hoc sign so macOS Gatekeeper / Apple Silicon runs cleanly without binary integrity warnings
codesign --force --deep --sign - "$APP_BUNDLE" 2>/dev/null || true

# Touch bundle root so macOS Finder immediately refreshes the new K&F icon
touch "$APP_BUNDLE"
echo "DONE! Built shareable macOS app v$APP_VERSION (build $APP_BUILD) at: $APP_BUNDLE"

if [[ "$MAKE_RELEASE_ZIP" -eq 1 ]]; then
  RELEASE_DIR="$WORKSPACE_ROOT/发布包"
  mkdir -p "$RELEASE_DIR"
  TAG_SUFFIX=""
  [[ "$BUNDLE_BRAND" -eq 1 ]] && TAG_SUFFIX="_全量版"
  ZIP_PATH="$RELEASE_DIR/K&F_Video_Delivery_Studio_v${APP_VERSION}${TAG_SUFFIX}.zip"
  STAGE_ROOT="/tmp/kf_release_stage_root"
  STAGE_DIR="$STAGE_ROOT/K&F_Video_Delivery_Studio_v${APP_VERSION}"
  rm -rf "$STAGE_ROOT" "$ZIP_PATH"
  mkdir -p "$STAGE_DIR"
  cp -RX "$APP_BUNDLE" "$STAGE_DIR/$APP_NAME"
  cat > "$STAGE_DIR/同事安装与使用说明.txt" << 'README_EOF'
K&F Video Delivery Studio — 团队安装说明
========================================

一、安装步骤（首次约 1 分钟）
1. 将「K&F Video Delivery Studio.app」拖入「应用程序（Applications）」文件夹。
2. 首次打开若 macOS 提示“无法验证开发者”或“已损坏”：
   - 方法 A：右键点击 App → 选择「打开」→ 弹窗中再点一次「打开」；
   - 方法 B：打开「终端」运行：
     xattr -cr "/Applications/K&F Video Delivery Studio.app"
     然后直接双击打开即可。

二、开箱即用说明（无需安装 Homebrew / FFmpeg）
1. FFmpeg & FFprobe（已内置）：本全量包已完整内置独立静态版 FFmpeg 9.1 与 FFprobe（支持 Apple Silicon 硬件加速），同事电脑无需安装 Homebrew 或配置任何命令行依赖，双击即用。
2. 品牌角标与片尾（已内置）：已内置 K&F 全套中英文角标、片尾及 AI 标识，成品默认输出到桌面「K&F交付输出」文件夹（可在左下角「⚙ 偏好设置」修改）。
3. 字体（推荐）：建议本机安装团队标准字体（思源黑体 Source Han Sans CN、Montserrat、Noto Sans JP），以获得与 FCP 一致的字幕视觉效果。
4. 在线自动更新：以后有新版本时，点软件左下角版本号 /「检查更新」即可一键升级（自动保留内置 FFmpeg 与品牌素材）。

三、反馈与排查
如遇任何报错，点左下角「⌘ 运行日志」→「复制诊断日志」，直接发给维护人即可快速定位。
README_EOF

  echo "[+] Creating team distribution archive: $ZIP_PATH"
  ditto -c -k --sequesterRsrc --keepParent "$STAGE_DIR" "$ZIP_PATH" 2>/dev/null || \
    (cd "$STAGE_ROOT" && zip -qry "$ZIP_PATH" "K&F_Video_Delivery_Studio_v${APP_VERSION}")
  rm -rf "$STAGE_ROOT"
  echo "RELEASE ARCHIVE READY: $ZIP_PATH ($(du -sh "$ZIP_PATH" | awk '{print $1}'))"
fi

if [[ "$MAKE_UPDATE_ZIP" -eq 1 ]]; then
  RELEASE_DIR="$WORKSPACE_ROOT/发布包"
  mkdir -p "$RELEASE_DIR"
  UPD_NAME="kf-studio-update-v${APP_VERSION}.zip"
  UPD_ZIP="$RELEASE_DIR/$UPD_NAME"
  UPD_STAGE="/tmp/kf_update_pkg_stage"
  rm -rf "$UPD_STAGE" "$UPD_ZIP"
  mkdir -p "$UPD_STAGE/kf-delivery-studio/bin" "$UPD_STAGE/app_meta"

  cp -RX "$PROJECT_ROOT/engine" "$UPD_STAGE/kf-delivery-studio/engine"
  cp -RX "$PROJECT_ROOT/ui" "$UPD_STAGE/kf-delivery-studio/ui"
  cp -X "$PROJECT_ROOT/bin/text-renderer" "$UPD_STAGE/kf-delivery-studio/bin/text-renderer"
  cp -X "$PROJECT_ROOT/VERSION.json" "$UPD_STAGE/kf-delivery-studio/VERSION.json"
  cp -X "$PROJECT_ROOT/CHANGELOG.md" "$UPD_STAGE/kf-delivery-studio/CHANGELOG.md"
  find "$UPD_STAGE" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

  cp -X "$APP_BUNDLE/Contents/MacOS/KFVideoDeliveryStudio" "$UPD_STAGE/app_meta/KFVideoDeliveryStudio"
  cp -X "$APP_BUNDLE/Contents/Info.plist" "$UPD_STAGE/app_meta/Info.plist"
  [[ -f "$APP_BUNDLE/Contents/Resources/AppIcon.icns" ]] && cp -X "$APP_BUNDLE/Contents/Resources/AppIcon.icns" "$UPD_STAGE/app_meta/AppIcon.icns"

  (cd "$UPD_STAGE" && zip -qry "$UPD_ZIP" kf-delivery-studio app_meta)
  rm -rf "$UPD_STAGE"

  SHA=$(shasum -a 256 "$UPD_ZIP" | awk '{print $1}')
  python3 -c "
import json, os
v = json.load(open('$PROJECT_ROOT/VERSION.json', encoding='utf-8'))
latest_cl = (v.get('changelog') or [{}])[0].get('highlights', [])
manifest = {
    'version': v['version'],
    'build': v['build'],
    'release_date': v['release_date'],
    'asset_name': '$UPD_NAME',
    'size': os.path.getsize('$UPD_ZIP'),
    'sha256': '$SHA',
    'changelog': latest_cl,
}
open('$RELEASE_DIR/latest.json', 'w', encoding='utf-8').write(json.dumps(manifest, ensure_ascii=False, indent=2))
"
  echo "INCREMENTAL UPDATE READY: $UPD_ZIP ($(du -sh "$UPD_ZIP" | awk '{print $1}')) | sha256=${SHA[1,16]}..."
  echo "MANIFEST READY: $RELEASE_DIR/latest.json"
fi
