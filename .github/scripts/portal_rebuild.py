#!/usr/bin/env python3
"""Keep the [portal] pacman repository installable on Arch Linux ARM.

Every [portal] package is built against one snapshot of Arch Linux ARM
(ALARM). Its exact pins (kwin's Qt and Plasma series, the sonames it links)
stop matching when ALARM moves on, and then `pacman -Syu` on an Arch workspace
fails until the package is rebuilt. Because [portal] sits above [core] and
[extra], a newer ALARM release of the same package never reaches users either
until the [portal] package is rebased onto it.

pacman itself decides whether a workspace still resolves
(resolve-in-container.sh); this script reads its answer, checks the linked
libraries that have no versioned provide, compares versions with ALARM and
plans what to build. Automatic rebuilds build the commit the live package
came from (its pkg/<base>/<version> tag), never unpublished work on main.

Subcommands:
  check        decide, per package base, whether to rebuild, rebase or ask
               for attention, and write the build plan
  set-version  set pkgver/pkgrel in a PKGBUILD (or print its version)
  pkgrel       print the pkgrel a build must use to supersede the published
               package (used by the manual Build ArchPortal Packages workflow)
  upstreams    print the bases that follow a GitHub repository's releases
  source-tags  print the pkg/<base>/<version> tag for built packages
  stage        assemble the next repository from the live assets and new
               packages
  verify-db    check a regenerated portal.db against the live one
  report       open, update or close the per-package GitHub issues

Only the standard library is used. Python 3.14 decompresses zstd itself;
older interpreters use the zstd command.
"""

from __future__ import annotations

import argparse
import bz2
import gzip
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

USER_AGENT = "archportal-rebuild"
ALARM_REPOS = ("core", "extra")
# A mirror that serves a truncated or empty database must not look like
# "nothing changed".
MIN_PACKAGES = {"core": 100, "extra": 1000}
# What to do when ALARM ships a newer upstream release of a [portal] base.
# "auto": move pkgver to ALARM's release, rebuild and publish (a new release
# series, e.g. Plasma 6.8 -> 6.9, is built and gated but held until a person
# publishes it). Anything else: open an issue, since the source cannot be
# moved mechanically (fakeroot follows a git tag).
# "follow": like "auto", and a new release series publishes too. For bases
# with no Portal patches whose upstream starts a series every month (KDE
# Frameworks), where holding each one for a person would only leave [portal]
# behind ALARM.
REBASE_POLICY = {"kwin": "auto", "xorg-xwayland": "auto", "quickshell": "auto", "purpose": "follow"}
# mesa does not follow ALARM. It is Portal's graphics driver, built from the
# same source as the one in Debian workspaces, and moves when Portal approves a
# driver: the newest mesa_layer.vetted entry of Portal's update-policy.json.
# Driver 27.0.0-20261223 is pkgver 27.0.0.20261223. Older drivers were built
# from another source and have no archive to build a package from.
DRIVER_BASE = "mesa"
DRIVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)-(\d{8})$")
FIRST_DRIVER = 20261223
# Desktop shells ALARM does not ship follow their own releases on GitHub. A new
# major version (3.x -> 4.0) may change what Portal sets up around the shell, so
# it opens an issue and waits for publish_series_upgrade; until then the package
# still gets every rebuild ALARM makes necessary.
UPSTREAM_RELEASES = {"caelestia-kde": "caelestia-kde/caelestia"}
RELEASE_TAG_RE = re.compile(r"^v?(\d+(?:\.\d+)+)$")
MANUAL_REBASE_HINT = {
    "mesa": "mesa is Portal's graphics driver; release one based on the new Mesa from Portal's patches/mesa and approve it",
    "fakeroot": "fakeroot is built from an eworm-de/fakeroot tag; move the source tag by hand",
}
ISSUE_TITLE = "[portal] {base}: automatic rebuild needs attention"
# "retry" is recorded when a build succeeded but did not go live, so the next
# run builds it again instead of treating it as a known problem.
FINGERPRINT_RE = re.compile(r"<!-- portal-rebuild fingerprint=([0-9a-f]+|retry) -->")
RETRY_FINGERPRINT = "retry"
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_ERROR = 2


class CheckError(Exception):
    """The check could not be completed; the caller must fail closed."""


class NotFound(CheckError):
    pass


# --------------------------------------------------------------------------
# Version comparison (a port of libalpm's alpm_pkg_vercmp / rpmvercmp)


def _isalpha(c: str) -> bool:
    return ("a" <= c <= "z") or ("A" <= c <= "Z")


def _isdigit(c: str) -> bool:
    return "0" <= c <= "9"


def _isalnum(c: str) -> bool:
    return _isalpha(c) or _isdigit(c)


def rpmvercmp(a: str, b: str) -> int:
    if a == b:
        return 0
    one = two = 0
    ptr1 = ptr2 = 0
    la, lb = len(a), len(b)
    while one < la and two < lb:
        while one < la and not _isalnum(a[one]):
            one += 1
        while two < lb and not _isalnum(b[two]):
            two += 1
        if not (one < la and two < lb):
            break
        if (one - ptr1) != (two - ptr2):
            return -1 if (one - ptr1) < (two - ptr2) else 1
        ptr1, ptr2 = one, two
        if _isdigit(a[ptr1]):
            while ptr1 < la and _isdigit(a[ptr1]):
                ptr1 += 1
            while ptr2 < lb and _isdigit(b[ptr2]):
                ptr2 += 1
            isnum = True
        else:
            while ptr1 < la and _isalpha(a[ptr1]):
                ptr1 += 1
            while ptr2 < lb and _isalpha(b[ptr2]):
                ptr2 += 1
            isnum = False
        seg1, seg2 = a[one:ptr1], b[two:ptr2]
        if not seg1:
            return -1
        if not seg2:
            return 1 if isnum else -1
        if isnum:
            seg1 = seg1.lstrip("0")
            seg2 = seg2.lstrip("0")
            if len(seg1) != len(seg2):
                return 1 if len(seg1) > len(seg2) else -1
        if seg1 != seg2:
            return -1 if seg1 < seg2 else 1
        one, two = ptr1, ptr2
    if one >= la and two >= lb:
        return 0
    rest1 = a[one] if one < la else ""
    rest2 = b[two] if two < lb else ""
    if (not rest1 and not _isalpha(rest2 or "\0")) or _isalpha(rest1 or "\0"):
        return -1
    return 1


def parse_evr(version: str) -> tuple[str, str, str | None]:
    """Split [epoch:]version[-release] like libalpm's parseEVR."""
    i = 0
    while i < len(version) and _isdigit(version[i]):
        i += 1
    if i < len(version) and version[i] == ":":
        epoch = version[:i] or "0"
        rest = version[i + 1 :]
    else:
        epoch = "0"
        rest = version
    if "-" in rest:
        ver, rel = rest.rsplit("-", 1)
        return epoch, ver, rel
    return epoch, rest, None


def vercmp(a: str, b: str) -> int:
    if a == b:
        return 0
    e1, v1, r1 = parse_evr(a)
    e2, v2, r2 = parse_evr(b)
    ret = rpmvercmp(e1, e2)
    if ret == 0:
        ret = rpmvercmp(v1, v2)
        if ret == 0 and r1 is not None and r2 is not None:
            ret = rpmvercmp(r1, r2)
    return ret


def upstream_version(version: str) -> str:
    """[epoch:]pkgver without the pkgrel."""
    epoch, ver, _ = parse_evr(version)
    return ver if epoch == "0" else f"{epoch}:{ver}"


def release_series(version: str) -> str:
    """epoch and the first two components of pkgver (6.8.3 -> 0:6.8)."""
    epoch, ver, _ = parse_evr(version)
    return f"{epoch}:" + ".".join(re.split(r"[._+~-]", ver)[:2])


@dataclass(frozen=True)
class Dep:
    name: str
    op: str | None = None
    version: str | None = None

    def __str__(self) -> str:
        return self.name if self.op is None else f"{self.name}{self.op}{self.version}"


# Versions may carry an epoch ("mesa=1:27.0.0"); an optdepends description
# starts with ": ".
_DEP_RE = re.compile(r"^([^<>=:\s]+)\s*(?:(>=|<=|=|<|>)\s*(\S+?))?(?::\s.*)?$")


def parse_dep(text: str) -> Dep:
    m = _DEP_RE.match(text.strip())
    if not m:
        raise CheckError(f"cannot parse dependency {text!r}")
    return Dep(m.group(1), m.group(2), m.group(3))


# --------------------------------------------------------------------------
# Archives, repository databases and packages


def zstd_decompress(data: bytes) -> bytes:
    try:
        from compression import zstd  # type: ignore[import-not-found]

        return zstd.decompress(data)
    except ImportError:
        pass
    exe = shutil.which("zstd")
    if not exe:
        raise CheckError("zstd is needed to read .zst archives (install zstd or use Python 3.14)")
    proc = subprocess.run([exe, "-dcq"], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise CheckError(f"zstd failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def decompress(data: bytes, what: str) -> bytes:
    try:
        if data[:4] == b"\x28\xb5\x2f\xfd":
            return zstd_decompress(data)
        if data[:6] == b"\xfd7zXZ\x00":
            return lzma.decompress(data)
        if data[:2] == b"\x1f\x8b":
            return gzip.decompress(data)
        if data[:3] == b"BZh":
            return bz2.decompress(data)
    except (OSError, EOFError, lzma.LZMAError, ValueError) as exc:
        raise CheckError(f"{what}: corrupt or truncated archive ({exc})") from exc
    return data


def open_tar(path: Path) -> tarfile.TarFile:
    data = decompress(path.read_bytes(), str(path))
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:")
        tf.getmembers()
    except (tarfile.TarError, EOFError) as exc:
        raise CheckError(f"{path}: not a readable tar archive ({exc})") from exc
    return tf


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class RepoPkg:
    name: str
    version: str
    repo: str
    fields: dict[str, list[str]]
    files: list[str] | None = None

    def _list(self, key: str) -> list[str]:
        return self.fields.get(key, [])

    @property
    def base(self) -> str:
        return (self.fields.get("BASE") or [self.name])[0]

    @property
    def depends(self) -> list[str]:
        return self._list("DEPENDS")

    @property
    def makedepends(self) -> list[str]:
        return self._list("MAKEDEPENDS")

    @property
    def provides(self) -> list[str]:
        return self._list("PROVIDES")

    @property
    def conflicts(self) -> list[str]:
        return self._list("CONFLICTS")

    @property
    def filename(self) -> str:
        return (self.fields.get("FILENAME") or [""])[0]

    @property
    def sha256(self) -> str:
        return (self.fields.get("SHA256SUM") or [""])[0]


def parse_desc(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur: str | None = None
    for line in text.split("\n"):
        if len(line) > 2 and line.startswith("%") and line.endswith("%"):
            cur = line[1:-1]
            out.setdefault(cur, [])
        elif line == "":
            cur = None
        elif cur is not None:
            out[cur].append(line)
    return out


def read_db(path: Path, repo: str) -> dict[str, RepoPkg]:
    """Read a pacman sync database (.db or .files).

    Entries may keep %DEPENDS% and friends in `desc` or in a separate
    `depends` member (older repo-add, which ALARM still uses); `files`
    members carry %FILES%.
    """
    tf = open_tar(path)
    entries: dict[str, dict[str, list[str]]] = {}
    for member in tf.getmembers():
        if not member.isfile():
            continue
        entry, _, leaf = member.name.rpartition("/")
        if not entry or leaf not in ("desc", "depends", "files"):
            continue
        fh = tf.extractfile(member)
        if fh is None:
            continue
        entries.setdefault(entry, {}).update(parse_desc(fh.read().decode("utf-8", errors="replace")))
    pkgs: dict[str, RepoPkg] = {}
    for entry, fields in entries.items():
        name = (fields.get("NAME") or [None])[0]
        version = (fields.get("VERSION") or [None])[0]
        if not name or not version:
            raise CheckError(f"{path}: entry {entry} has no %NAME% or %VERSION%")
        if name in pkgs:
            raise CheckError(f"{path}: {name} appears twice")
        files = fields.pop("FILES", None)
        pkgs[name] = RepoPkg(name, version, repo, fields, files)
    if repo in MIN_PACKAGES and len(pkgs) < MIN_PACKAGES[repo]:
        raise CheckError(f"{path}: only {len(pkgs)} packages, expected at least {MIN_PACKAGES[repo]}")
    return pkgs


def parse_kv(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#") or " = " not in line:
            continue
        key, value = line.split(" = ", 1)
        out.setdefault(key.strip(), []).append(value.strip())
    return out


def split_pkg_ref(ref: str) -> tuple[str, str]:
    """`name-[epoch:]pkgver-pkgrel-arch` -> (name, version)."""
    parts = ref.rsplit("-", 3)
    if len(parts) != 4:
        raise CheckError(f"cannot parse package reference {ref!r}")
    name, ver, rel, _arch = parts
    return name, f"{ver}-{rel}"


ELF_MAGIC = b"\x7fELF"


def elf_needed(data: bytes, what: str) -> list[str]:
    """Return the DT_NEEDED entries of an ELF image."""
    if data[:4] != ELF_MAGIC or len(data) < 0x40:
        raise CheckError(f"{what}: not an ELF file")
    cls, endian = data[4], data[5]
    e = "<" if endian == 1 else ">"
    try:
        phdrs = []
        if cls == 2:
            phoff = struct.unpack_from(e + "Q", data, 0x20)[0]
            phentsize, phnum = struct.unpack_from(e + "HH", data, 0x36)
            for i in range(phnum):
                t = struct.unpack_from(e + "IIQQQQQQ", data, phoff + i * phentsize)
                phdrs.append((t[0], t[2], t[3], t[5]))  # type, offset, vaddr, filesz
            dyn_fmt, dyn_size = e + "qQ", 16
        elif cls == 1:
            phoff = struct.unpack_from(e + "I", data, 0x1C)[0]
            phentsize, phnum = struct.unpack_from(e + "HH", data, 0x2A)
            for i in range(phnum):
                t = struct.unpack_from(e + "IIIIIIII", data, phoff + i * phentsize)
                phdrs.append((t[0], t[1], t[2], t[4]))
            dyn_fmt, dyn_size = e + "iI", 8
        else:
            raise CheckError(f"{what}: unknown ELF class {cls}")
        dynamic = [p for p in phdrs if p[0] == 2]
        if not dynamic:
            return []
        off, end = dynamic[0][1], dynamic[0][1] + dynamic[0][3]
        tags: list[tuple[int, int]] = []
        while off + dyn_size <= end:
            tag, val = struct.unpack_from(dyn_fmt, data, off)
            off += dyn_size
            if tag == 0:
                break
            tags.append((tag, val))
        strtab_vaddr = next((v for t, v in tags if t == 5), None)
        if strtab_vaddr is None:
            raise CheckError(f"{what}: dynamic section without DT_STRTAB")
        strtab = None
        for ptype, poff, pvaddr, pfilesz in phdrs:
            if ptype == 1 and pvaddr <= strtab_vaddr < pvaddr + pfilesz:
                strtab = strtab_vaddr - pvaddr + poff
                break
        if strtab is None:
            raise CheckError(f"{what}: DT_STRTAB outside any PT_LOAD segment")
        out = []
        for t, v in tags:
            if t == 1:
                start = strtab + v
                out.append(data[start : data.index(b"\0", start)].decode("utf-8", errors="replace"))
        return out
    except (struct.error, ValueError) as exc:
        raise CheckError(f"{what}: malformed ELF ({exc})") from exc


@dataclass
class Package:
    path: Path
    name: str
    base: str
    version: str
    builddate: int
    depends: list[str]
    makedepends: list[str]
    provides: list[str]
    conflicts: list[str]
    installed: dict[str, str]
    files: list[str]
    needed: dict[str, list[str]] = field(default_factory=dict)  # soname -> ELF paths

def read_package(path: Path) -> Package:
    tf = open_tar(path)
    pkginfo: dict[str, list[str]] | None = None
    buildinfo: dict[str, list[str]] | None = None
    files: list[str] = []
    needed: dict[str, list[str]] = {}
    for member in tf.getmembers():
        name = member.name
        if name in (".PKGINFO", ".BUILDINFO"):
            fh = tf.extractfile(member)
            kv = parse_kv(fh.read().decode("utf-8", errors="replace") if fh else "")
            if name == ".PKGINFO":
                pkginfo = kv
            else:
                buildinfo = kv
            continue
        if name.startswith("."):
            continue
        files.append(name + "/" if member.isdir() else name)
        if not member.isfile():
            continue
        fh = tf.extractfile(member)
        if fh is None:
            continue
        data = fh.read()
        if data[:4] != ELF_MAGIC:
            continue
        for soname in elf_needed(data, f"{path.name}:{name}"):
            needed.setdefault(soname, []).append(name)
    if pkginfo is None:
        raise CheckError(f"{path}: no .PKGINFO")
    if buildinfo is None:
        raise CheckError(f"{path}: no .BUILDINFO")
    installed: dict[str, str] = {}
    for ref in buildinfo.get("installed", []):
        pname, pver = split_pkg_ref(ref)
        installed[pname] = pver
    return Package(
        path=path,
        name=pkginfo["pkgname"][0],
        base=pkginfo.get("pkgbase", pkginfo["pkgname"])[0],
        version=pkginfo["pkgver"][0],
        builddate=int(pkginfo.get("builddate", ["0"])[0]),
        depends=pkginfo.get("depend", []),
        makedepends=pkginfo.get("makedepend", []),
        provides=pkginfo.get("provides", []),
        conflicts=pkginfo.get("conflict", []),
        installed=installed,
        files=files,
        needed=needed,
    )


def package_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*.pkg.tar.*") if not p.name.endswith(".sig"))


# --------------------------------------------------------------------------
# Fetching


def download(url: str, dest: Path, attempts: int = 4) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    delay = 5.0
    err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=300) as resp:
                tmp = dest.with_name(dest.name + ".part")
                with open(tmp, "wb") as out:
                    shutil.copyfileobj(resp, out, 1 << 20)
                expected = resp.headers.get("Content-Length")
                if expected is not None and tmp.stat().st_size != int(expected):
                    raise CheckError(f"{url}: short read ({tmp.stat().st_size} of {expected} bytes)")
                tmp.replace(dest)
                return dest
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NotFound(f"{url}: 404") from exc
            err = exc
        except (urllib.error.URLError, OSError, CheckError) as exc:
            err = exc
        if attempt < attempts:
            print(f"warning: {url}: {err}; retrying in {delay:.0f}s", file=sys.stderr)
            time.sleep(delay)
            delay *= 3
    raise CheckError(f"{url}: download failed ({err})")


class Source:
    """A remote base URL or a local directory holding repository files."""

    def __init__(self, spec: str, cache: Path):
        self.spec = spec.rstrip("/")
        self.remote = spec.startswith(("http://", "https://"))
        self.cache = cache

    def get(self, *names: str, sha256: str | None = None) -> Path:
        for name in names:
            if not self.remote:
                local = Path(self.spec) / Path(name).name
                if local.is_file():
                    return local
                continue
            dest = self.cache / name.replace("/", "_")
            if sha256 and dest.is_file() and sha256_file(dest) == sha256:
                return dest
            try:
                return download(f"{self.spec}/{name}", dest)
            except NotFound:
                continue
        raise NotFound(f"{self.spec}: none of {', '.join(names)} found")


def portal_db(source: Source, kind: str) -> dict[str, RepoPkg]:
    return read_db(source.get(f"portal.{kind}", f"portal.{kind}.tar.gz"), "portal")


def fetch_published(source: Source, entry: RepoPkg) -> Package:
    if not entry.filename or not entry.sha256:
        raise CheckError(f"[portal] {entry.name} has no %FILENAME% or %SHA256SUM%")
    path = source.get(entry.filename, sha256=entry.sha256)
    digest = sha256_file(path)
    if digest != entry.sha256:
        raise CheckError(f"{entry.filename}: sha256 {digest} does not match portal.db ({entry.sha256})")
    pkg = read_package(path)
    if (pkg.name, pkg.version) != (entry.name, entry.version):
        raise CheckError(f"{entry.filename} is {pkg.name} {pkg.version}, portal.db says {entry.name} {entry.version}")
    return pkg


# --------------------------------------------------------------------------
# PKGBUILD and pkgrel


@dataclass
class PkgbuildVersion:
    epoch: str | None
    pkgver: str
    pkgrel: str

    def full(self, pkgrel: str | None = None, pkgver: str | None = None) -> str:
        base = f"{pkgver or self.pkgver}-{pkgrel or self.pkgrel}"
        return f"{self.epoch}:{base}" if self.epoch and self.epoch != "0" else base

    def upstream(self) -> str:
        return upstream_version(self.full())


def parse_pkgbuild(text: str, where: str) -> PkgbuildVersion:
    values: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^(pkgver|pkgrel|epoch)=(.*)$", line.strip())
        if m:
            values[m.group(1)] = m.group(2).strip().strip("'\"")
    for key in ("pkgver", "pkgrel"):
        if key not in values:
            raise CheckError(f"{where}: no {key}=")
        if "$" in values[key] or "`" in values[key]:
            raise CheckError(f"{where}: {key} is not a literal")
    return PkgbuildVersion(values.get("epoch"), values["pkgver"], values["pkgrel"])


def read_pkgbuild(path: Path) -> PkgbuildVersion:
    return parse_pkgbuild(path.read_text(encoding="utf-8"), str(path))


def set_pkgbuild_version(path: Path, pkgver: str | None, pkgrel: str | None) -> None:
    text = path.read_text(encoding="utf-8")
    for key, value in (("pkgver", pkgver), ("pkgrel", pkgrel)):
        if value is None:
            continue
        if not re.fullmatch(r"[A-Za-z0-9._+~]+", value):
            raise CheckError(f"refusing to write {key}={value!r}")
        text, n = re.subn(rf"(?m)^{key}=.*$", f"{key}={value}", text)
        if n != 1:
            raise CheckError(f"{path}: expected one {key}= line, found {n}")
    path.write_text(text, encoding="utf-8", newline="\n")


def bump_pkgrel(rel: str) -> str:
    parts = rel.split(".")
    if not all(p.isdigit() for p in parts):
        raise CheckError(f"cannot bump non-numeric pkgrel {rel!r}")
    if len(parts) == 1:
        return f"{rel}.1"
    parts[-1] = str(int(parts[-1]) + 1)
    return ".".join(parts)


def target_pkgrel(pkgbuild: PkgbuildVersion, live: str | None) -> tuple[str, str]:
    """Pick the pkgrel for a new build so it supersedes the published package.

    The PKGBUILD's pkgrel is a floor: when it does not already sort above the
    published package of the same pkgver, the published pkgrel's last field
    is incremented (3.1 -> 3.2, 3.9 -> 3.10, 3 -> 3.1). A PKGBUILD whose
    pkgver is older than the published one is refused.
    """
    if live is None:
        return pkgbuild.pkgrel, "nothing is published yet"
    c = vercmp(pkgbuild.upstream(), upstream_version(live))
    if c < 0:
        raise CheckError(f"PKGBUILD is at {pkgbuild.full()}, older than the published {live}")
    if c > 0:
        return pkgbuild.pkgrel, f"new pkgver; published is {live}"
    if vercmp(pkgbuild.full(), live) > 0:
        return pkgbuild.pkgrel, f"PKGBUILD pkgrel already supersedes {live}"
    _, _, live_rel = parse_evr(live)
    rel = bump_pkgrel(live_rel or "0")
    if vercmp(pkgbuild.full(rel), live) <= 0:
        raise CheckError(f"bumped pkgrel {rel} does not supersede {live}")
    return rel, f"next pkgrel after published {live}"


# --------------------------------------------------------------------------
# Published sources
#
# Publishing tags the commit a package was built from as
# pkg/<base>/<version>. An automatic rebuild builds that commit again, so
# work in progress on main never blocks a rebuild and never ships by accident.


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise CheckError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def git_maybe(cwd: Path, *args: str) -> str | None:
    proc = subprocess.run(["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def source_tag(base: str, version: str) -> str:
    # ":" (an epoch) is not allowed in a git ref.
    return f"pkg/{base}/{version.replace(':', '_')}"


def tag_commit(packages_dir: Path, tag: str) -> str | None:
    return git_maybe(packages_dir, "rev-parse", "--verify", "-q", f"refs/tags/{tag}^{{commit}}")


def base_tree(packages_dir: Path, rev: str, base: str) -> str | None:
    """The tree of packages/<base> at `rev` (paths are relative to packages_dir)."""
    return git_maybe(packages_dir, "rev-parse", "--verify", "-q", f"{rev}:./{base}")


def pkgbuild_at(packages_dir: Path, rev: str, base: str) -> PkgbuildVersion:
    text = git(packages_dir, "show", f"{rev}:./{base}/PKGBUILD")
    return parse_pkgbuild(text, f"{rev[:10]}:packages/{base}/PKGBUILD")


# --------------------------------------------------------------------------
# pacman's verdict
#
# resolve-in-container.sh asks pacman to resolve every [portal] package plus
# the rootfs package list, with [portal] above ALARM and without it. pacman is
# the authority on whether `pacman -Syu` works; this only reads its answer.

UNSAT_RE = re.compile(r"unable to satisfy dependency '([^']+)' required by (\S+)")
CONFLICT_RE = re.compile(r"^:: (\S+) and (\S+) are in conflict")
SKIP_LINES = ("error: failed to prepare transaction",)


@dataclass
class Resolution:
    ok: bool
    alarm_ok: bool
    unsatisfied: list[tuple[str, str]]  # (dependency, required by)
    conflicts: list[tuple[str, str]]
    errors: list[str]
    alarm_errors: list[str]


def read_resolution(directory: Path) -> Resolution:
    def part(name: str) -> tuple[int, list[str]]:
        log, code = directory / f"{name}.log", directory / f"{name}.exit"
        if not log.is_file() or not code.is_file():
            raise CheckError(f"{directory}: pacman left no {name} result")
        return int(code.read_text().strip()), log.read_text(encoding="utf-8", errors="replace").splitlines()

    def problems(lines: list[str]) -> list[str]:
        return [ln for ln in lines if ln.startswith(("error:", ":: ")) and not ln.startswith(SKIP_LINES)]

    rc, lines = part("with-portal")
    arc, alines = part("alarm-only")
    unsat: list[tuple[str, str]] = []
    conflicts: list[tuple[str, str]] = []
    for ln in lines:
        m = UNSAT_RE.search(ln)
        if m and (m.group(1), m.group(2)) not in unsat:
            unsat.append((m.group(1), m.group(2)))
        m = CONFLICT_RE.match(ln)
        if m and (m.group(1), m.group(2)) not in conflicts:
            conflicts.append((m.group(1), m.group(2)))
    errors = [ln for ln in problems(lines) if not UNSAT_RE.search(ln) and not CONFLICT_RE.match(ln)]
    if rc != 0 and not (unsat or conflicts or errors):
        errors = lines[-5:] or [f"pacman exited {rc} without output"]
    return Resolution(rc == 0, arc == 0, unsat, conflicts, errors, problems(alines)[:10])


def pkg_ref_name(ref: str) -> str:
    """`name-[epoch:]pkgver-pkgrel` -> name; a bare name stays as it is."""
    parts = ref.rsplit("-", 2)
    return parts[0] if len(parts) == 3 and parts[1][:1].isdigit() else ref


@dataclass
class ResolutionFindings:
    rebuild: dict[str, list[str]] = field(default_factory=dict)  # base -> reasons
    reverse: dict[str, list[str]] = field(default_factory=dict)  # base -> ALARM packages that need another version
    attention: list[str] = field(default_factory=list)  # not attributable to one base
    warnings: list[str] = field(default_factory=list)


def resolution_findings(res: Resolution, portal: dict[str, RepoPkg]) -> ResolutionFindings:
    out = ResolutionFindings()
    if res.ok:
        return out
    owner: dict[str, RepoPkg] = dict(portal)
    for pkg in portal.values():
        for text in pkg.provides:
            try:
                owner.setdefault(parse_dep(text).name, pkg)
            except CheckError:
                continue
    failing = {req for _, req in res.unsatisfied if req in portal}
    for dep, req in res.unsatisfied:
        if req in portal:
            out.rebuild.setdefault(portal[req].base, []).append(
                f"pacman: {req} needs {dep}, which ALARM no longer provides"
            )
            continue
        try:
            d = parse_dep(dep)
        except CheckError:
            continue
        target = owner.get(d.name)
        # An unversioned need of a [portal] package that fails itself is
        # pacman following the failure up the tree, not a problem of its own.
        if target is not None and d.op is not None and target.name not in failing:
            out.reverse.setdefault(target.base, []).append(
                f"pacman: {req} [ALARM] needs {dep}; [portal] has {target.name} {target.version}"
            )
    for a, b in res.conflicts:
        for ref in (a, b):
            name = pkg_ref_name(ref)
            if name in portal:
                out.reverse.setdefault(portal[name].base, []).append(f"pacman: {a} and {b} are in conflict")
    if out.rebuild or out.reverse:
        return out
    detail = [f"{req} needs {dep}" for dep, req in res.unsatisfied[:10]]
    detail += [f"{a} and {b} are in conflict" for a, b in res.conflicts[:10]] + res.errors[:10]
    if res.alarm_ok:
        out.attention.append(
            "pacman cannot install an Arch workspace with [portal], but can without it: " + "; ".join(detail)
        )
    else:
        out.warnings.append(
            "pacman cannot resolve the workspace package list from ALARM alone either, so this is not "
            "caused by [portal]: " + "; ".join(res.alarm_errors[:5] or detail)
        )
    return out


# --------------------------------------------------------------------------
# Linked libraries
#
# Libraries with a versioned soname provide (libinput.so=10-64) are
# dependencies of the [portal] packages, so pacman catches those. This is the
# backstop for the others: every DT_NEEDED soname must still be shipped in
# /usr/lib by some package.


def build_inputs(pkgs: list[Package], alarm: dict[str, dict[str, RepoPkg]]) -> list[str]:
    """ALARM's current versions of what `pkgs` depend on and build with."""
    by_name: dict[str, RepoPkg] = {}
    provided: dict[str, RepoPkg] = {}
    for repo in ALARM_REPOS:
        for name, pkg in alarm[repo].items():
            by_name.setdefault(name, pkg)
            for text in pkg.provides:
                try:
                    provided.setdefault(parse_dep(text).name, pkg)
                except CheckError:
                    continue
    out: set[str] = set()
    for pkg in pkgs:
        for text in pkg.depends + pkg.makedepends:
            try:
                name = parse_dep(text).name
            except CheckError:
                continue
            found = by_name.get(name) or provided.get(name)
            if found is not None:
                out.add(f"{found.name}={found.version}")
    return sorted(out)


def check_sonames(packages: list[Package], files: dict[str, dict[str, RepoPkg]]) -> dict[str, list[str]]:
    shipped: set[str] = set()
    for repo in files.values():
        for pkg in repo.values():
            for path in pkg.files or []:
                if path.startswith("usr/lib/") and "/" not in path[8:] and path[8:]:
                    shipped.add(path[8:])
    if not shipped:
        raise CheckError("the .files databases list no libraries")
    for pkg in packages:
        for path in pkg.files:
            if path.startswith("usr/lib/") and "/" not in path[8:]:
                shipped.add(path[8:])
    out: dict[str, list[str]] = {}
    for pkg in packages:
        own_libs: set[str] = set()
        # Anywhere in the package: caelestia-hypr keeps its own in /opt.
        for path in pkg.files:
            base = path.rsplit("/", 1)[-1]
            if ".so" in base:
                own_libs.add(base)
        for soname, users in sorted(pkg.needed.items()):
            if soname in shipped or soname in own_libs:
                continue
            where = users[0] if len(users) == 1 else f"{users[0]} and {len(users) - 1} more"
            out.setdefault(pkg.name, []).append(f"{pkg.name}: {soname} (needed by {where}) is no longer shipped")
    return out


# --------------------------------------------------------------------------
# Planning

REPOSITORY = "repository"  # the plan entry for problems no single base owns


@dataclass
class BasePlan:
    base: str
    status: str = "ok"  # ok, build, blocked, manual, known, unpublished
    published: str | None = None
    packages: list[str] = field(default_factory=list)
    alarm: str | None = None
    action: str = "none"  # none, rebuild, rebase
    source: str | None = None  # commit to build
    source_ref: str | None = None  # where it came from (a pkg/ tag or main)
    target_pkgver: str | None = None
    target_pkgrel: str | None = None
    target_version: str | None = None
    pkgrel_reason: str | None = None
    update_sums: bool = False
    hold: bool = False
    rebuild: list[str] = field(default_factory=list)
    attention: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)  # ALARM versions it builds against
    fingerprint: str = ""
    issue: int | None = None
    issue_fingerprint: str | None = None

    @property
    def needs_issue(self) -> bool:
        return bool(self.attention or self.manual or self.hold)


def compute_fingerprint(plan: BasePlan) -> str:
    payload = {
        "base": plan.base,
        "status": plan.status,
        "action": plan.action,
        "target": plan.target_version,
        "hold": plan.hold,
        "rebuild": sorted(plan.rebuild),
        "attention": sorted(plan.attention),
        "manual": sorted(plan.manual),
        # A failed build is retried once what it builds against moves.
        "inputs": sorted(plan.inputs) if plan.status == "build" else [],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def known_issues(path: str | None) -> dict[str, tuple[int, str | None]]:
    """base -> (issue number, last recorded fingerprint) from `gh issue list --json`."""
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8") or "[]")
    pattern = re.compile(r"^\[portal\] (\S+): automatic rebuild needs attention$")
    out: dict[str, tuple[int, str | None]] = {}
    for issue in data:
        m = pattern.match(issue.get("title", ""))
        if not m:
            continue
        texts = [issue.get("body") or ""] + [c.get("body") or "" for c in issue.get("comments") or []]
        prints = [fp for t in texts for fp in FINGERPRINT_RE.findall(t)]
        base = m.group(1)
        if base not in out or issue["number"] < out[base][0]:
            out[base] = (issue["number"], prints[-1] if prints else None)
    return out


def settle(plan: BasePlan, issues: dict[str, tuple[int, str | None]], forced: bool) -> None:
    """Set status and fingerprint; a problem already reported unchanged is "known"."""
    if plan.status != "unpublished":
        if plan.attention:
            plan.status = "blocked"
        elif plan.action != "none":
            plan.status = "build"
        elif plan.manual:
            plan.status = "manual"
    if plan.base in issues:
        plan.issue, plan.issue_fingerprint = issues[plan.base]
    plan.fingerprint = compute_fingerprint(plan)
    # The fingerprint includes `hold`, so naming a held base in
    # publish_series changes it and the build runs again.
    if plan.status in ("build", "blocked", "manual") and plan.issue_fingerprint == plan.fingerprint and not forced:
        plan.status = "known"


def choose_source(plan: BasePlan, packages_dir: Path, from_main: bool) -> None:
    """Pick the commit to build: the published package's tag, or main."""
    head = git(packages_dir, "rev-parse", "HEAD").strip()
    if from_main:
        plan.source, plan.source_ref = head, "main"
        return
    tag = source_tag(plan.base, plan.published or "")
    commit = tag_commit(packages_dir, tag)
    if commit is None:
        plan.attention.append(
            f"No {tag} tag records which commit the live {plan.base} was built from. Publish "
            f"packages/{plan.base} once with from_main={plan.base}; later rebuilds use its tag."
        )
        return
    if plan.action == "rebase":
        # A rebase moves pkgver on main, so main must hold what is live.
        if base_tree(packages_dir, "HEAD", plan.base) != base_tree(packages_dir, commit, plan.base):
            plan.attention.append(
                f"packages/{plan.base} on main differs from {tag}, the source of the live package, so "
                f"a rebase would ship unpublished changes. Publish them with from_main={plan.base}, "
                "which rebases as well."
            )
            return
        plan.source, plan.source_ref = head, f"main (same packages/{plan.base} as {tag})"
        return
    plan.source, plan.source_ref = commit, tag


def approved_driver(policy: str) -> str | None:
    """The pkgver of the newest approved Portal driver in update-policy.json."""
    try:
        layer = json.loads(policy)["mesa_layer"]
        vetted, blocked = layer["vetted"], layer["blocked"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CheckError(f"Portal's update policy is unreadable: {exc!r}") from None
    drivers = []
    for version in vetted:
        m = DRIVER_RE.match(version)
        if m and version not in blocked and int(m.group(4)) >= FIRST_DRIVER:
            major, minor, patch, date = map(int, m.groups())
            drivers.append(((date, major, minor, patch), version.replace("-", ".")))
    return max(drivers)[1] if drivers else None


def upstream_releases(text: str) -> dict[str, str]:
    """base -> pkgver of the newest upstream release, from {base: release tag}."""
    try:
        tags = {str(base): str(tag) for base, tag in json.loads(text).items()}
    except (ValueError, AttributeError) as exc:
        raise CheckError(f"the list of upstream releases is unreadable: {exc!r}") from None
    return {base: m.group(1) for base, tag in tags.items() if (m := RELEASE_TAG_RE.match(tag))}


def plan_bases(
    packages_dir: Path,
    published: dict[str, list[Package]],
    rebuild_reasons: dict[str, list[str]],
    reverse: dict[str, list[str]],
    inputs: dict[str, list[str]],
    alarm: dict[str, dict[str, RepoPkg]],
    force: set[str],
    from_main: set[str],
    publish_series: set[str],
    issues: dict[str, tuple[int, str | None]],
    driver: str | None = None,
    releases: dict[str, str] | None = None,
) -> list[BasePlan]:
    plans = []
    for base in sorted(p.parent.name for p in packages_dir.glob("*/PKGBUILD")):
        plan = BasePlan(base)
        plans.append(plan)
        explicit = base in from_main or "all" in from_main
        forced = explicit or base in force or "all" in force
        pkgs = published.get(base, [])
        if pkgs:
            plan.packages = sorted(p.name for p in pkgs)
            plan.published = pkgs[0].version
        elif not explicit:
            plan.status = "unpublished"
            plan.warnings.append(f"{base} is not in the [portal] database")
            settle(plan, issues, forced)
            continue
        plan.rebuild += rebuild_reasons.get(base, [])
        plan.inputs = inputs.get(base, [])

        # ALARM's own release of this base.
        upstream = next((alarm[r][base] for r in ALARM_REPOS if base in alarm[r]), None)
        if upstream is not None and plan.published:
            plan.alarm = upstream.version
            ours = plan.published
            if parse_evr(upstream.version)[0] != parse_evr(ours)[0]:
                if vercmp(upstream_version(upstream.version), upstream_version(ours)) > 0:
                    plan.manual.append(f"ALARM moved {base} to epoch {parse_evr(upstream.version)[0]} ({upstream.version})")
            elif vercmp(upstream_version(upstream.version), upstream_version(ours)) > 0:
                if REBASE_POLICY.get(base) in ("auto", "follow"):
                    plan.action = "rebase"
                    plan.target_pkgver = parse_evr(upstream.version)[1]
                    plan.rebuild.append(f"ALARM moved {base} to {upstream.version}; [portal] has {ours}")
                    if (REBASE_POLICY[base] == "auto" and base not in publish_series
                            and release_series(upstream.version) != release_series(ours)):
                        plan.hold = True
                else:
                    hint = MANUAL_REBASE_HINT.get(base, "rebase the PKGBUILD by hand")
                    plan.manual.append(f"ALARM moved {base} to {upstream.version}; [portal] has {ours} ({hint})")
        # Portal's approved driver.
        if base == DRIVER_BASE and driver and plan.published:
            ours = parse_evr(plan.published)[1]
            if vercmp(driver, ours) > 0:
                plan.action = "rebase"
                plan.target_pkgver = driver
                plan.rebuild.append(f"Portal approved driver {driver}; [portal] has {ours}")
        # The shell's own newest release.
        if base in UPSTREAM_RELEASES and releases is not None and plan.published:
            ours = parse_evr(plan.published)[1]
            newest = releases.get(base)
            if newest is None:
                # GitHub not answering must not stop the other packages.
                plan.warnings.append(f"the newest release of {UPSTREAM_RELEASES[base]} could not be read")
            elif vercmp(newest, ours) > 0:
                if newest.split(".")[0] != ours.split(".")[0] and base not in publish_series:
                    plan.manual.append(
                        f"{UPSTREAM_RELEASES[base]} released {newest}, a new major version; [portal] has {ours}. "
                        f"Test it with Portal, then publish it with publish_series_upgrade={base}"
                    )
                else:
                    plan.action = "rebase"
                    plan.target_pkgver = newest
                    plan.rebuild.append(f"{UPSTREAM_RELEASES[base]} released {newest}; [portal] has {ours}")
        # ALARM packages that need another version: a rebase may be the fix.
        if plan.action == "rebase":
            plan.rebuild += reverse.get(base, [])
        else:
            plan.attention += reverse.get(base, [])
        if plan.action == "none" and (plan.rebuild or forced):
            plan.action = "rebuild"
            if not plan.rebuild:
                plan.rebuild.append(f"publishing packages/{base} from main" if explicit else "forced by the workflow input")

        if plan.action != "none":
            choose_source(plan, packages_dir, explicit)
        if plan.source:
            pkgbuild = pkgbuild_at(packages_dir, plan.source, base)
            try:
                if plan.action == "rebase" and pkgbuild.pkgver != plan.target_pkgver:
                    plan.target_pkgrel, plan.pkgrel_reason = "1", f"rebased from {plan.published}"
                    plan.update_sums = True
                else:
                    plan.target_pkgver = None  # the PKGBUILD is already there
                    plan.target_pkgrel, plan.pkgrel_reason = target_pkgrel(pkgbuild, plan.published)
                plan.target_version = pkgbuild.full(plan.target_pkgrel, plan.target_pkgver)
            except CheckError as exc:
                plan.attention.append(str(exc))
        settle(plan, issues, forced)
    return plans


STATUS_TEXT = {
    "ok": "up to date",
    "build": "rebuild",
    "blocked": "BLOCKED, needs attention",
    "manual": "needs a manual rebase",
    "known": "unchanged since the open issue",
    "unpublished": "not published",
}


def render_plan(plans: list[BasePlan]) -> str:
    lines = ["### [portal] packages and Arch Linux ARM", ""]
    lines.append("| Base | [portal] | ALARM | Decision |")
    lines.append("|---|---|---|---|")
    for p in plans:
        decision = STATUS_TEXT.get(p.status, p.status)
        if p.status == "build":
            decision = f"{p.action} as {p.target_version}" + (" (held: new release series)" if p.hold else "")
        if p.issue:
            decision += f" (#{p.issue})"
        lines.append(f"| {p.base} | {p.published or '-'} | {p.alarm or '-'} | {decision} |")
    lines.append("")
    for p in plans:
        detail = []
        if p.source:
            detail.append(f"Source: {p.source_ref} ({p.source[:10]})")
        for title, items in (
            ("Rebuild because", p.rebuild),
            ("Needs attention", p.attention),
            ("Manual work", p.manual),
            ("Warnings", p.warnings),
        ):
            if items:
                detail.append(f"{title}:")
                detail += [f"- {item}" for item in items]
        if detail:
            lines.append(f"<details><summary>{p.base}</summary>\n")
            lines += detail
            lines.append("\n</details>\n")
    return "\n".join(lines) + "\n"


def write_outputs(path: str | None, values: dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as out:
        for key, value in values.items():
            out.write(f"{key}={' '.join(value.split())}\n")


def append_summary(path: str | None, text: str) -> None:
    print(text)
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(text)


def annotate(kind: str, text: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{kind}::{text}")
    else:
        print(f"{kind}: {text}", file=sys.stderr)


# --------------------------------------------------------------------------
# Commands


def split_list(text: str | None) -> set[str]:
    return {s.strip() for s in (text or "").replace(" ", ",").split(",") if s.strip()}


def alarm_files(source: Source, repo: str, db_path: Path) -> dict[str, RepoPkg]:
    """The repo's .files database, reused while the .db is unchanged.

    The .files databases are large; scheduled runs keep them in a cache and
    download them again only when the matching .db changed.
    """
    name = f"{repo}/{repo}.files" if source.remote else f"{repo}.files"
    if source.remote:
        cached = source.cache / name.replace("/", "_")
        stamp = source.cache / f"{repo}.files.db-sha256"
        db_sha = sha256_file(db_path)
        if cached.is_file() and stamp.is_file() and stamp.read_text().strip() == db_sha:
            return read_db(cached, repo)
        path = source.get(name)
        stamp.write_text(db_sha)
        return read_db(path, repo)
    return read_db(source.get(name), repo)


def cmd_check(args: argparse.Namespace) -> int:
    packages_dir = Path(args.packages_dir)
    cache = Path(args.cache or tempfile.mkdtemp(prefix="portal-rebuild-"))
    alarm_src = Source(args.alarm, Path(args.alarm_cache or tempfile.mkdtemp(prefix="alarm-")))
    portal_src = Source(args.portal, cache)
    portal = portal_db(portal_src, "db")
    alarm: dict[str, dict[str, RepoPkg]] = {}
    db_paths: dict[str, Path] = {}
    for repo in ALARM_REPOS:
        db_paths[repo] = alarm_src.get(f"{repo}/{repo}.db" if alarm_src.remote else f"{repo}.db")
        alarm[repo] = read_db(db_paths[repo], repo)
    published: dict[str, list[Package]] = {}
    for entry in sorted(portal.values(), key=lambda p: p.name):
        published.setdefault(entry.base, []).append(fetch_published(portal_src, entry))
    all_pkgs = [p for pkgs in published.values() for p in pkgs]
    base_of = {p.name: p.base for p in all_pkgs}

    rebuild: dict[str, list[str]] = {}
    if args.soname_check == "always":
        files = {repo: alarm_files(alarm_src, repo, db_paths[repo]) for repo in ALARM_REPOS}
        for name, reasons in check_sonames(all_pkgs, files).items():
            rebuild.setdefault(base_of[name], []).extend(reasons)
    repo_plan = BasePlan(REPOSITORY)
    reverse: dict[str, list[str]] = {}
    if args.resolve:
        found = resolution_findings(read_resolution(Path(args.resolve)), portal)
        for base, reasons in found.rebuild.items():
            rebuild.setdefault(base, []).extend(reasons)
        reverse = found.reverse
        repo_plan.attention, repo_plan.warnings = found.attention, found.warnings
    else:
        repo_plan.warnings.append("pacman's resolution was not checked (no --resolve)")
    if args.soname_check != "always":
        repo_plan.warnings.append("linked libraries were not checked")

    issues = known_issues(args.issues_json)
    plans = plan_bases(
        packages_dir,
        published,
        rebuild,
        reverse,
        {base: build_inputs(pkgs, alarm) for base, pkgs in published.items()},
        alarm,
        split_list(args.force),
        split_list(args.from_main),
        split_list(args.publish_series_upgrade),
        issues,
        approved_driver(Path(args.driver_policy).read_text(encoding="utf-8")) if args.driver_policy else None,
        upstream_releases(Path(args.upstream_releases).read_text(encoding="utf-8")) if args.upstream_releases else None,
    )
    settle(repo_plan, issues, False)
    plans.append(repo_plan)
    append_summary(args.summary, render_plan(plans))
    for p in plans:
        for item in p.attention:
            annotate("warning" if p.status == "known" else "error", f"{p.base}: {item}")
        for item in p.manual:
            annotate("warning", f"{p.base}: {item}")
    matrix = [
        {
            "base": p.base,
            "source": p.source or "",
            "pkgver": p.target_pkgver or "",
            "pkgrel": p.target_pkgrel or "",
            "version": p.target_version or "",
            "update_sums": "true" if p.update_sums else "false",
            "publish": "false" if p.hold else "true",
        }
        for p in plans
        if p.status == "build"
    ]
    plan_json = {"bases": [asdict(p) | {"needs_issue": p.needs_issue} for p in plans], "matrix": matrix}
    if args.plan:
        Path(args.plan).write_text(json.dumps(plan_json, indent=2), encoding="utf-8", newline="\n")
    write_outputs(
        args.github_output,
        {
            "matrix": json.dumps(matrix),
            "has_builds": "true" if matrix else "false",
            "bases": ",".join(p["base"] for p in matrix),
        },
    )
    return EXIT_OK


def new_packages(dirs: list[str], bases: set[str]) -> list[Package]:
    pkgs = [read_package(p) for d in dirs for p in package_files(Path(d))]
    pkgs = [p for p in pkgs if p.base in bases]
    if {p.base for p in pkgs} != bases:
        raise CheckError(f"new packages cover {sorted({p.base for p in pkgs})}, expected {sorted(bases)}")
    return pkgs


def cmd_set_version(args: argparse.Namespace) -> int:
    path = Path(args.pkgbuild)
    if args.pkgver or args.pkgrel:
        set_pkgbuild_version(path, args.pkgver or None, args.pkgrel or None)
    v = read_pkgbuild(path)
    if (args.pkgver and v.pkgver != args.pkgver) or (args.pkgrel and v.pkgrel != args.pkgrel):
        raise CheckError(f"{path}: version is {v.full()} after editing")
    print(v.full())
    return EXIT_OK


def cmd_pkgrel(args: argparse.Namespace) -> int:
    pkgbuild = read_pkgbuild(Path(args.pkgbuild))
    base = args.base or Path(args.pkgbuild).resolve().parent.name
    try:
        portal = portal_db(Source(args.portal, Path(tempfile.mkdtemp(prefix="portal-pkgrel-"))), "db")
        live = next((p.version for p in portal.values() if p.base == base), None)
    except NotFound:
        live = None
    rel, why = target_pkgrel(pkgbuild, live)
    print(f"{base}: pkgrel {rel} ({why})", file=sys.stderr)
    print(rel)
    return EXIT_OK


def cmd_upstreams(args: argparse.Namespace) -> int:
    for base, repo in UPSTREAM_RELEASES.items():
        print(base, repo)
    return EXIT_OK


def cmd_source_tags(args: argparse.Namespace) -> int:
    """Print `<base> <tag>` for each base among the built packages."""
    versions: dict[str, set[str]] = {}
    for d in args.packages:
        for path in package_files(Path(d)):
            pkg = read_package(path)
            versions.setdefault(pkg.base, set()).add(pkg.version)
    wanted = split_list(args.bases) or set(versions)
    for base in sorted(wanted):
        if len(versions.get(base, ())) != 1:
            raise CheckError(f"{base}: expected one version among the packages, found {sorted(versions.get(base, ()))}")
        print(f"{base} {source_tag(base, next(iter(versions[base])))}")
    return EXIT_OK


def cmd_stage(args: argparse.Namespace) -> int:
    """Copy the live repo to --out, swapping in the new packages of --bases.

    Writes repo-add.list, repo-remove.list and replaced-assets.list to
    --lists for the repo-add step and the asset clean-up after upload.
    """
    live_dir, out, lists = Path(args.live), Path(args.out), Path(args.lists)
    live = read_db(live_dir / "portal.db.tar.gz", "portal")
    bases = split_list(args.bases)
    plan = {b["base"]: b for b in json.loads(Path(args.plan).read_text(encoding="utf-8"))["bases"]}
    for base in bases:
        now = next((p.version for p in live.values() if p.base == base), None)
        if base not in plan or now != plan[base]["published"]:
            raise CheckError(
                f"[portal] {base} is now {now}, the plan was made for "
                f"{plan.get(base, {}).get('published')}; rerun the workflow"
            )
    new_pkgs = new_packages(args.new, bases)
    for pkg in new_pkgs:
        want = plan[pkg.base]["target_version"]
        if pkg.version != want:
            raise CheckError(f"{pkg.name} was built as {pkg.version}, the plan says {want}")
        old = live.get(pkg.name)
        if old is not None and vercmp(pkg.version, old.version) <= 0:
            raise CheckError(f"{pkg.name} {pkg.version} does not supersede the published {old.version}")
    out.mkdir(parents=True, exist_ok=True)
    lists.mkdir(parents=True, exist_ok=True)
    replaced = {p.filename for p in live.values() if p.base in bases}
    for src in live_dir.iterdir():
        if src.is_file() and src.name not in replaced:
            shutil.copy2(src, out / src.name)
    added = []
    for pkg in new_pkgs:
        name = pkg.path.name.replace(":", "_")
        shutil.copy2(pkg.path, out / name)
        added.append(name)
    removed = sorted(n for n, p in live.items() if p.base in bases and n not in {q.name for q in new_pkgs})
    # LF even on Windows: the lists are read by bash in the container.
    (lists / "repo-add.list").write_text("".join(f"{n}\n" for n in added), encoding="utf-8", newline="\n")
    (lists / "repo-remove.list").write_text("".join(f"{n}\n" for n in removed), encoding="utf-8", newline="\n")
    (lists / "replaced-assets.list").write_text(
        "".join(f"{n}\n" for n in sorted(replaced - set(added))), encoding="utf-8", newline="\n"
    )
    print(f"staged {len(added)} new packages, removing {removed or 'nothing'}, replacing {sorted(replaced)}")
    return EXIT_OK


def cmd_verify_db(args: argparse.Namespace) -> int:
    bases = split_list(args.bases)
    new_pkgs = new_packages(args.packages, bases)
    problems: list[str] = []
    for kind in ("db", "files"):
        old = read_db(Path(args.old) / f"portal.{kind}.tar.gz", "portal")
        new = read_db(Path(args.new) / f"portal.{kind}.tar.gz", "portal")
        plain = Path(args.new) / f"portal.{kind}"
        if not plain.is_file() or sha256_file(plain) != sha256_file(Path(args.new) / f"portal.{kind}.tar.gz"):
            problems.append(f"portal.{kind} is not a copy of portal.{kind}.tar.gz")
        for name in sorted(set(old) | set(new)):
            o, n = old.get(name), new.get(name)
            in_bases = (o is not None and o.base in bases) or (n is not None and n.base in bases)
            if in_bases:
                continue
            if o is None or n is None or o.fields != n.fields or o.files != n.files:
                problems.append(f"{kind}: {name} changed although its base was not rebuilt")
        for pkg in new_pkgs:
            entry = new.get(pkg.name)
            fname = pkg.path.name.replace(":", "_")
            if entry is None:
                problems.append(f"{kind}: no {pkg.name} entry")
                continue
            if entry.version != pkg.version:
                problems.append(f"{kind}: {pkg.name} is {entry.version}, package is {pkg.version}")
            if entry.filename != fname:
                problems.append(f"{kind}: {pkg.name} %FILENAME% is {entry.filename}, expected {fname}")
            if entry.sha256 != sha256_file(pkg.path):
                problems.append(f"{kind}: {pkg.name} %SHA256SUM% does not match {fname}")
            if not (Path(args.new) / entry.filename).is_file():
                problems.append(f"{kind}: {entry.filename} is not staged")
            if kind == "files" and sorted(entry.files or []) != sorted(pkg.files):
                problems.append(f"files: {pkg.name} file list does not match the package")
        for name, entry in new.items():
            if not (Path(args.new) / entry.filename).is_file():
                problems.append(f"{kind}: {name} points at missing {entry.filename}")
    for p in problems:
        annotate("error", p)
    if not problems:
        print(f"portal.db: only {', '.join(sorted(bases))} changed; every entry has its file")
    return EXIT_OK if not problems else EXIT_FAIL


def gh(*args: str, input_text: str | None = None) -> str:
    proc = subprocess.run(["gh", *args], input=input_text, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise CheckError(f"gh {' '.join(args[:3])} failed: {proc.stderr.strip()}")
    return proc.stdout


def issue_actions(plan_json: dict, results: dict[str, str], published: set[str]) -> list[dict]:
    """Decide which issues to open, update or close.

    results: base -> build outcome ("success", "failure", ...) for planned
    builds; published: bases whose new packages went live.
    """
    actions = []
    for p in plan_json["bases"]:
        base, status = p["base"], p["status"]
        if status in ("known", "unpublished"):
            continue
        outcome = results.get(base)
        problems = []
        retry = False
        if status == "build" and outcome != "success":
            problems.append(f"The {p['action']} to {p['target_version']} failed ({outcome or 'not run'}); "
                            f"[portal] keeps {p['published']}.")
        if status == "build" and outcome == "success" and p["hold"]:
            problems.append(f"{p['target_version']} starts a new release series. It built and passed the "
                            "gates but is held: run the workflow with dry_run=false and "
                            f"publish_series_upgrade={base} to publish it after testing.")
        elif status == "build" and outcome == "success" and base not in published:
            # A failed gate or publish (another package still broken in the
            # live repo, a rejected tag push) is not this build's fault: retry
            # it next run, together with whatever else then needs a rebuild.
            problems.append(f"{p['target_version']} built but was not published; the next run "
                            "builds it again. See the run.")
            retry = True
        if status == "blocked":
            problems.append("No automatic rebuild until this is resolved.")
        if p["manual"] or problems or p["attention"]:
            if p["issue_fingerprint"] == p["fingerprint"] and not problems[:1]:
                continue
            actions.append({"op": "report", "base": base, "issue": p["issue"], "plan": p, "problems": problems,
                            "retry": retry})
        elif p["issue"]:
            actions.append({"op": "close", "base": base, "issue": p["issue"], "plan": p, "problems": []})
    return actions


def issue_text(action: dict, run_url: str) -> str:
    p = action["plan"]
    if p["base"] == REPOSITORY:
        header = "pacman's resolution of an Arch workspace with [portal]"
    else:
        header = f"[portal] {p['base']}: {p['published']}; ALARM: {p['alarm'] or 'absent'}"
    lines = [f"Run: {run_url}", "", header, ""]
    lines += action["problems"]
    for title, items in (
        ("Rebuild needed because", p["rebuild"]),
        ("Needs attention", p["attention"]),
        ("Manual work", p["manual"]),
    ):
        if items:
            lines += ["", f"{title}:"] + [f"- {i}" for i in items]
    fingerprint = RETRY_FINGERPRINT if action.get("retry") else p["fingerprint"]
    lines += ["", f"<!-- portal-rebuild fingerprint={fingerprint} -->"]
    return "\n".join(lines) + "\n"


def cmd_report(args: argparse.Namespace) -> int:
    plan_json = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    results = {}
    for path in Path(args.results).glob("*.json") if args.results and Path(args.results).is_dir() else []:
        r = json.loads(path.read_text(encoding="utf-8"))
        results[r["base"]] = r["outcome"]
    published = split_list(args.published)
    actions = issue_actions(plan_json, results, published)
    new_problems = 0
    for a in actions:
        title = ISSUE_TITLE.format(base=a["base"])
        if a["op"] == "close":
            if a["base"] == REPOSITORY:
                what = "an Arch workspace resolves again"
            else:
                what = f"[portal] {a['base']} is {a['plan']['published']} and needs nothing more"
            body = f"Resolved: {what}. Run: {args.run_url}\n"
            print(f"closing #{a['issue']} ({a['base']})")
            if not args.dry_run:
                gh("issue", "close", str(a["issue"]), "--comment", body)
            continue
        body = issue_text(a, args.run_url)
        new_problems += 1
        print(f"{'updating #' + str(a['issue']) if a['issue'] else 'opening issue'} for {a['base']}:\n{body}")
        if args.dry_run:
            continue
        if a["issue"]:
            gh("issue", "comment", str(a["issue"]), "--body-file", "-", input_text=body)
        else:
            gh("issue", "create", "--title", title, "--body-file", "-", input_text=body)
    return EXIT_FAIL if new_problems else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    def repo_args(p):
        p.add_argument("--alarm", required=True, help="ALARM mirror URL (.../aarch64) or a directory with core.db etc.")
        p.add_argument("--portal", required=True, help="[portal] repo URL or a directory with portal.db etc.")
        p.add_argument("--cache", help="directory for downloads")
        p.add_argument("--summary")

    p = sub.add_parser("check")
    repo_args(p)
    p.add_argument("--packages-dir", default="packages")
    p.add_argument("--alarm-cache", help="directory that keeps ALARM's .files databases between runs")
    p.add_argument("--resolve", help="directory with resolve-in-container.sh's results")
    p.add_argument("--soname-check", choices=("always", "never"), default="always")
    p.add_argument("--force", default="", help="bases to rebuild from their published source regardless, or 'all'")
    p.add_argument("--from-main", default="", help="bases to build and publish from main, or 'all'")
    p.add_argument("--publish-series-upgrade", default="", help="bases whose new release series may be published")
    p.add_argument("--issues-json", help="output of gh issue list --json number,title,body,comments")
    p.add_argument("--driver-policy", help="Portal's assets/update-policy.json, which approves drivers for mesa")
    p.add_argument("--upstream-releases", help="JSON object: base -> newest upstream release tag")
    p.add_argument("--plan", help="write the plan as JSON")
    p.add_argument("--github-output")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("set-version")
    p.add_argument("--pkgbuild", required=True)
    p.add_argument("--pkgver", default="")
    p.add_argument("--pkgrel", default="")
    p.set_defaults(func=cmd_set_version)

    p = sub.add_parser("pkgrel")
    p.add_argument("--pkgbuild", required=True)
    p.add_argument("--portal", required=True)
    p.add_argument("--base")
    p.set_defaults(func=cmd_pkgrel)

    p = sub.add_parser("upstreams")
    p.set_defaults(func=cmd_upstreams)

    p = sub.add_parser("source-tags")
    p.add_argument("--packages", required=True, nargs="+", help="directories with built packages")
    p.add_argument("--bases", default="", help="limit to these bases")
    p.set_defaults(func=cmd_source_tags)

    p = sub.add_parser("stage")
    p.add_argument("--live", required=True, help="directory with every live repo-aarch64 asset")
    p.add_argument("--new", required=True, nargs="+", help="directories with the new packages")
    p.add_argument("--bases", required=True)
    p.add_argument("--plan", required=True, help="the check's plan.json (published versions it expects)")
    p.add_argument("--out", required=True)
    p.add_argument("--lists", required=True, help="directory for the repo-add/remove and asset lists")
    p.set_defaults(func=cmd_stage)

    p = sub.add_parser("verify-db")
    p.add_argument("--old", required=True, help="directory with the live portal.db.tar.gz and portal.files.tar.gz")
    p.add_argument("--new", required=True, help="the staged repository directory")
    p.add_argument("--packages", required=True, nargs="+", help="directories with the new packages")
    p.add_argument("--bases", required=True)
    p.set_defaults(func=cmd_verify_db)

    p = sub.add_parser("report")
    p.add_argument("--plan", required=True)
    p.add_argument("--results", help="directory of per-base build results (*.json)")
    p.add_argument("--published", default="", help="bases whose packages went live")
    p.add_argument("--run-url", default="")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_report)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except CheckError as exc:
        annotate("error", str(exc))
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
