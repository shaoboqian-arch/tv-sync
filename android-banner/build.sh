#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_APK="${1:-$ROOT_DIR/build/tv-banner.apk}"

SDK_DIR="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
if [[ -z "$SDK_DIR" || ! -d "$SDK_DIR" ]]; then
  for cand in /usr/local/lib/android/sdk "$HOME/Android/Sdk"; do
    if [[ -d "$cand" ]]; then
      SDK_DIR="$cand"
      break
    fi
  done
fi
if [[ -z "$SDK_DIR" || ! -d "$SDK_DIR" ]]; then
  echo "Android SDK not found (set ANDROID_HOME or ANDROID_SDK_ROOT)." >&2
  exit 1
fi

BUILD_TOOLS="$(ls -1d "$SDK_DIR"/build-tools/* 2>/dev/null | sort -V | tail -n1 || true)"
PLATFORM_DIR="$(ls -1d "$SDK_DIR"/platforms/android-* 2>/dev/null | sort -V | tail -n1 || true)"
if [[ -z "$BUILD_TOOLS" || -z "$PLATFORM_DIR" ]]; then
  echo "Missing build-tools or platforms in $SDK_DIR" >&2
  exit 1
fi

PLATFORM_JAR="$PLATFORM_DIR/android.jar"
echo "Using build-tools: $BUILD_TOOLS"
echo "Using platform:    $PLATFORM_JAR"

WORK_DIR="$ROOT_DIR/build/tmp"
rm -rf "$WORK_DIR"
mkdir -p "$WORK_DIR/obj" "$WORK_DIR/dex" "$(dirname "$OUT_APK")"

"$BUILD_TOOLS/aapt2" link \
  -I "$PLATFORM_JAR" \
  --manifest "$ROOT_DIR/AndroidManifest.xml" \
  -o "$WORK_DIR/unaligned.apk"

mapfile -t JAVA_FILES < <(find "$ROOT_DIR/src" -name '*.java')
javac -source 8 -target 8 -encoding UTF-8 \
  -bootclasspath "$PLATFORM_JAR" \
  -d "$WORK_DIR/obj" \
  "${JAVA_FILES[@]}"

mapfile -t CLASS_FILES < <(find "$WORK_DIR/obj" -name '*.class')
"$BUILD_TOOLS/d8" --min-api 21 --lib "$PLATFORM_JAR" --output "$WORK_DIR/dex" "${CLASS_FILES[@]}"

(cd "$WORK_DIR/dex" && zip -q "$WORK_DIR/unaligned.apk" classes.dex)

"$BUILD_TOOLS/zipalign" -f 4 "$WORK_DIR/unaligned.apk" "$WORK_DIR/aligned.apk"

KEYSTORE="$ROOT_DIR/debug.keystore"
if [[ ! -f "$KEYSTORE" ]]; then
  keytool -genkeypair -noprompt \
    -keystore "$KEYSTORE" \
    -alias tvsync \
    -keyalg RSA -keysize 2048 -validity 10000 \
    -storepass android -keypass android \
    -dname "CN=TVSync,O=TVSync,C=CN"
fi

"$BUILD_TOOLS/apksigner" sign \
  --ks "$KEYSTORE" \
  --ks-pass pass:android \
  --key-pass pass:android \
  --v1-signing-enabled true \
  --v2-signing-enabled true \
  --out "$OUT_APK" \
  "$WORK_DIR/aligned.apk"

"$BUILD_TOOLS/aapt2" dump badging "$OUT_APK" | head -n 5
"$BUILD_TOOLS/apksigner" verify --verbose "$OUT_APK"
ls -lh "$OUT_APK"
