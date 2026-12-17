#!/usr/bin/env python3
"""Pack an Arch Linux ARM rootfs directory into a Portal-compatible .tar.zst.

Enforces every constraint Portal's Android tar extractor expects:
- zstd level 19 with window_log <= 27 (matches ZSTD_WINDOW_LOG_MAX = 27)
- no device nodes, FIFOs, sockets, or leading '/' / './' prefixes
- no hardlinks (materialized as independent regular files for Android F2FS/SELinux)
- owner-writable directories (mode | 0o700) and readable/writable files (mode | 0o600,
  stripping suid/sgid) so rootless tar::Archive::unpack_in never hits EACCES
- merged-usr symlinks (bin -> usr/bin, sbin -> usr/bin, lib -> usr/lib) preserved cleanly
"""
import argparse
import hashlib
import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path

ZSTD_LEVEL = 19
ZSTD_WINDOW_LOG = 27
XZ_LEVEL = 7
SKIP_PREFIXES = ("dev/", "proc/", "sys/", "run/", "tmp/")
SKIP_EXACT = {"etc/resolv.conf", "etc/timezone", "etc/localtime", "etc/machine-id"}


def walk_entries(root: Path):
    """Yield (rel_posix, full_path, lstat_res) in top-down sorted order."""
    entries = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(root).as_posix()
        if rel_dir != ".":
            if rel_dir in SKIP_EXACT or any(rel_dir.startswith(p) for p in SKIP_PREFIXES):
                dirnames[:] = []
                continue
            st = os.lstat(dp)
            entries.append((rel_dir, dp, st))

        # Sort deterministically; symlinks-to-dirs appear in dirnames in os.walk
        dirnames.sort()
        filenames.sort()

        kept_dirs = []
        for d in dirnames:
            child = dp / d
            rel = child.relative_to(root).as_posix()
            st = os.lstat(child)
            if stat.S_ISLNK(st.st_mode):
                entries.append((rel, child, st))
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for f in filenames:
            child = dp / f
            rel = child.relative_to(root).as_posix()
            if rel in SKIP_EXACT or any(rel.startswith(p) for p in SKIP_PREFIXES):
                continue
            st = os.lstat(child)
            entries.append((rel, child, st))

    # Ensure mountpoint directories exist as empty dirs
    for empty_dir in ("dev", "proc", "sys", "run", "tmp"):
        p = root / empty_dir
        if not any(e[0] == empty_dir for e in entries):
            p.mkdir(exist_ok=True)
            entries.append((empty_dir, p, os.lstat(p)))

    entries.sort(key=lambda item: item[0])
    return entries


def pack(rootfs: Path, output: Path, compression: str = "zstd") -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    if compression == "xz":
        cmd = ["xz", f"-{XZ_LEVEL}", "-T0", "--check=crc64", "-c"]
        out_fh = open(output, "wb")
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out_fh)
    elif compression == "zstd":
        cmd = [
            "zstd",
            f"-{ZSTD_LEVEL}",
            f"--long={ZSTD_WINDOW_LOG}",
            "-T0",
            "--check",
            "-f",
            "-o",
            str(output),
        ]
        out_fh = None
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    else:
        raise ValueError(f"unsupported compression: {compression}")
    assert proc.stdin is not None

    entries = walk_entries(rootfs)
    file_count = 0
    dir_count = 0
    link_count = 0
    skipped_special = 0

    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tf:
            for rel, full_path, st in entries:
                mode = stat.S_IMODE(st.st_mode)
                ti = tarfile.TarInfo(name=rel)
                ti.mtime = int(st.st_mtime)
                ti.uid = 0 if not rel.startswith("home/desktop") else 1000
                ti.gid = 0 if not rel.startswith("home/desktop") else 1000
                ti.uname = ""
                ti.gname = ""

                if stat.S_ISDIR(st.st_mode):
                    ti.type = tarfile.DIRTYPE
                    ti.mode = 0o1777 if rel == "tmp" else ((mode | 0o700) & 0o777)
                    tf.addfile(ti)
                    dir_count += 1
                elif stat.S_ISLNK(st.st_mode):
                    ti.type = tarfile.SYMTYPE
                    ti.linkname = os.readlink(full_path)
                    ti.mode = 0o777
                    tf.addfile(ti)
                    link_count += 1
                elif stat.S_ISREG(st.st_mode):
                    # Materialize every regular file independently (no hardlinks)
                    ti.type = tarfile.REGTYPE
                    ti.size = st.st_size
                    # Clear suid/sgid, keep owner rw + existing execute/group/other bits
                    clean_mode = (mode & 0o777) | 0o600
                    if rel == "etc/sudoers.d/portal-desktop":
                        clean_mode = 0o440
                    ti.mode = clean_mode
                    with open(full_path, "rb") as fh:
                        tf.addfile(ti, fh)
                    file_count += 1
                else:
                    skipped_special += 1
    finally:
        proc.stdin.close()

    rc = proc.wait()
    if out_fh is not None:
        out_fh.close()
    if rc != 0:
        raise RuntimeError(f"{compression} exited with status {rc}")

    print(
        f"Packed {output.name}: {file_count} files, {dir_count} dirs, "
        f"{link_count} symlinks (skipped {skipped_special} special nodes)"
    )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def split_file(path: Path, max_part_bytes: int) -> list[Path]:
    parts: list[Path] = []
    index = 0
    with open(path, "rb") as src:
        while True:
            remaining = max_part_bytes
            part_path = path.with_name(f"{path.name}.part{index:02d}")
            wrote = 0
            with open(part_path, "wb") as dst:
                while remaining > 0:
                    chunk = src.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    dst.write(chunk)
                    wrote += len(chunk)
                    remaining -= len(chunk)
            if wrote == 0:
                part_path.unlink(missing_ok=True)
                break
            parts.append(part_path)
            index += 1
    return parts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rootfs", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--compression", choices=("zstd", "xz"), default="zstd")
    parser.add_argument(
        "--max-part-bytes",
        type=int,
        default=0,
        help="Split archives larger than this many bytes into .partNN release assets",
    )
    args = parser.parse_args()

    pack(args.rootfs, args.output, compression=args.compression)

    digest = sha256_file(args.output)
    size = args.output.stat().st_size

    manifest = {
        "version": args.version,
        "url": args.url,
        "sha256": digest,
        "compressed_bytes": size,
        "source_commit": args.source_commit,
    }
    if args.max_part_bytes > 0 and size > args.max_part_bytes:
        base_url = args.url.rsplit("/", 1)[0]
        part_paths = split_file(args.output, args.max_part_bytes)
        manifest["parts"] = [
            {
                "url": f"{base_url}/{part.name}",
                "sha256": sha256_file(part),
                "compressed_bytes": part.stat().st_size,
            }
            for part in part_paths
        ]
        manifest["url"] = manifest["parts"][0]["url"]
        args.output.unlink()

    args.manifest.parent.mkdir(parents=True, exist_ok=True)
    args.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
