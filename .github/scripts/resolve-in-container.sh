#!/usr/bin/env bash
# Ask pacman, in a clean lfdevs/archlinuxarm:base-devel container, whether an
# Arch workspace can still be installed and upgraded: resolve every [portal]
# package plus the rootfs package list (rootfs/build_arch_rootfs.sh, mounted
# at /work) with [portal] above [core] and [extra], as on a workspace, as
# part of a full upgrade (-u), so the packages the image already has are
# taken at their current versions too. The same set is resolved once more
# without [portal], so a problem in ALARM itself is not blamed on [portal].
#
# Environment: PORTAL_REPO (the [portal] server URL), ALARM_MIRROR.
# Writes to /out: portal-names, with-portal.log, with-portal.exit,
# alarm-only.log, alarm-only.exit. pacman failing is a result, not an error:
# the script fails only when it cannot ask pacman at all.
set -euo pipefail
: "${PORTAL_REPO:?}"
mirror="${ALARM_MIRROR:-http://mirror.archlinuxarm.org/aarch64}"
export LC_ALL=C

sed -i "s/^CheckSpace/#CheckSpace/" /etc/pacman.conf
grep -q "^DisableSandbox" /etc/pacman.conf || sed -i "/^\[options\]/a DisableSandbox" /etc/pacman.conf
# shellcheck disable=SC2016 # $repo is expanded by pacman
printf 'Server = %s/$repo\n' "$mirror" >/etc/pacman.d/mirrorlist
pacman-key --init >/dev/null
pacman-key --populate archlinuxarm >/dev/null
cp /etc/pacman.conf /etc/pacman-alarm.conf
sed -i "/^\[core\]/i [portal]\nSigLevel = Optional TrustAll\nServer = ${PORTAL_REPO}\n" /etc/pacman.conf
pacman -Sy

# shellcheck disable=SC1090 # the array is read from the rootfs builder
source <(sed -n '/^PACKAGES=(/,/^)/p' /work/rootfs/build_arch_rootfs.sh)
if ((${#PACKAGES[@]} < 20)); then
  echo "could not read the rootfs package list" >&2
  exit 1
fi
mapfile -t portal < <(pacman -Slq portal)
if ((${#portal[@]} == 0)); then
  echo "the [portal] repository lists no packages" >&2
  exit 1
fi
printf '%s\n' "${portal[@]}" >/out/portal-names

resolve() {
  local name=$1
  shift
  local rc=0
  pacman "$@" >"/out/$name.log" 2>&1 || rc=$?
  echo "$rc" >"/out/$name.exit"
  echo "$name: pacman exited $rc"
}

resolve with-portal -Spu --noconfirm "${portal[@]}" "${PACKAGES[@]}"
# Without [portal], ask only for the names ALARM has (yay is [portal]-only).
alarm_names=()
for n in "${portal[@]}"; do
  if pacman --config /etc/pacman-alarm.conf -Si "$n" >/dev/null 2>&1; then
    alarm_names+=("$n")
  fi
done
resolve alarm-only --config /etc/pacman-alarm.conf -Spu --noconfirm "${alarm_names[@]}" "${PACKAGES[@]}"
