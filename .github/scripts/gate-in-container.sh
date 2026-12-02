#!/usr/bin/env bash
# Gate a staged [portal] repository (mounted at /stage) in a clean
# lfdevs/archlinuxarm:base-devel container before it is published:
#  - `pacman -Syu` with [portal] above [core] and [extra], as on a workspace,
#    then install every [portal] package and check it came from [portal];
#  - every ELF file of every [portal] package resolves its libraries, and
#    kwin_wayland, Xwayland and the gallium driver are present;
#  - the package list of rootfs/build_arch_rootfs.sh (mounted at /work)
#    still resolves, so new Arch workspaces can be built.
set -euo pipefail
mirror="${ALARM_MIRROR:-http://mirror.archlinuxarm.org/aarch64}"

sed -i "s/^CheckSpace/#CheckSpace/" /etc/pacman.conf
grep -q "^DisableSandbox" /etc/pacman.conf || sed -i "/^\[options\]/a DisableSandbox" /etc/pacman.conf
# shellcheck disable=SC2016 # $repo is expanded by pacman
printf 'Server = %s/$repo\n' "$mirror" >/etc/pacman.d/mirrorlist
sed -i '/^\[core\]/i [portal]\nSigLevel = Optional TrustAll\nServer = file:///stage\n' /etc/pacman.conf
pacman-key --init
pacman-key --populate archlinuxarm

pacman -Syu --noconfirm
mapfile -t names < <(pacman -Slq portal)
if ((${#names[@]} == 0)); then
  echo "::error::the staged [portal] repository is empty"
  exit 1
fi
pacman -S --noconfirm --needed "${names[@]}"

bad=0
for n in "${names[@]}"; do
  want="$(pacman -Si "portal/$n" | sed -n 's/^Version *: //p')"
  got="$(pacman -Q "$n" | awk '{print $2}')"
  if [[ $want != "$got" ]]; then
    echo "::error::$n is installed at $got, [portal] has $want"
    bad=1
  fi
done

while IFS= read -r f; do
  [[ -f $f && ! -L $f ]] || continue
  readelf -h "$f" >/dev/null 2>&1 || continue
  if missing="$(ldd "$f" 2>&1 | grep 'not found')"; then
    echo "::error::$f: ${missing//$'\n'/; }"
    bad=1
  fi
done < <(pacman -Qlq "${names[@]}" | sort -u)

for f in /usr/bin/kwin_wayland /usr/bin/Xwayland; do
  if [[ ! -x $f ]]; then
    echo "::error::$f is missing"
    bad=1
  fi
done
if ! compgen -G '/usr/lib/libgallium*.so' >/dev/null; then
  echo "::error::no /usr/lib/libgallium*.so"
  bad=1
fi
((bad == 0))

# shellcheck disable=SC1090 # the array is read from the rootfs builder
source <(sed -n '/^PACKAGES=(/,/^)/p' /work/rootfs/build_arch_rootfs.sh)
if ((${#PACKAGES[@]} < 20)); then
  echo "::error::could not read the rootfs package list"
  exit 1
fi
pacman -Sp --noconfirm "${PACKAGES[@]}" >/dev/null
echo "Gate passed: ${#names[@]} [portal] packages installed and linked; ${#PACKAGES[@]} rootfs seeds resolve."
