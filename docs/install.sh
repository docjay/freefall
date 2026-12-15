#!/bin/sh
# Install Freefall, the open-source voice and screen agent, in one line:
#
#   curl -fsSL https://walidboulanouar.github.io/freefall/install.sh | sh
#
# macOS 14+: downloads Freefall-macOS.dmg from the latest release of
# https://github.com/walidboulanouar/freefall, checks it against SHA256SUMS from the same release,
# checks the app's code signature and asks Gatekeeper whether a Developer ID
# signed and Apple notarized it (curl downloads skip Gatekeeper otherwise),
# copies Freefall.app to /Applications (or ~/Applications when /Applications
# is not writable), and opens it. A build that is not notarized installs only
# with FREEFALL_ALLOW_UNNOTARIZED=1.
# Linux: puts the AppImage in ~/.local/bin/freefall after the same check.
# Windows: prints the MSI link.
#
# A checksum that is missing or does not match stops the script before
# anything is mounted or installed; a broken or unvouched signature stops it
# before anything is replaced. It never uses sudo.
#
# Optional settings (environment):
#   FREEFALL_INSTALL_DIR   where Freefall.app (macOS) or freefall (Linux) goes
#   FREEFALL_NO_OPEN=1     do not open the app when done
#   FREEFALL_ALLOW_UNNOTARIZED=1   install a macOS build that Gatekeeper does
#                          not accept (ad-hoc signed), clearing its quarantine
#   FREEFALL_RELEASE_URL   fetch release files from here instead (mirrors, tests)
#   FREEFALL_OS, FREEFALL_ARCH   override uname (tests)
set -eu

REPO='walidboulanouar/freefall'
DMG_NAME=Freefall-macOS.dmg
APPIMAGE_NAME=Freefall-linux-x86_64.AppImage
MSI_NAME=Freefall-windows-x64.msi
SUMS_NAME=SHA256SUMS

TMP=""
MNT=""
STAGE=""
UNVOUCHED=0

say() { printf '%s\n' "$*"; }
fail() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

cleanup() {
  if [ -n "$MNT" ]; then
    hdiutil detach -quiet "$MNT" >/dev/null 2>&1 || hdiutil detach -force -quiet "$MNT" >/dev/null 2>&1 || true
  fi
  if [ -n "$STAGE" ]; then rm -rf "$STAGE"; fi
  if [ -n "$TMP" ]; then rm -rf "$TMP"; fi
}

release_base() {
  if [ -n "${FREEFALL_RELEASE_URL:-}" ]; then
    BASE=${FREEFALL_RELEASE_URL%/}
    return
  fi
  case "$REPO" in
    *'{{'*) fail "this is the unrendered template of the installer; use the one-liner from the README" ;;
  esac
  BASE="https://github.com/$REPO/releases/latest/download"
}

# fetch <url> <file>: HTTPS only (file:// for a local mirror), redirects HTTPS only.
fetch() {
  curl -fsSL --proto '=https,file' --proto-redir '=https' --retry 2 -o "$2" "$1" \
    || fail "could not download $1 (is there a release with this file yet?)"
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    echo "none"
  fi
}

# verify <file> <name>: the file's SHA-256 must equal the line for <name> in SHA256SUMS.
verify() {
  expected=$(awk -v n="$2" '{ f = $2; sub(/^\*/, "", f); if (f == n) { print tolower($1); exit } }' "$TMP/$SUMS_NAME")
  [ -n "$expected" ] || fail "$2 is not listed in $SUMS_NAME; nothing was installed"
  case "$expected" in
    *[!0-9a-f]*) fail "$SUMS_NAME has a malformed line for $2; nothing was installed" ;;
  esac
  [ "${#expected}" -eq 64 ] || fail "$SUMS_NAME has a malformed line for $2; nothing was installed"
  actual=$(sha256_of "$1")
  [ "$actual" != "none" ] || fail "need sha256sum or shasum to check the download; nothing was installed"
  [ "$actual" = "$expected" ] || fail "checksum mismatch for $2 (expected $expected, got $actual); nothing was installed"
  say "Checksum OK ($2)"
}

download_checked() {
  TMP=$(mktemp -d "${TMPDIR:-/tmp}/freefall-install.XXXXXX")
  say "Downloading $1"
  fetch "$BASE/$SUMS_NAME" "$TMP/$SUMS_NAME"
  fetch "$BASE/$1" "$TMP/$1"
  verify "$TMP/$1" "$1"
}

# check_app <app>: SHA256SUMS comes from the same release as the app, so it
# only proves the download is intact. This asks Apple's question too.
check_app() {
  codesign --verify --deep --strict "$1" 2>/dev/null \
    || fail "Freefall.app's code signature is missing or broken; nothing was installed"
  if spctl --assess --type execute "$1" 2>/dev/null; then
    say "Gatekeeper OK (Developer ID signed and notarized)"
    UNVOUCHED=0
    return
  fi
  [ "${FREEFALL_ALLOW_UNNOTARIZED:-0}" = 1 ] \
    || fail "this Freefall.app is not notarized by Apple, so macOS cannot vouch for who built it. Nothing was installed. Install it anyway with FREEFALL_ALLOW_UNNOTARIZED=1 only if you trust this release."
  say "warning: installing a Freefall.app that is not notarized (FREEFALL_ALLOW_UNNOTARIZED=1)"
  UNVOUCHED=1
}

install_macos() {
  ver=$(sw_vers -productVersion 2>/dev/null || echo 0)
  major=${ver%%.*}
  [ "$major" -ge 14 ] 2>/dev/null || fail "Freefall needs macOS 14 or newer (this Mac has $ver)."
  command -v hdiutil >/dev/null 2>&1 || fail "hdiutil not found"

  if [ -n "${FREEFALL_INSTALL_DIR:-}" ]; then
    DEST=$FREEFALL_INSTALL_DIR
  elif [ -w /Applications ]; then
    DEST=/Applications
  else
    DEST="$HOME/Applications"
    say "/Applications is not writable for this user, installing to $DEST"
  fi

  download_checked "$DMG_NAME"

  MNT="$TMP/mnt"
  mkdir "$MNT"
  hdiutil attach -nobrowse -readonly -noautoopen -quiet -mountpoint "$MNT" "$TMP/$DMG_NAME" \
    || fail "could not open $DMG_NAME"
  [ -d "$MNT/Freefall.app" ] || fail "Freefall.app is not in $DMG_NAME"

  mkdir -p "$DEST" || fail "cannot create $DEST"
  [ -w "$DEST" ] || fail "cannot write to $DEST"
  STAGE="$DEST/.Freefall.app.installing"
  rm -rf "$STAGE"
  ditto "$MNT/Freefall.app" "$STAGE" || fail "could not copy Freefall.app to $DEST"
  hdiutil detach -quiet "$MNT" >/dev/null 2>&1 || hdiutil detach -force -quiet "$MNT" >/dev/null 2>&1 || true
  MNT=""
  check_app "$STAGE"

  if [ -e "$DEST/Freefall.app" ]; then
    rm -rf "$DEST/Freefall.app" || fail "could not replace $DEST/Freefall.app"
  fi
  mv "$STAGE" "$DEST/Freefall.app" || fail "could not move Freefall.app into $DEST"
  STAGE=""
  if [ "$UNVOUCHED" = 1 ]; then
    # The user opted in: only this app, after its checksum and signature checks.
    xattr -dr com.apple.quarantine "$DEST/Freefall.app" 2>/dev/null || true
  fi
  say "Installed $DEST/Freefall.app"

  if pgrep -x Freefall >/dev/null 2>&1; then
    say "Freefall is running: quit it from the menu bar and open it again to use this version."
  fi
  if [ "${FREEFALL_NO_OPEN:-0}" != 1 ]; then
    open "$DEST/Freefall.app" || say "Open it from $DEST."
  fi
}

install_linux() {
  arch=${FREEFALL_ARCH:-$(uname -m)}
  case "$arch" in
    x86_64 | amd64) ;;
    *) fail "the Linux build is for x86_64; this machine is $arch" ;;
  esac
  DEST=${FREEFALL_INSTALL_DIR:-"$HOME/.local/bin"}

  download_checked "$APPIMAGE_NAME"

  mkdir -p "$DEST" || fail "cannot create $DEST"
  chmod 755 "$TMP/$APPIMAGE_NAME"
  mv "$TMP/$APPIMAGE_NAME" "$DEST/freefall" || fail "could not write $DEST/freefall"
  say "Installed $DEST/freefall"
  case ":$PATH:" in
    *":$DEST:"*) say "Run: freefall" ;;
    *) say "Run: $DEST/freefall (or add $DEST to your PATH)" ;;
  esac
}

main() {
  trap cleanup EXIT
  trap 'exit 130' INT TERM
  command -v curl >/dev/null 2>&1 || fail "curl not found"
  release_base
  os=${FREEFALL_OS:-$(uname -s)}
  case "$os" in
    Darwin | darwin) install_macos ;;
    Linux | linux) install_linux ;;
    MINGW* | MSYS* | CYGWIN* | Windows* | windows)
      say "On Windows, download and run the installer:"
      say "  $BASE/$MSI_NAME"
      say "Check it against $BASE/$SUMS_NAME"
      ;;
    *) fail "no Freefall build for $os" ;;
  esac
}

# Everything runs from here, so a download cut short by the network runs nothing.
main "$@"
