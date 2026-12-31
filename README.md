# ArchPortal

Arch Linux ARM (`aarch64`) modular base runtime and custom `[portal]` pacman repository for **Portal**.

## Contents

- `packages/kwin/`: Arch Linux ARM KWin 6.8.3 with Portal's Anland backend (Portal Touchpad, Portal Stylus, pinch gestures, vsync-paced X11 fling, monotonic event timestamps, input-before-select flush, consumer pre-rotation, `REFRESH_DONE_SKIPPED`, native damage hints, native screen-inhibit lease, null-udev guard, X11 popup grab dismiss, and QPA backing-store fallback) plus exact pins on the Qt packages whose private API it uses (`qt6-base` and `qt6-declarative`, read from the binaries at build time) and a Plasma-series range on `kdecoration`.
- `packages/mesa/`: Portal's graphics driver (OpenGL, Turnip Vulkan and VA-API video decoding), built from the source archive of the same Portal release that Debian workspaces use. Patches live in Portal's `patches/mesa`, not here.
- `packages/xorg-xwayland/`: XWayland 26.1.0 with KGSL surfaceless glamor/DRI3, Present wait-fence fixes, and Portal's buffer-leak & depth-24 opaque-format fixes.
- `packages/quickshell/`: Arch Linux ARM Quickshell rebuilt against ALARM's current Qt 6 patch release with exact `Qt_6_PRIVATE_API` pins (`qt6-base`, `qt6-declarative`), so Qt patch updates hold `pacman -Syu` until rebuilt.
- `packages/caelestia-kde/`: Unmodified upstream Caelestia KDE shell and its `kwin_workspace_tracker.so` effect, pinned to the Plasma/KWin release series and linked library sonames.
- `packages/caelestia-hypr/`: Unmodified upstream Caelestia shell and CLI for Hyprland, kept in `/opt/caelestia-hypr` so it can sit beside `caelestia-kde`.
- `rootfs/`: Automated desktop-independent Arch Linux ARM rootfs builder and Portal `.tar.zst` packager (zstd level 19, window log 27).
- `.github/workflows/`: Native ARM64 (`ubuntu-24.04-arm`) GitHub Actions pipelines that build and publish the `[portal]` pacman repository (`repo-aarch64`) and rootfs release tarballs (`runtime-arch-arm64-*`).

## Automatic rebuilds

`kwin`, `xorg-xwayland` and `mesa` depend on the exact soname of every library they link that Arch declares versioned (for example `libinput.so=10-64`), and `kwin` on its exact Qt and Plasma series. When Arch Linux ARM moves one of them, `pacman -Syu` holds instead of installing a [portal] package that would no longer start.

`portal-rebuild.yml` runs hourly. It asks pacman, in a clean ALARM container, to install every `[portal]` package and the rootfs package list with `[portal]` above `core` and `extra`, and checks that every library the packages link is still shipped. A package pacman can no longer install is rebuilt with the next pkgrel above the published one, from the commit it was built from: publishing tags that commit as `pkg/<base>/<version>`, so unpublished work on `main` is never shipped or waited for. A newer ALARM release of `kwin` or `xorg-xwayland` is rebuilt at the new version; a new release series (for example Plasma 6.9) is built and tested but only published when `publish_series_upgrade` names it. `mesa` moves to a new driver when Portal approves it in `assets/update-policy.json`. `caelestia-kde` moves to each new release of its upstream; a new major version gets an issue and waits until `publish_series_upgrade` names it. `fakeroot` gets an issue instead.

New packages are installed with `pacman -Syu` in a clean ALARM container and every ELF file in them must resolve its libraries before anything is published. Problems open or update one issue per package base. Manual runs default to `dry_run` (build and test only); `from_main` builds and publishes named bases from `main`, and `force` rebuilds them from their published commit.

Before replacing assets, the workflow copies the live repository into a `repo-aarch64-backup-<time>` release. To roll back, upload that release's assets to `repo-aarch64` with `--clobber` and delete the newer package files.

## Arch base

Build in an ARM64 Arch Linux ARM container with Python and zstd using
`bash rootfs/build_arch_rootfs.sh /tmp/arch-rootfs arch-arm64-<version>`.
Use a fresh, disposable destination. The base includes a Wayland terminal for
Portal's console, the session bus and pacman. It has no guest desktop or
compositor. Portal initializes a unique pacman keyring on first setup, then
installs the selected graphics, desktop and application packages. The
`/usr/share/portal/arch-base` marker identifies this image format.
