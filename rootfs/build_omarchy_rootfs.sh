#!/usr/bin/env bash
set -euo pipefail

# Build upstream Omarchy's ARM64 root filesystem for Portal inside an aarch64
# Arch Linux ARM container (lfdevs/archlinuxarm:base-devel, --privileged).
#
# This installs Omarchy the way Omarchy's own ISO does, not a selection of
# its parts: pacstrap with Omarchy's aarch64 channel pacman.conf and
# mirrorlist, the ISO's root-image package set, Omarchy's own package lists
# filtered by the ISO's own aarch64 filter, then the installer's system and
# user setup (omarchy-apply-system, omarchy-provision-user). Only what Portal
# cannot use is left out: the kernel, firmware, initramfs and boot loader
# (Android boots the device) and the btrfs snapshot tool (no btrfs root).
#
# Usage:
#   build_omarchy_rootfs.sh <rootfs_dir> <version> [stable|rc|edge]

ROOTFS="${1:?rootfs_dir required}"
VERSION="${2:?version required}"
CHANNEL="${3:-stable}"

# omacom-io/omarchy-iso commit whose builder/image.packages and
# builder/aarch64-package-filter.sh this image follows.
OMARCHY_ISO_COMMIT="c8bc21bac3dad0c93c2056b39fdf60d9bd067827"
OMARCHY_ISO_RAW="https://raw.githubusercontent.com/omacom-io/omarchy-iso/${OMARCHY_ISO_COMMIT}/builder"
USER_NAME=desktop

case "$CHANNEL" in
  stable | rc | edge) ;;
  *) echo "Unknown Omarchy channel: $CHANNEL" >&2; exit 2 ;;
esac

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
CACHE=/var/cache/pacman/pkg

pacman -Sy --noconfirm --needed arch-install-scripts curl python zstd >/dev/null

echo "==> Fetching Omarchy's $CHANNEL channel configuration"
# The channel's templates ship in omarchy-settings and the package lists in
# omarchy. Read both from the channel itself, so the image always matches
# what `omarchy update` on that channel installs.
cat > "$WORK/bootstrap.conf" <<EOF
[options]
Architecture = aarch64
DisableSandbox
SigLevel = Never
[omarchy]
Server = https://pkgs.omarchy.org/${CHANNEL}/\$arch
EOF
mkdir -p "$WORK/db" "$WORK/pkg"
pacman --config "$WORK/bootstrap.conf" --dbpath "$WORK/db" --cachedir "$WORK/pkg" \
  -Syw --noconfirm --nodeps --nodeps omarchy omarchy-settings omarchy-keyring >/dev/null
mkdir -p "$WORK/omarchy"
for pkg in omarchy omarchy-settings omarchy-keyring; do
  file=$(ls "$WORK/pkg/$pkg"-[0-9]*.pkg.tar.zst | sort -V | tail -1)
  bsdtar -xf "$file" -C "$WORK/omarchy" usr
done
TEMPLATES="$WORK/omarchy/usr/share/omarchy/default/pacman/aarch64"
LISTS="$WORK/omarchy/usr/share/omarchy/install"
for file in "$TEMPLATES/pacman-$CHANNEL.conf" "$TEMPLATES/mirrorlist-$CHANNEL" \
  "$LISTS/omarchy-base.packages"; do
  [[ -f $file ]] || { echo "Omarchy $CHANNEL lacks $file" >&2; exit 1; }
done

curl -fsSL "$OMARCHY_ISO_RAW/image.packages" -o "$WORK/image.packages"
curl -fsSL "$OMARCHY_ISO_RAW/aarch64-package-filter.sh" -o "$WORK/aarch64-package-filter.sh"
# shellcheck source=/dev/null
source "$WORK/aarch64-package-filter.sh"

read_list() { grep -v '^\s*#' "$1" | grep -v '^\s*$' | awk '{print $1}'; }
mapfile -t requested < <(
  read_list "$WORK/image.packages"
  # The ISO adds these on aarch64 (build-iso.sh).
  printf '%s\n' archlinuxarm-keyring
  read_list "$LISTS/omarchy-base.packages"
  [[ -f $LISTS/omarchy-aarch64.packages ]] && read_list "$LISTS/omarchy-aarch64.packages"
  printf '%s\n' omarchy omarchy-settings omarchy-nvim
)
mapfile -t filtered < <(filter_aarch64_packages linux-omarchy "${requested[@]}" 2>"$WORK/filter.log")
cat "$WORK/filter.log"

# What cannot run in Portal: Android boots the device with its own kernel,
# and the root is a directory on Android's storage, not a btrfs partition.
PACKAGES=()
for package in "${filtered[@]}"; do
  case "$package" in
    linux-omarchy | linux-omarchy-headers | linux-firmware | linux-firmware-* | mkinitcpio | \
      limine | limine-mkinitcpio-hook | limine-snapper-sync | efibootmgr | systemd-ukify | \
      snapper | plymouth)
      echo "portal: leaving out $package (boot, kernel or btrfs snapshots)"
      ;;
    *) PACKAGES+=("$package") ;;
  esac
done
mapfile -t PACKAGES < <(printf '%s\n' "${PACKAGES[@]}" | awk '!seen[$0]++')

echo "==> Preparing the build keyring"
pacman-key --init >/dev/null
pacman-key --populate archlinuxarm >/dev/null
pacman-key --populate-from "$WORK/omarchy/usr/share/pacman/keyrings" --populate omarchy >/dev/null

# Omarchy's own channel config, for the build only: the container's pacman
# may lack Landlock, and pacstrap needs to find the mirrorlist here.
cp "$TEMPLATES/mirrorlist-$CHANNEL" "$WORK/mirrorlist"
sed -e "s|Include = /etc/pacman.d/mirrorlist|Include = $WORK/mirrorlist|" \
  -e '/^\[options\]/a DisableSandbox' \
  -e 's/^Architecture = auto/Architecture = aarch64/' \
  "$TEMPLATES/pacman-$CHANNEL.conf" > "$WORK/pacman.conf"

echo "==> Installing ${#PACKAGES[@]} packages from Omarchy $CHANNEL"
rm -rf "$ROOTFS"
mkdir -p "$ROOTFS"
# -G: no keyring in the image (Portal makes one per device), as upstream.
# -M: the image gets Omarchy's mirrorlist below, not the builder's.
pacstrap -C "$WORK/pacman.conf" -G -M "$ROOTFS" --needed "${PACKAGES[@]}"
rm -rf "$ROOTFS/etc/pacman.d/gnupg"

echo "==> Writing Omarchy's channel configuration"
# omarchy-apply-system's post-install/pacman.sh rewrites these from the same
# templates; start from them so every step before it sees Omarchy's repos.
install -m 0644 "$TEMPLATES/pacman-$CHANNEL.conf" "$ROOTFS/etc/pacman.conf"
install -m 0644 "$TEMPLATES/mirrorlist-$CHANNEL" "$ROOTFS/etc/pacman.d/mirrorlist"

echo "==> Creating the desktop account"
sed -i 's/^#en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' "$ROOTFS/etc/locale.gen"
echo "LANG=en_US.UTF-8" > "$ROOTFS/etc/locale.conf"
echo "portal" > "$ROOTFS/etc/hostname"
cat > "$ROOTFS/etc/hosts" <<'EOF'
127.0.0.1 localhost
127.0.1.1 portal
::1       localhost ip6-localhost ip6-loopback
EOF
arch-chroot "$ROOTFS" /bin/bash -euo pipefail -c "
  locale-gen >/dev/null
  getent group sudo >/dev/null || groupadd -g 27 sudo
  getent group $USER_NAME >/dev/null || groupadd -g 1000 $USER_NAME
  id -u $USER_NAME >/dev/null 2>&1 ||
    useradd -m -u 1000 -g 1000 -G wheel,sudo,audio,video,input,render -s /bin/bash $USER_NAME
  # An empty password, not a locked one: Omarchy's lock screen asks PAM
  # (pam_unix nullok), so Enter unlocks it. sudo needs none either way.
  passwd -d $USER_NAME >/dev/null
"
# Portal's desktop account has no password, so sudo asks for none (as in
# Portal's Debian and Arch images).
install -d -m 0750 "$ROOTFS/etc/sudoers.d"
cat > "$ROOTFS/etc/sudoers.d/portal-desktop" <<'EOF'
# Managed by Portal: the desktop account has no password, so sudo asks for none.
%sudo ALL=(ALL:ALL) NOPASSWD: ALL
EOF
chmod 0440 "$ROOTFS/etc/sudoers.d/portal-desktop"

echo "==> Running Omarchy's system and user setup"
# What the ISO's installer runs in the target chroot. The region marker
# keeps Omarchy's global mirrors (as an install that never chose a region).
install -d "$ROOTFS/etc/omarchy"
[[ -e $ROOTFS/etc/omarchy/region ]] || echo global > "$ROOTFS/etc/omarchy/region"
show_install_log() {
  echo "ERROR: Omarchy's setup failed; the end of its log follows" >&2
  tail -n 80 "$ROOTFS/var/log/omarchy-install.log" >&2 2>/dev/null || true
}
# Steps Portal cannot have are masked for this run only (an empty file
# bound over them), so the image keeps Omarchy's scripts unchanged.
# config/snapper.sh: snapper needs a btrfs root and Portal's root is a
# directory on Android storage; omarchy-snapshot already treats a missing
# snapper as "no snapshots" (see docs/omarchy.md in Portal).
# user/hardware/vm-no-animations.sh: CI runners are VMs, which would bake
# disabled Hyprland animations and transparency into the image for real
# Snapdragon GPU devices.
SKIPPED_STEPS=(config/snapper.sh user/hardware/vm-no-animations.sh)
unmask_steps() {
  local step
  for step in "${SKIPPED_STEPS[@]}"; do
    umount "$ROOTFS/usr/share/omarchy/install/$step" 2>/dev/null || true
  done
}
for step in "${SKIPPED_STEPS[@]}"; do
  [[ -f $ROOTFS/usr/share/omarchy/install/$step ]] || continue
  echo "portal: skipping Omarchy step $step"
  mount --bind /dev/null "$ROOTFS/usr/share/omarchy/install/$step"
done
trap 'show_install_log; unmask_steps; rm -rf "$WORK"' ERR
arch-chroot "$ROOTFS" env OMARCHY_PATH=/usr/share/omarchy \
  omarchy-apply-system --install-user "$USER_NAME" --first-install
arch-chroot "$ROOTFS" runuser -u "$USER_NAME" -- env HOME="/home/$USER_NAME" \
  USER="$USER_NAME" OMARCHY_PATH=/usr/share/omarchy \
  PATH="/usr/share/omarchy/bin:/usr/local/sbin:/usr/local/bin:/usr/bin" \
  bash -c 'cd && omarchy-provision-user --first-install'
unmask_steps
trap - ERR
rm -rf "$ROOTFS/etc/pacman.d/gnupg"

# Android kernels have no Landlock, which pacman's filesystem sandbox needs.
# Portal re-applies this on every launch and after `omarchy-channel-set`.
grep -q '^DisableSandboxFilesystem' "$ROOTFS/etc/pacman.conf" ||
  sed -i '0,/^\[options\]/s//[options]\nDisableSandboxFilesystem/' "$ROOTFS/etc/pacman.conf"

echo "==> Checking the result"
grep -qx 'ID=omarchy' "$ROOTFS/etc/os-release"
for path in usr/bin/Hyprland usr/bin/start-hyprland usr/bin/quickshell usr/bin/uwsm \
  usr/share/omarchy/version usr/bin/python3 "home/$USER_NAME/.config/hypr/hyprland.lua"; do
  [[ -e $ROOTFS/$path ]] || { echo "ERROR: image lacks $path" >&2; exit 1; }
done

echo "==> Recording package manifest and version stamp"
printf '%s\n' "$VERSION" > "$ROOTFS/etc/portal-runtime-version"
mkdir -p "$ROOTFS/usr/share/portal"
python3 - "$ROOTFS" "$CHANNEL" <<'PY'
import json, pathlib, subprocess, sys
rootfs, channel = pathlib.Path(sys.argv[1]), sys.argv[2]
out = subprocess.check_output(["pacman", "--root", str(rootfs), "-Q"], text=True)
pkgs = {name: {"Version": version} for name, version in
        (line.split(None, 1) for line in out.splitlines() if " " in line)}
(rootfs / "usr/share/portal/runtime-packages.json").write_text(
    json.dumps(pkgs, indent=2, sort_keys=True) + "\n", encoding="utf-8")
(rootfs / "usr/share/portal/omarchy-channel").write_text(channel + "\n", encoding="utf-8")
print(f"Recorded {len(pkgs)} installed packages")
PY

echo "==> Scrubbing caches and host-supplied files"
find "$ROOTFS/var/log" -mindepth 1 ! -name pacman.log ! -name 'omarchy-*.log' -delete 2>/dev/null || true
rm -rf "$ROOTFS/var/cache/pacman/pkg"/* \
  "$ROOTFS/tmp"/* "$ROOTFS/var/tmp"/* \
  "$ROOTFS/dev"/* "$ROOTFS/proc"/* "$ROOTFS/sys"/* "$ROOTFS/run"/* \
  "$ROOTFS/etc/resolv.conf" "$ROOTFS/etc/timezone" "$ROOTFS/etc/localtime" \
  "$ROOTFS/var/cache/ldconfig/aux-cache" "$ROOTFS/root/.gnupg"
: > "$ROOTFS/etc/machine-id"
echo "==> Omarchy rootfs build complete"
