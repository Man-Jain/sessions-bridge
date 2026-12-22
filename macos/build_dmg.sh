#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD_DIR="$SCRIPT_DIR/build"
APP_NAME="SessionsBridge"
APP_BUNDLE="$BUILD_DIR/$APP_NAME.app"
VERSION="${1:-0.1.0}"
ARCH="$(uname -m)"
DMG_NAME="SessionsBridge-v${VERSION}-${ARCH}.dmg"
DMG_PATH="$BUILD_DIR/$DMG_NAME"
STAGING_DIR="$BUILD_DIR/dmg-staging"

if [[ ! -d "$APP_BUNDLE" ]]; then
  bash "$SCRIPT_DIR/build_app.sh"
fi

rm -rf "$STAGING_DIR" "$DMG_PATH"
mkdir -p "$STAGING_DIR"

cp -R "$APP_BUNDLE" "$STAGING_DIR/$APP_NAME.app"
ln -s /Applications "$STAGING_DIR/Applications"

hdiutil create \
  -volname "Sessions Bridge" \
  -srcfolder "$STAGING_DIR" \
  -ov \
  -format UDZO \
  "$DMG_PATH"

rm -rf "$STAGING_DIR"
echo "Created DMG: $DMG_PATH"
