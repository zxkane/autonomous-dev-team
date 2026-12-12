#!/bin/bash
# install-osv-scanner.sh — install the SHA-256 pinned OSV-Scanner release binary.
#
# Usage: install-osv-scanner.sh [--dest DIR]      (default DIR: $HOME/.local/bin)
#
# Exit 0: installed, or already the pinned binary. Exit 1: unsupported
# platform, download failure or checksum mismatch (nothing is installed).
set -uo pipefail

OSV_VERSION="v2.7.1"
OSV_SHA256_LINUX_AMD64="fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8"
OSV_SHA256_LINUX_ARM64="983d22fbad9724514e3fcc6acc83b5fa64c5ffa6b0d9f510028f22c1b223ff81"
OSV_BASE_URL="https://github.com/google/osv-scanner/releases/download/${OSV_VERSION}"

# Prints amd64 or arm64; an unsupported platform prints a reason to stderr, rc 1.
_osv_arch() {
  local os machine
  os="$(uname -s)"
  machine="$(uname -m)"
  if [[ "$os" != "Linux" ]]; then
    echo "install-osv-scanner: unsupported OS: $os" >&2
    return 1
  fi
  case "$machine" in
    x86_64) echo amd64 ;;
    aarch64 | arm64) echo arm64 ;;
    *)
      echo "install-osv-scanner: unsupported architecture: $machine" >&2
      return 1
      ;;
  esac
}

# $1 = amd64|arm64
_osv_expected_sha256() {
  case "$1" in
    amd64) echo "$OSV_SHA256_LINUX_AMD64" ;;
    arm64) echo "$OSV_SHA256_LINUX_ARM64" ;;
    *) return 1 ;;
  esac
}

# $1 = url, $2 = output file
_osv_download() {
  curl -fsSL --retry 3 -o "$2" "$1"
}

_osv_sha256() {
  sha256sum "$1" | cut -d' ' -f1
}

main() {
  local dest="${HOME}/.local/bin"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dest)
        if [[ $# -lt 2 ]]; then
          echo "install-osv-scanner: --dest needs a directory" >&2
          return 1
        fi
        dest="$2"
        shift 2
        ;;
      *)
        echo "usage: install-osv-scanner.sh [--dest DIR]" >&2
        return 1
        ;;
    esac
  done

  local arch expected
  arch="$(_osv_arch)" || return 1
  expected="$(_osv_expected_sha256 "$arch")" || return 1

  local target="$dest/osv-scanner"
  if [[ -f "$target" && "$(_osv_sha256 "$target")" == "$expected" ]]; then
    echo "osv-scanner $OSV_VERSION already installed at $target"
    return 0
  fi

  mkdir -p "$dest" || return 1
  local tmp
  tmp="$(mktemp "$dest/.osv-scanner.XXXXXX")" || return 1

  local rc=0 actual
  if ! _osv_download "$OSV_BASE_URL/osv-scanner_linux_$arch" "$tmp"; then
    echo "install-osv-scanner: download failed" >&2
    rc=1
  else
    actual="$(_osv_sha256 "$tmp")"
    if [[ "$actual" != "$expected" ]]; then
      echo "install-osv-scanner: SHA-256 mismatch (expected $expected, got $actual)" >&2
      rc=1
    elif chmod 755 "$tmp" && mv -f "$tmp" "$target"; then
      echo "installed osv-scanner $OSV_VERSION at $target"
    else
      rc=1
    fi
  fi
  rm -f "$tmp"
  return "$rc"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
  exit $?
fi
