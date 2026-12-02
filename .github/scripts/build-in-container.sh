#!/usr/bin/env bash
# Build packages/$BASE against the current Arch Linux ARM repositories inside
# lfdevs/archlinuxarm:base-devel, install the result and check that every ELF
# file in it resolves its libraries. The packages and the PKGBUILD they were
# built from go to /work/out/$BASE.
#
# Environment: BASE, SOURCE_DATE_EPOCH (the source commit's time, which
# becomes the packages' builddate), UPDATE_SUMS=true to refresh the source
# checksums after a pkgver change, ALARM_MIRROR.
set -euo pipefail
: "${BASE:?}" "${SOURCE_DATE_EPOCH:?}"
UPDATE_SUMS="${UPDATE_SUMS:-false}"
mirror="${ALARM_MIRROR:-http://mirror.archlinuxarm.org/aarch64}"

sed -i "s/^CheckSpace/#CheckSpace/" /etc/pacman.conf
grep -q "^DisableSandbox" /etc/pacman.conf || sed -i "/^\[options\]/a DisableSandbox" /etc/pacman.conf
# Build against the mirror the planner read.
# shellcheck disable=SC2016 # $repo is expanded by pacman
printf 'Server = %s/$repo\n' "$mirror" >/etc/pacman.d/mirrorlist
pacman-key --init
pacman-key --populate archlinuxarm
pacman -Syu --noconfirm --needed base-devel git sudo pacman-contrib

id -u builder >/dev/null 2>&1 || useradd -m -s /bin/bash builder
echo "builder ALL=(ALL) NOPASSWD: ALL" >/etc/sudoers.d/builder
chmod 0440 /etc/sudoers.d/builder
rm -rf /tmp/pkgbuild
cp -a "/work/packages/$BASE" /tmp/pkgbuild
chown -R builder:builder /tmp/pkgbuild

su - builder -c "
  set -euo pipefail
  cd /tmp/pkgbuild
  export SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH JOBS=$(nproc) MAKEFLAGS=-j$(nproc) PKGEXT=.pkg.tar.zst
  if [[ $UPDATE_SUMS == true ]]; then
    updpkgsums
  fi
  makepkg -s --noconfirm --nocheck --skippgpcheck
"

shopt -s nullglob
pkgs=(/tmp/pkgbuild/*.pkg.tar.zst)
if ((${#pkgs[@]} == 0)); then
  echo "::error::makepkg produced no packages"
  exit 1
fi

# Install what was built and make sure every ELF file finds its libraries.
pacman -U --noconfirm "${pkgs[@]}"
mapfile -t names < <(for p in "${pkgs[@]}"; do pacman -Qqp "$p"; done)
bad=0
while IFS= read -r f; do
  [[ -f $f && ! -L $f ]] || continue
  readelf -h "$f" >/dev/null 2>&1 || continue
  if missing="$(ldd "$f" 2>&1 | grep 'not found')"; then
    echo "::error::$f: ${missing//$'\n'/; }"
    bad=1
  fi
done < <(pacman -Qlq "${names[@]}" | sort -u)
((bad == 0))

mkdir -p "/work/out/$BASE"
for p in "${pkgs[@]}"; do
  name="$(basename "$p")"
  # GitHub release assets cannot contain ":"; portal.db must name the asset.
  cp -v "$p" "/work/out/$BASE/${name//:/_}"
done
cp /tmp/pkgbuild/PKGBUILD "/work/out/$BASE/PKGBUILD"
ls -l "/work/out/$BASE"
