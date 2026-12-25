#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BUILD_DIR="$SCRIPT_DIR/build"
APP_NAME="SessionsBridge"
APP_BUNDLE="$BUILD_DIR/$APP_NAME.app"
CONTENTS="$APP_BUNDLE/Contents"
MACOS_DIR="$CONTENTS/MacOS"
RES_DIR="$CONTENTS/Resources"
APP_VERSION="${1:-0.2.1}"
BUILD_NUMBER="17"

rm -rf "$APP_BUNDLE"
mkdir -p "$MACOS_DIR" "$RES_DIR"

echo "1/5 Generating AppIcon.icns..."
swiftc "$SCRIPT_DIR/make_icon.swift" -o "$BUILD_DIR/make_icon"
"$BUILD_DIR/make_icon" "$RES_DIR/AppIcon.icns"
rm -f "$BUILD_DIR/make_icon"

echo "2/5 Bundling sessions_bridge engine into Resources..."
cp "$REPO_ROOT/sessions_bridge.py" "$RES_DIR/sessions_bridge.py"
cp -R "$REPO_ROOT/sessions_bridge" "$RES_DIR/sessions_bridge"

echo "3/5 Bundling standalone Python runtime..."
ARCH="$(uname -m)"
PBS_RELEASE="${PYTHON_STANDALONE_RELEASE:-20261215}"
PY_VER="${PYTHON_STANDALONE_VERSION:-3.14.11}"
case "$ARCH" in
  arm64|aarch64) PBS_TRIPLE="aarch64-apple-darwin" ;;
  x86_64)        PBS_TRIPLE="x86_64-apple-darwin" ;;
  *) echo "Unsupported macOS architecture: $ARCH" >&2; exit 1 ;;
esac

CACHE_DIR="$BUILD_DIR/cache"
mkdir -p "$CACHE_DIR"
PY_TARBALL_NAME="cpython-${PY_VER}-${PBS_TRIPLE}-install_only_stripped.tar.gz"
PY_TARBALL="${PYTHON_STANDALONE_TARBALL:-$CACHE_DIR/$PY_TARBALL_NAME}"
PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_RELEASE}/cpython-${PY_VER}%2B${PBS_RELEASE}-${PBS_TRIPLE}-install_only_stripped.tar.gz"

if [[ ! -f "$PY_TARBALL" ]] || ! tar -tzf "$PY_TARBALL" >/dev/null 2>&1; then
  echo "    Downloading $PY_TARBALL_NAME ($PBS_RELEASE)..."
  TMP_TAR="$PY_TARBALL.tmp"
  rm -f "$TMP_TAR"
  curl -fL --retry 3 -o "$TMP_TAR" "$PY_URL"
  tar -tzf "$TMP_TAR" >/dev/null
  mv "$TMP_TAR" "$PY_TARBALL"
fi

tar -xzf "$PY_TARBALL" -C "$RES_DIR"
PY_ROOT="$RES_DIR/python"
PY_SHORT="${PY_VER%.*}"
rm -rf \
  "$PY_ROOT/include" \
  "$PY_ROOT/share" \
  "$PY_ROOT/lib/libpython${PY_SHORT}"* \
  "$PY_ROOT/lib/libtcl"* \
  "$PY_ROOT/lib/tcl"* \
  "$PY_ROOT/lib/tk"* \
  "$PY_ROOT/lib/itcl"* \
  "$PY_ROOT/lib/thread"* \
  "$PY_ROOT/lib/pkgconfig" \
  "$PY_ROOT/lib/python${PY_SHORT}/ensurepip" \
  "$PY_ROOT/lib/python${PY_SHORT}/idlelib" \
  "$PY_ROOT/lib/python${PY_SHORT}/tkinter" \
  "$PY_ROOT/lib/python${PY_SHORT}/turtledemo" \
  "$PY_ROOT/lib/python${PY_SHORT}/turtle.py" \
  "$PY_ROOT/lib/python${PY_SHORT}/pydoc_data" \
  "$PY_ROOT/lib/python${PY_SHORT}/unittest" \
  "$PY_ROOT/lib/python${PY_SHORT}/test" \
  "$PY_ROOT/lib/python${PY_SHORT}/_pyrepl" \
  "$PY_ROOT/lib/python${PY_SHORT}/config-${PY_SHORT}-darwin" \
  "$PY_ROOT/lib/python${PY_SHORT}/site-packages/pip"* \
  "$PY_ROOT/lib/python${PY_SHORT}/lib-dynload/_tkinter"* \
  "$PY_ROOT/lib/python${PY_SHORT}/lib-dynload/_curses"* \
  "$PY_ROOT/lib/python${PY_SHORT}/lib-dynload/_xxtestfuzz"* \
  "$PY_ROOT/lib/python${PY_SHORT}/lib-dynload/_remote_debugging"* \
  "$PY_ROOT/bin/idle"* \
  "$PY_ROOT/bin/pip"* \
  "$PY_ROOT/bin/pydoc"* \
  "$PY_ROOT/bin/python3-config" \
  "$PY_ROOT/bin/python${PY_SHORT}-config"
find "$RES_DIR" -name "__pycache__" -type d -exec rm -rf {} +

echo "4/5 Compiling SwiftUI app..."
swiftc \
  -O \
  -parse-as-library \
  -target "${ARCH}-apple-macosx14.0" \
  -framework AppKit \
  -framework SwiftUI \
  -framework UniformTypeIdentifiers \
  "$SCRIPT_DIR"/Sources/*.swift \
  -o "$MACOS_DIR/$APP_NAME"

echo "5/5 Writing Info.plist and signing..."
cat > "$CONTENTS/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleExecutable</key>
  <string>SessionsBridge</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>com.manjain.sessions-bridge</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>Sessions Bridge</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${APP_VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${BUILD_NUMBER}</string>
  <key>LSMinimumSystemVersion</key>
  <string>14.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>SBGitHubRepo</key>
  <string>Man-Jain/sessions-bridge</string>
</dict>
</plist>
PLIST

find "$PY_ROOT" -type f \( -name "*.so" -o -name "*.dylib" -o -name "python${PY_SHORT}" \) -exec codesign --force --sign - {} \;
codesign --force --deep --sign - "$APP_BUNDLE" 2>/dev/null || true
echo "Built: $APP_BUNDLE"
