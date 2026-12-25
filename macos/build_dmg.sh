#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD_DIR="$SCRIPT_DIR/build"
APP_NAME="SessionsBridge"
APP_BUNDLE="$BUILD_DIR/$APP_NAME.app"
VERSION="${1:-0.2.0}"
ARCH="$(uname -m)"
DMG_NAME="SessionsBridge-v${VERSION}-${ARCH}.dmg"
DMG_PATH="$BUILD_DIR/$DMG_NAME"
STAGING_DIR="$BUILD_DIR/dmg-staging"
VERIFY_MNT="$BUILD_DIR/dmg-verify-mnt"

# Always build a clean, freshly signed .app bundle before packaging
bash "$SCRIPT_DIR/build_app.sh" "$VERSION"

find "$APP_BUNDLE/Contents/Resources" -name "__pycache__" -type d -exec rm -rf {} +
xattr -cr "$APP_BUNDLE"
codesign --force --deep --sign - "$APP_BUNDLE"
codesign --verify --deep --strict --verbose=2 "$APP_BUNDLE"

rm -rf "$STAGING_DIR" "$DMG_PATH" "$VERIFY_MNT"
mkdir -p "$STAGING_DIR" "$VERIFY_MNT"

ditto "$APP_BUNDLE" "$STAGING_DIR/$APP_NAME.app"
ln -s /Applications "$STAGING_DIR/Applications"

hdiutil create \
  -volname "Sessions Bridge" \
  -srcfolder "$STAGING_DIR" \
  -ov \
  -format UDZO \
  "$DMG_PATH"

hdiutil attach -nobrowse -readonly -mountpoint "$VERIFY_MNT" "$DMG_PATH" >/dev/null
codesign --verify --deep --strict --verbose=2 "$VERIFY_MNT/$APP_NAME.app"
hdiutil detach "$VERIFY_MNT" >/dev/null || diskutil eject "$VERIFY_MNT" >/dev/null || true

rm -rf "$STAGING_DIR" "$VERIFY_MNT"
echo "Created & verified DMG: $DMG_PATH"
