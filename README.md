# ArchPortal

Arch Linux ARM (`aarch64`) + KDE Plasma 6 runtime and custom `[portal]` pacman repository for **Portal**.

## Contents

- `packages/kwin/`: Arch Linux ARM KWin 6.8.3 with Portal's Anland backend (Portal Touchpad, Portal Stylus, pinch gestures, vsync-paced X11 fling, monotonic event timestamps, input-before-select flush, consumer pre-rotation, `REFRESH_DONE_SKIPPED`, native damage hints, native screen-inhibit lease, null-udev guard, X11 popup grab dismiss, and QPA backing-store fallback) plus exact `qt6-base` ABI pinning.
- `packages/mesa/`: Mesa 27.0.0-devel (`lfdevs/mesa-for-android-container`) with KGSL winsys, Turnip Vulkan (`TU_KGSL_PRIORITY=12`), Adreno 8xx 3D-pipe clear, blitter scissor fix, KGSL wait timeout fix, and Portal's MediaCodec VA-API (`termuxva_drv_video.so`) H.264/HEVC/AV1 fixes.
- `packages/xorg-xwayland/`: XWayland 24.1.15 with KGSL surfaceless glamor/DRI3, Present wait-fence fixes, and Portal's buffer-leak & depth-24 opaque-format fixes.
- `rootfs/`: Automated Arch Linux ARM + KDE Plasma 6 rootfs builder and Portal `.tar.zst` packager (zstd level 19, window log 27).
- `.github/workflows/`: Native ARM64 (`ubuntu-24.04-arm`) GitHub Actions pipelines that build and publish the `[portal]` pacman repository (`repo-aarch64`) and rootfs release tarballs (`runtime-arch-arm64-*`).
