#!/usr/bin/env bash
set -euo pipefail

# Build an desktop-independent Arch Linux ARM rootfs for Portal inside an
# aarch64 Arch Linux ARM container (lfdevs/archlinuxarm:base-devel).
#
# Usage:
#   build_arch_rootfs.sh <rootfs_dir> <version>

ROOTFS="${1:?rootfs_dir required}"
VERSION="${2:?version required}"

PORTAL_REPO_URL="https://github.com/Retrorerr/ArchPortal/releases/download/repo-aarch64"

# Files pacman never extracts, at build time and for later installs and
# upgrades (the same lines go into the image's pacman.conf). The last
# matching pattern wins, so each `!` exception follows its wildcard.
# - noto-fonts-cjk ships 18 weights (313 MB); keep Regular and Bold, as
#   Debian's fonts-noto-cjk does.
# - ibus ships emoji dictionaries for ~150 languages (~150 MB); keep English
#   and the Unicode names the emoji picker searches.
# - /usr/share/doc is changelogs and READMEs (~200 MB); licenses live in
#   /usr/share/licenses and stay.
NO_EXTRACT='NoExtract = usr/share/fonts/noto-cjk/* !usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc !usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc !usr/share/fonts/noto-cjk/NotoSerifCJK-Regular.ttc !usr/share/fonts/noto-cjk/NotoSerifCJK-Bold.ttc
NoExtract = usr/share/ibus/dicts/emoji-* !usr/share/ibus/dicts/emoji-en.dict
NoExtract = usr/share/doc/*'

echo "==> Preparing rootfs at $ROOTFS (version: $VERSION)"
mkdir -p "$ROOTFS"
[[ -z $(ls -A "$ROOTFS") ]] || { echo "Expected an empty rootfs directory" >&2; exit 1; }
mkdir -p "$ROOTFS"/{var/lib/pacman,var/cache/pacman/pkg,etc/pacman.d/hooks,usr/share/portal,tmp,dev,proc,sys,run}
chmod 1777 "$ROOTFS/tmp"

# Refresh host keyring & pacman DB inside container so bootstrapping works cleanly.
pacman-key --init || true
pacman-key --populate archlinuxarm || true

# Bootstrap exclusively from signed ARM packages. The Portal repository
# is needed only when adding hardware support and desktop modules.
BUILD_PACMAN_CONF="/tmp/portal-build-pacman.conf"
cat > "$BUILD_PACMAN_CONF" <<EOF
[options]
HoldPkg      = pacman glibc
Architecture = aarch64
ParallelDownloads = 8
DisableSandbox
SigLevel    = Required DatabaseOptional
LocalFileSigLevel = Optional
${NO_EXTRACT}

[core]
Include = /etc/pacman.d/mirrorlist

[extra]
Include = /etc/pacman.d/mirrorlist
EOF

PACKAGES=(
  # Minimal Arch Linux ARM base (no kernel/bootloader). git comes with the
  # AUR toolchain, which Portal installs when the AUR is turned on.
  filesystem
  glibc
  bash
  bash-completion
  coreutils
  findutils
  gawk
  grep
  gzip
  sed
  tar
  util-linux
  shadow
  sudo
  pacman
  archlinuxarm-keyring
  ca-certificates
  iproute2
  iputils
  procps-ng
  psmisc
  less
  which
  file
  nano
  curl
  wget
  openssh
  unzip
  zip
  zstd
  xz
  python
  python-gobject
  python-dbus
  pacman-contrib
  # Session bus, terminal and keyboard for the standalone console.
  dbus
  dbus-daemon-units
  foot
  ttf-dejavu
  xkeyboard-config
  libxkbcommon
)

echo "==> Bootstrapping ${#PACKAGES[@]} seed packages + dependencies"
pacman --config "$BUILD_PACMAN_CONF" --root "$ROOTFS" --cachedir /var/cache/pacman/pkg \
  --noconfirm --needed -Sy "${PACKAGES[@]}"

# A dependency must never silently turn the base back into a desktop.
for pkg in kwin plasma-workspace plasma-desktop hyprland quickshell firefox dolphin konsole; do
  if pacman --root "$ROOTFS" -Q "$pkg" >/dev/null 2>&1; then
    echo "ERROR: unexpected desktop package in Arch base: $pkg" >&2
    exit 1
  fi
done
printf '1\n' > "$ROOTFS/usr/share/portal/arch-base"

echo "==> Configuring runtime /etc/pacman.conf and hooks"
cat > "$ROOTFS/etc/pacman.conf" <<EOF
[options]
HoldPkg      = pacman glibc
Architecture = aarch64
Color
ParallelDownloads = 5
# CheckSpace and Landlock sandbox do not work reliably under rootless Android tawcroot.
#CheckSpace
DisableSandbox
SigLevel    = Required DatabaseOptional
LocalFileSigLevel = Optional
${NO_EXTRACT}

# Portal custom builds (KWin Anland, Mesa KGSL/Turnip/VA, XWayland KGSL)
# MUST stay above [core] and [extra] so pacman -Syu keeps Portal graphics intact.
[portal]
SigLevel = Optional TrustAll
Server = ${PORTAL_REPO_URL}

[core]
Include = /etc/pacman.d/mirrorlist

[extra]
Include = /etc/pacman.d/mirrorlist
EOF

cat > "$ROOTFS/etc/pacman.d/mirrorlist" <<'EOF'
# Arch Linux ARM mirrors
Server = https://mirrors.dotsrc.org/archlinuxarm/$arch/$repo
Server = http://dk.mirror.archlinuxarm.org/$arch/$repo
Server = http://fl.us.mirror.archlinuxarm.org/$arch/$repo
Server = http://ca.us.mirror.archlinuxarm.org/$arch/$repo
Server = http://tw.mirror.archlinuxarm.org/$arch/$repo
Server = http://mirror.archlinuxarm.org/$arch/$repo
EOF

cat > "$ROOTFS/etc/pacman.d/hooks/99-portal.hook" <<'EOF'
[Trigger]
Operation = Install
Operation = Upgrade
Operation = Remove
Type = Package
Target = *

[Action]
Description = Synchronizing Portal desktop integration...
When = PostTransaction
Exec = /bin/sh -c 'chmod 0644 /etc/passwd /etc/group 2>/dev/null || true; [ -e /etc/os-release ] || [ ! -e /usr/lib/os-release ] || ln -sf ../usr/lib/os-release /etc/os-release; [ -e /usr/lib/dbus-daemon-launch-helper ] && chown root:dbus /usr/lib/dbus-daemon-launch-helper 2>/dev/null && chmod 4754 /usr/lib/dbus-daemon-launch-helper 2>/dev/null || true; [ -e /usr/lib/qt6/plugins/discover/fwupd-backend.so ] && mv -f /usr/lib/qt6/plugins/discover/fwupd-backend.so /usr/lib/qt6/plugins/discover/fwupd-backend.portal-disabled 2>/dev/null || true; [ -x /usr/local/bin/portal-firefox-prefs ] && /usr/local/bin/portal-firefox-prefs 2>/dev/null || true; [ -x /usr/local/bin/localdesktop-no-sandbox-entries ] && /usr/local/bin/localdesktop-no-sandbox-entries --refresh 2>/dev/null || true'
EOF

# Tune makepkg for fast multi-core AUR builds without debug bloat.
sed -i 's/^#MAKEFLAGS=.*/MAKEFLAGS="-j$(nproc)"/' "$ROOTFS/etc/makepkg.conf"
ln -sf ../usr/lib/os-release "$ROOTFS/etc/os-release"

echo "==> Configuring locale, hostname, user, and sudoers"
sed -i 's/^#en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/; s/^#en_GB.UTF-8 UTF-8/en_GB.UTF-8 UTF-8/' "$ROOTFS/etc/locale.gen"
echo "LANG=en_US.UTF-8" > "$ROOTFS/etc/locale.conf"
echo "portal" > "$ROOTFS/etc/hostname"
cat > "$ROOTFS/etc/hosts" <<'EOF'
127.0.0.1 localhost
127.0.1.1 portal
::1       localhost ip6-localhost ip6-loopback
EOF

# Generate locales, desktop user (UID/GID 1000), and generate a fresh keyring on the device at setup.
chroot "$ROOTFS" /bin/bash -euo pipefail -c '
  locale-gen
  getent group sudo >/dev/null || groupadd -g 27 sudo
  getent group desktop >/dev/null || groupadd -g 1000 desktop
  if ! id -u desktop >/dev/null 2>&1; then
    useradd -M -u 1000 -g 1000 -G wheel,sudo,audio,video,input,render -s /bin/bash desktop
  fi
  mkdir -p /home/desktop/Desktop /home/desktop/Documents /home/desktop/Downloads \
           /home/desktop/Pictures /home/desktop/Videos /home/desktop/.config \
           /home/desktop/.local/share
  # Explicitly copy the shell defaults. useradd under qemu-user can leave
  # the first file empty when its copy_file_range syscall fails.
  for file in /etc/skel/.bash*; do
    cat "$file" > "/home/desktop/${file##*/}"
  done
  chown -R 1000:1000 /home/desktop
  chmod 0644 /etc/passwd /etc/group


'

install -d -m 0750 "$ROOTFS/etc/sudoers.d"
cat > "$ROOTFS/etc/sudoers.d/portal-desktop" <<'EOF'
# Managed by Portal: the desktop account has no password, so sudo asks for none.
%sudo ALL=(ALL:ALL) NOPASSWD: ALL
EOF
chmod 0440 "$ROOTFS/etc/sudoers.d/portal-desktop"

echo "==> Recording package manifest and version stamp"
printf '%s\n' "$VERSION" > "$ROOTFS/etc/portal-runtime-version"
python3 - "$ROOTFS" <<'PY'
import json, pathlib, subprocess, sys
rootfs = pathlib.Path(sys.argv[1])
out = subprocess.check_output(["pacman", "--root", str(rootfs), "-Q"], text=True)
pkgs = {}
for line in out.splitlines():
    parts = line.strip().split(None, 1)
    if len(parts) == 2:
        pkgs[parts[0]] = {"Version": parts[1]}
(rootfs / "usr/share/portal/runtime-packages.json").write_text(
    json.dumps(pkgs, indent=2, sort_keys=True) + "\n", encoding="utf-8"
)
print(f"Recorded {len(pkgs)} installed Arch packages")
PY

echo "==> Scrubbing caches and host-supplied files"
rm -rf "$ROOTFS/var/cache/pacman/pkg"/* \
       "$ROOTFS/var/log"/* \
       "$ROOTFS/tmp"/* \
       "$ROOTFS/var/tmp"/* \
       "$ROOTFS/dev"/* \
       "$ROOTFS/proc"/* \
       "$ROOTFS/sys"/* \
       "$ROOTFS/run"/* \
       "$ROOTFS/etc/resolv.conf" \
       "$ROOTFS/etc/timezone" \
       "$ROOTFS/etc/localtime" \
       "$ROOTFS/etc/machine-id" \
       "$ROOTFS/root/.gnupg" \
       "$ROOTFS/etc/pacman.d/gnupg/S."*

# Keep pacman sync DB absent so first `pacman -Sy` pulls fresh state (or keep?
# Keeping sync DB lets `pacman -S` work even before `-Sy`, AND refreshes cleanly on `-Syu`.)
echo "==> Rootfs build complete!"
