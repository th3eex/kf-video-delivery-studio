#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WORKSPACE_ROOT="$(cd "$PROJECT_ROOT/.." && pwd)"
APP_NAME="K&F Video Delivery Studio.app"
APP_BUNDLE="$WORKSPACE_ROOT/$APP_NAME"
MODULE_CACHE="/tmp/swift_cache"
BUNDLE_BRAND=0

if [[ "${1:-}" == "--bundle-brand" ]]; then
  BUNDLE_BRAND=1
fi

# Read version & build from VERSION.json (Single Source of Truth)
APP_VERSION=$(python3 -c "import json; print(json.load(open('$PROJECT_ROOT/VERSION.json'))['version'])")
APP_BUILD=$(python3 -c "import json; print(json.load(open('$PROJECT_ROOT/VERSION.json'))['build'])")

mkdir -p "$PROJECT_ROOT/bin" "$MODULE_CACHE"

echo "[1/5] Compiling native CoreText subtitle engine (text-renderer)..."
swiftc -O -module-cache-path "$MODULE_CACHE" \
  "$SCRIPT_DIR/text_renderer.swift" \
  -o "$PROJECT_ROOT/bin/text-renderer"

echo "[2/5] Compiling native macOS AppKit/WKWebView desktop host..."
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

swiftc -O -module-cache-path "$MODULE_CACHE" \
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
cp "$PROJECT_ROOT/bin/text-renderer" "$EMBED_DIR/bin/text-renderer"
cp "$PROJECT_ROOT/VERSION.json" "$EMBED_DIR/VERSION.json"
cp "$PROJECT_ROOT/CHANGELOG.md" "$EMBED_DIR/CHANGELOG.md"
# Clean any __pycache__ inside the embedded bundle
find "$EMBED_DIR" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

if [[ "$BUNDLE_BRAND" -eq 1 && -d "$WORKSPACE_ROOT/K&F中英文视频LOGO" ]]; then
  echo "      Bundling K&F brand assets inside .app..."
  mkdir -p "$EMBED_DIR/brand_assets"
  cp -R "$WORKSPACE_ROOT/K&F中英文视频LOGO" "$EMBED_DIR/brand_assets/K&F中英文视频LOGO"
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
  <string>13.0</string>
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

# Touch bundle root so macOS Finder immediately refreshes the new K&F icon
touch "$APP_BUNDLE"
echo "DONE! Built shareable macOS app v$APP_VERSION (build $APP_BUILD) at: $APP_BUNDLE"
