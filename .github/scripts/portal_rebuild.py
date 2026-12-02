#!/usr/bin/env python3
"""Keep the [portal] pacman repository installable on Arch Linux ARM.

Every [portal] package is built against one snapshot of Arch Linux ARM
(ALARM). Its exact pins (kwin's qt6-base=, mesa's libLLVM.so=) and the
sonames its ELF files link stop matching when ALARM moves on, and then
`pacman -Syu` on an Arch workspace fails, or a program stops starting, until
the package is rebuilt. Because [portal] sits above [core] and [extra], a
newer ALARM release of the same package never reaches users either until the
[portal] package is rebased onto it.

Subcommands:
  check        decide, per package base, whether to rebuild, rebase or ask
               for attention, and write the build plan
  verify       check freshly built packages against current ALARM before
               they are published
  set-version  set pkgver/pkgrel in a PKGBUILD
  pkgrel       print the pkgrel a build must use to supersede the published
               package (used by the manual Build ArchPortal Packages workflow)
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
import datetime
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
# moved mechanically (mesa follows a lfdevs fork tag, fakeroot a git tag).
REBASE_POLICY = {"kwin": "auto", "xorg-xwayland": "auto"}
MANUAL_REBASE_HINT = {
    "mesa": "mesa is built from a lfdevs/mesa-for-android-container tag; move the source to a fork tag based on the new release",
    "fakeroot": "fakeroot is built from an eworm-de/fakeroot tag; move the source tag by hand",
}
ISSUE_TITLE = "[portal] {base}: automatic rebuild needs attention"
FINGERPRINT_RE = re.compile(r"<!-- portal-rebuild fingerprint=([0-9a-f]+) -->")
# Lines a version bump changes; commits that only touch these are not
# "unpublished source changes".
BOOKKEEPING_RE = re.compile(
    r"^[+-](?:(?:pkgver|pkgrel|epoch)=.*"
    r"|\s*(?:sha256sums|sha512sums|b2sums|md5sums)=\(.*"
    r"|\s*'?(?:[0-9a-f]{32,128}|SKIP)'?\)?\s*)$"
)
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


def parse_deps_lenient(texts: list[str]) -> list[Dep]:
    """Parse another package's dependency list, skipping malformed entries."""
    out = []
    for text in texts:
        try:
            out.append(parse_dep(text))
        except CheckError:
            continue
    return out


def version_matches(version: str, dep: Dep) -> bool:
    if dep.op is None:
        return True
    c = vercmp(version, dep.version or "")
    return {"=": c == 0, ">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0}[dep.op]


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

    def as_repo_pkg(self) -> RepoPkg:
        return RepoPkg(
            self.name,
            self.version,
            "portal",
            {
                "BASE": [self.base],
                "DEPENDS": list(self.depends),
                "MAKEDEPENDS": list(self.makedepends),
                "PROVIDES": list(self.provides),
                "CONFLICTS": list(self.conflicts),
                "BUILDDATE": [str(self.builddate)],
            },
            list(self.files),
        )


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


def alarm_db(source: Source, repo: str, kind: str) -> dict[str, RepoPkg]:
    name = f"{repo}/{repo}.{kind}" if source.remote else f"{repo}.{kind}"
    return read_db(source.get(name), repo)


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
# Repository view


class Repos:
    """Repositories in pacman.conf order; the first repo with a name wins."""

    def __init__(self, repos: list[tuple[str, dict[str, RepoPkg]]]):
        self.winners: dict[str, RepoPkg] = {}
        for _, pkgs in repos:
            for name, pkg in pkgs.items():
                self.winners.setdefault(name, pkg)
        self._provides: dict[str, list[tuple[RepoPkg, str | None]]] = {}
        for pkg in self.winners.values():
            for d in parse_deps_lenient(pkg.provides):
                self._provides.setdefault(d.name, []).append((pkg, d.version if d.op == "=" else None))

    def get(self, name: str) -> RepoPkg | None:
        return self.winners.get(name)

    def providers(self, name: str) -> list[RepoPkg]:
        return [p for p, _ in self._provides.get(name, [])]

    def resolve(self, dep: Dep) -> tuple[RepoPkg | None, bool]:
        """Return (package that would provide `dep` after -Syu, satisfied?)."""
        pkg = self.winners.get(dep.name)
        if pkg is not None:
            return pkg, version_matches(pkg.version, dep)
        cands = self._provides.get(dep.name, [])
        for prov_pkg, prov_ver in cands:
            if dep.op is None or (prov_ver is not None and version_matches(prov_ver, dep)):
                return prov_pkg, True
        return (cands[0][0], False) if cands else (None, False)

    def closure(self, deps: list[str]) -> set[str]:
        seen: set[str] = set()
        todo = parse_deps_lenient(deps)
        while todo:
            pkg, _ = self.resolve(todo.pop())
            if pkg is None or pkg.name in seen:
                continue
            seen.add(pkg.name)
            todo.extend(parse_deps_lenient(pkg.depends))
        return seen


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


def read_pkgbuild(path: Path) -> PkgbuildVersion:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(pkgver|pkgrel|epoch)=(.*)$", line.strip())
        if m:
            values[m.group(1)] = m.group(2).strip().strip("'\"")
    for key in ("pkgver", "pkgrel"):
        if key not in values:
            raise CheckError(f"{path}: no {key}=")
        if "$" in values[key] or "`" in values[key]:
            raise CheckError(f"{path}: {key} is not a literal")
    return PkgbuildVersion(values.get("epoch"), values["pkgver"], values["pkgrel"])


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
# Source changes since the published build


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise CheckError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def source_changes(pkg_dir: Path, since: int) -> list[str]:
    """Commits touching pkg_dir after `since` that change more than versions."""
    if git(pkg_dir, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise CheckError("the checkout is shallow; fetch full history to check for unpublished changes")
    out: list[str] = []
    for line in git(pkg_dir, "log", "--no-merges", "--format=%H%x09%ct%x09%s", "--", ".").splitlines():
        sha, ct, subject = line.split("\t", 2)
        if int(ct) <= since:
            continue
        diff = git(pkg_dir, "show", "--format=", "--no-color", "--no-ext-diff", "-U0", sha, "--", ".")
        changed = [ln for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
        if changed and all(BOOKKEEPING_RE.match(ln) for ln in changed):
            continue
        out.append(f"{sha[:10]} {subject}")
    return out


# --------------------------------------------------------------------------
# Analysis


@dataclass
class Findings:
    rebuild: list[str] = field(default_factory=list)
    attention: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    pins: list[str] = field(default_factory=list)
    soname_check: str = "not run"


def portal_view(portal: dict[str, RepoPkg], candidates: list[Package]) -> dict[str, RepoPkg]:
    """portal.db with every base that has candidates replaced by them."""
    bases = {c.base for c in candidates}
    view = {n: p for n, p in portal.items() if p.base not in bases}
    for c in candidates:
        view[c.name] = c.as_repo_pkg()
    return view


def analyze(
    packages: list[Package],
    view: dict[str, RepoPkg],
    alarm: dict[str, dict[str, RepoPkg]],
    load_files,
    soname_mode: str,
) -> dict[str, Findings]:
    """Check `packages` (published or freshly built) against the repos."""
    repos = Repos([("portal", view)] + [(r, alarm[r]) for r in ALARM_REPOS])
    alarm_only = Repos([(r, alarm[r]) for r in ALARM_REPOS])
    # Versioned dependencies and conflicts on any name, from every package.
    reverse: dict[str, list[tuple[str, RepoPkg, Dep]]] = {}
    for other in repos.winners.values():
        for kind, deps in (("depends", other.depends), ("conflicts", other.conflicts)):
            for dep in parse_deps_lenient(deps):
                if dep.op is not None:
                    reverse.setdefault(dep.name, []).append((kind, other, dep))
    results: dict[str, Findings] = {}
    run_sonames: list[str] = []
    for pkg in packages:
        f = results.setdefault(pkg.name, Findings())
        # 1. The package's own dependencies after `pacman -Syu`.
        for text in pkg.depends:
            dep = parse_dep(text)
            prov, ok = repos.resolve(dep)
            if prov is None:
                f.attention.append(f"{pkg.name}: dependency {dep} is not provided by [portal], [core] or [extra]")
                continue
            if dep.op is not None:
                f.pins.append(f"`{dep}`: {prov.name} {prov.version} [{prov.repo}] {'ok' if ok else 'BROKEN'}")
            if not ok:
                f.rebuild.append(f"{pkg.name}: {dep} is not satisfied by {prov.name} {prov.version} [{prov.repo}]")
        # 2. Packages that need a different version of this one.
        for kind, other, dep in reverse.get(pkg.name, []):
            if other.name == pkg.name:
                continue
            if kind == "depends" and not version_matches(pkg.version, dep):
                f.attention.append(f"{other.name} [{other.repo}] depends on {dep}; [portal] has {pkg.version}")
            if kind == "conflicts" and version_matches(pkg.version, dep):
                f.attention.append(f"{other.name} [{other.repo}] conflicts with {dep}")
        # 3. Linked libraries can only change when a dependency changes
        #    version, so the large .files databases are read only then.
        changed = build_input_changes(pkg, alarm_only, view)
        if soname_mode == "always" or (soname_mode == "auto" and changed and pkg.needed):
            run_sonames.append(pkg.name)
            why = "always" if soname_mode == "always" else "changed: " + ", ".join(changed[:4])
            if soname_mode != "always" and len(changed) > 4:
                why += f" and {len(changed) - 4} more"
            f.soname_check = f"ran ({why})"
        elif not pkg.needed:
            f.soname_check = "no dynamic ELF files"
        elif soname_mode == "never":
            f.soname_check = "disabled"
        else:
            f.soname_check = "skipped (no dependency changed since the build)"
    if run_sonames:
        files = load_files()
        check_sonames([p for p in packages if p.name in run_sonames], repos, view, files, results)
    return results


def build_input_changes(pkg: Package, alarm_only: Repos, view: dict[str, RepoPkg]) -> list[str]:
    """Runtime dependencies whose ALARM version differs from the build's.

    Compares with ALARM, which is what the build container saw, even for
    names [portal] overrides. Split siblings (built in the same run) are
    skipped, and a virtual dependency follows the provider the build had.
    """
    siblings = {n for n, p in view.items() if p.base == pkg.base}
    changed = []
    seen: set[str] = set()
    for dep in parse_deps_lenient(pkg.depends):
        if dep.name in siblings:
            continue
        if dep.name in pkg.installed:
            name = dep.name
        else:
            name = next((p.name for p in alarm_only.providers(dep.name) if p.name in pkg.installed), None)
            if name is None:
                if alarm_only.get(dep.name) is not None or alarm_only.providers(dep.name):
                    changed.append(f"{dep.name} was not installed for the build")
                continue
        if name in seen:
            continue
        seen.add(name)
        now = alarm_only.get(name)
        if now is None:
            changed.append(f"{name} left ALARM")
        elif now.version != pkg.installed[name]:
            changed.append(f"{name} {pkg.installed[name]} -> {now.version}")
    return changed


def check_sonames(
    packages: list[Package],
    repos: Repos,
    view: dict[str, RepoPkg],
    files: dict[str, dict[str, RepoPkg]],
    results: dict[str, Findings],
) -> None:
    """Every DT_NEEDED soname must be shipped in /usr/lib by the package's
    dependency closure.

    The file index comes from the .files databases on their own (they are
    fetched separately from the .db and may be a sync newer), so package
    names are compared, not versions.
    """
    portal_files = {n: p for n, p in files.get("portal", {}).items() if n in view and view[n].files is None}
    for name, pkg in view.items():
        if pkg.files is not None:
            portal_files[name] = pkg
    file_repos = Repos([("portal", portal_files)] + [(r, files[r]) for r in ALARM_REPOS])
    lib_files: dict[str, set[str]] = {}
    for name, pkg in file_repos.winners.items():
        for path in pkg.files or []:
            if path.startswith("usr/lib/") and "/" not in path[8:] and path[8:]:
                lib_files.setdefault(path[8:], set()).add(name)
    if not lib_files:
        raise CheckError("the .files databases list no libraries")
    for pkg in packages:
        closure = repos.closure(pkg.depends) | {pkg.name}
        f = results[pkg.name]
        for soname, users in sorted(pkg.needed.items()):
            providers = lib_files.get(soname, set())
            if providers & closure:
                continue
            where = users[0] if len(users) == 1 else f"{users[0]} and {len(users) - 1} more"
            if providers:
                f.attention.append(
                    f"{pkg.name}: {soname} (needed by {where}) is now in {', '.join(sorted(providers))}, "
                    "which it does not depend on"
                )
            else:
                f.rebuild.append(f"{pkg.name}: {soname} (needed by {where}) is no longer shipped")


# --------------------------------------------------------------------------
# Planning


@dataclass
class BasePlan:
    base: str
    status: str = "ok"  # ok, build, blocked, manual, known, unpublished
    published: str | None = None
    packages: list[str] = field(default_factory=list)
    alarm: str | None = None
    action: str = "none"  # none, rebuild, rebase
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
    pins: list[str] = field(default_factory=list)
    soname_check: list[str] = field(default_factory=list)
    source_changes: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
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
        # A failed build is retried once anything it builds against moves.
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


def plan_bases(
    packages_dir: Path,
    portal: dict[str, RepoPkg],
    published: dict[str, list[Package]],
    findings: dict[str, Findings],
    alarm: dict[str, dict[str, RepoPkg]],
    force: set[str],
    allow_source_changes: bool,
    publish_series: set[str],
    issues: dict[str, tuple[int, str | None]],
) -> list[BasePlan]:
    alarm_only = Repos([(r, alarm[r]) for r in ALARM_REPOS])
    plans = []
    bases = sorted(p.parent.name for p in packages_dir.glob("*/PKGBUILD"))
    for base in bases:
        plan = BasePlan(base)
        plans.append(plan)
        if base in issues:
            plan.issue, plan.issue_fingerprint = issues[base]
        pkgs = published.get(base, [])
        if not pkgs:
            plan.status = "unpublished"
            plan.warnings.append(f"{base} is not in the [portal] database")
            continue
        plan.packages = sorted(p.name for p in pkgs)
        plan.published = pkgs[0].version
        for pkg in pkgs:
            f = findings[pkg.name]
            plan.rebuild += f.rebuild
            plan.attention += f.attention
            plan.warnings += f.warnings
            plan.pins += [f"{pkg.name} {pin}" for pin in f.pins]
            plan.soname_check.append(f"{pkg.name}: {f.soname_check}")
        inputs: set[str] = set()
        for pkg in pkgs:
            for dep in parse_deps_lenient(pkg.depends + pkg.makedepends):
                prov, _ = alarm_only.resolve(dep)
                if prov is not None:
                    inputs.add(f"{prov.name}={prov.version}")
        plan.inputs = sorted(inputs)

        pkgbuild = read_pkgbuild(packages_dir / base / "PKGBUILD")
        # ALARM's own release of this base.
        upstream = alarm_only.get(base)
        if upstream is not None:
            plan.alarm = upstream.version
            ours = plan.published
            if parse_evr(upstream.version)[0] != parse_evr(ours)[0]:
                if vercmp(upstream_version(upstream.version), upstream_version(ours)) > 0:
                    plan.manual.append(f"ALARM moved {base} to epoch {parse_evr(upstream.version)[0]} ({upstream.version})")
            elif vercmp(upstream_version(upstream.version), upstream_version(ours)) > 0:
                if REBASE_POLICY.get(base) == "auto":
                    plan.action = "rebase"
                    plan.target_pkgver = parse_evr(upstream.version)[1]
                    plan.rebuild.append(f"ALARM moved {base} to {upstream.version}; [portal] has {ours}")
                    if release_series(upstream.version) != release_series(ours) and base not in publish_series:
                        plan.hold = True
                else:
                    hint = MANUAL_REBASE_HINT.get(base, "rebase the PKGBUILD by hand")
                    plan.manual.append(f"ALARM moved {base} to {upstream.version}; [portal] has {ours} ({hint})")
        if plan.action == "none" and (plan.rebuild or base in force or "all" in force):
            plan.action = "rebuild"
            if not plan.rebuild:
                plan.rebuild.append("forced by the workflow input")

        if plan.action != "none":
            ours_up = upstream_version(plan.published)
            pb_up = pkgbuild.upstream()
            if plan.action == "rebase":
                if vercmp(pb_up, upstream_version(pkgbuild.full(pkgver=plan.target_pkgver))) == 0:
                    plan.target_pkgver = None  # PKGBUILD is already there
                    plan.target_pkgrel, plan.pkgrel_reason = target_pkgrel(pkgbuild, plan.published)
                elif vercmp(pb_up, ours_up) != 0 and not allow_source_changes:
                    plan.attention.append(
                        f"packages/{base} is at {pkgbuild.full()}, neither the published {plan.published} "
                        f"nor ALARM's {plan.alarm}"
                    )
                else:
                    plan.target_pkgrel, plan.pkgrel_reason = "1", f"rebased from {plan.published}"
                    plan.update_sums = True
            else:
                if vercmp(pb_up, ours_up) != 0 and not allow_source_changes:
                    plan.attention.append(
                        f"packages/{base} is at {pkgbuild.full()} but [portal] has {plan.published}; "
                        "publish it with Build ArchPortal Packages or rerun with allow_source_changes"
                    )
                else:
                    plan.target_pkgrel, plan.pkgrel_reason = target_pkgrel(pkgbuild, plan.published)
            plan.target_version = pkgbuild.full(plan.target_pkgrel, plan.target_pkgver)
            plan.source_changes = source_changes(packages_dir / base, min(p.builddate for p in pkgs))
            if plan.source_changes and not allow_source_changes:
                plan.attention.append(
                    f"packages/{base} changed after the published build, and an automatic rebuild would ship "
                    "those changes. Publish them deliberately (Build ArchPortal Packages, or this workflow "
                    "with allow_source_changes)"
                )

        if plan.attention:
            plan.status = "blocked"
        elif plan.action != "none":
            plan.status = "build"
        elif plan.manual:
            plan.status = "manual"
        plan.fingerprint = compute_fingerprint(plan)
        # The fingerprint includes `hold`, so naming a held base in
        # publish_series changes it and the build runs again.
        forced = base in force or "all" in force
        if plan.status in ("build", "blocked", "manual") and plan.issue_fingerprint == plan.fingerprint and not forced:
            plan.status = "known"
    return plans


# --------------------------------------------------------------------------
# Output


def fmt_date(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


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
        for title, items in (
            ("Rebuild because", p.rebuild),
            ("Needs attention", p.attention),
            ("Manual work", p.manual),
            ("Unpublished commits", p.source_changes),
            ("Warnings", p.warnings),
            ("Version pins", p.pins),
            ("Soname check", p.soname_check),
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


def load_repos(alarm_src: Source, portal_src: Source):
    portal = portal_db(portal_src, "db")
    alarm = {repo: alarm_db(alarm_src, repo, "db") for repo in ALARM_REPOS}
    cache: dict[str, dict[str, RepoPkg]] = {}

    def load_files() -> dict[str, dict[str, RepoPkg]]:
        if not cache:
            for repo in ALARM_REPOS:
                cache[repo] = alarm_db(alarm_src, repo, "files")
            cache["portal"] = portal_db(portal_src, "files")
        return cache

    return portal, alarm, load_files


def split_list(text: str | None) -> set[str]:
    return {s.strip() for s in (text or "").replace(" ", ",").split(",") if s.strip()}


def cmd_check(args: argparse.Namespace) -> int:
    # Only the [portal] packages are worth caching between runs.
    cache = Path(args.cache or tempfile.mkdtemp(prefix="portal-rebuild-"))
    alarm_src = Source(args.alarm, Path(tempfile.mkdtemp(prefix="alarm-")))
    portal_src = Source(args.portal, cache)
    portal, alarm, load_files = load_repos(alarm_src, portal_src)
    published: dict[str, list[Package]] = {}
    for entry in sorted(portal.values(), key=lambda p: p.name):
        published.setdefault(entry.base, []).append(fetch_published(portal_src, entry))
    all_pkgs = [p for pkgs in published.values() for p in pkgs]
    findings = analyze(all_pkgs, portal_view(portal, []), alarm, load_files, args.soname_check)
    plans = plan_bases(
        Path(args.packages_dir),
        portal,
        published,
        findings,
        alarm,
        split_list(args.force),
        args.allow_source_changes,
        split_list(args.publish_series_upgrade),
        known_issues(args.issues_json),
    )
    append_summary(args.summary, render_plan(plans))
    for p in plans:
        for item in p.attention:
            annotate("warning" if p.status == "known" else "error", f"{p.base}: {item}")
        for item in p.manual:
            annotate("warning", f"{p.base}: {item}")
    matrix = [
        {
            "base": p.base,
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


def cmd_verify(args: argparse.Namespace) -> int:
    cache = Path(args.cache or tempfile.mkdtemp(prefix="portal-verify-"))
    portal, alarm, load_files = load_repos(Source(args.alarm, cache), Source(args.portal, cache))
    candidates = new_packages(args.candidates, split_list(args.bases))
    findings = analyze(candidates, portal_view(portal, candidates), alarm, load_files, "always")
    problems = []
    lines = ["### Gate: new packages against current ALARM", ""]
    for c in candidates:
        f = findings[c.name]
        live = portal.get(c.name)
        if live is not None and vercmp(c.version, live.version) <= 0:
            problems.append(f"{c.name} {c.version} does not supersede the published {live.version}")
        problems += f.rebuild + f.attention
        lines.append(f"- {c.name} {c.version} (published {live.version if live else 'none'}); pins: "
                     + (", ".join(f.pins) or "none") + f"; sonames: {f.soname_check}")
    lines.append("")
    lines += [f"- PROBLEM: {p}" for p in problems] or ["All packages are installable and resolve their libraries."]
    append_summary(args.summary, "\n".join(lines) + "\n")
    for p in problems:
        annotate("error", p)
    return EXIT_OK if not problems else EXIT_FAIL


def cmd_set_version(args: argparse.Namespace) -> int:
    path = Path(args.pkgbuild)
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
        if status == "build" and outcome != "success":
            problems.append(f"The {p['action']} to {p['target_version']} failed ({outcome or 'not run'}); "
                            f"[portal] keeps {p['published']}.")
        if status == "build" and outcome == "success" and p["hold"]:
            problems.append(f"{p['target_version']} starts a new release series. It built and passed the "
                            "gates but is held: run the workflow with dry_run=false and "
                            f"publish_series_upgrade={base} to publish it after testing.")
        elif status == "build" and outcome == "success" and base not in published:
            problems.append(f"{p['target_version']} built but was not published; see the run.")
        if status == "blocked":
            problems.append("No automatic rebuild until this is resolved.")
        if p["manual"] or problems or p["attention"]:
            if p["issue_fingerprint"] == p["fingerprint"] and not problems[:1]:
                continue
            actions.append({"op": "report", "base": base, "issue": p["issue"], "plan": p, "problems": problems})
        elif p["issue"]:
            actions.append({"op": "close", "base": base, "issue": p["issue"], "plan": p, "problems": []})
    return actions


def issue_text(action: dict, run_url: str) -> str:
    p = action["plan"]
    lines = [f"Run: {run_url}", "", f"[portal] {p['base']}: {p['published']}; ALARM: {p['alarm'] or 'absent'}", ""]
    lines += action["problems"]
    for title, items in (
        ("Rebuild needed because", p["rebuild"]),
        ("Needs attention", p["attention"]),
        ("Manual work", p["manual"]),
        ("Unpublished commits in packages/" + p["base"], p["source_changes"]),
    ):
        if items:
            lines += ["", f"{title}:"] + [f"- {i}" for i in items]
    lines += ["", f"<!-- portal-rebuild fingerprint={p['fingerprint']} -->"]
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
            body = f"Resolved: [portal] {a['base']} is {a['plan']['published']} and needs nothing more. Run: {args.run_url}\n"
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
    p.add_argument("--soname-check", choices=("auto", "always", "never"), default="auto")
    p.add_argument("--force", default="", help="bases to rebuild regardless, or 'all'")
    p.add_argument("--allow-source-changes", action="store_true")
    p.add_argument("--publish-series-upgrade", default="", help="bases whose new release series may be published")
    p.add_argument("--issues-json", help="output of gh issue list --json number,title,body,comments")
    p.add_argument("--plan", help="write the plan as JSON")
    p.add_argument("--github-output")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("verify")
    repo_args(p)
    p.add_argument("--candidates", required=True, nargs="+", help="directories with the new packages")
    p.add_argument("--bases", required=True, help="the bases to check")
    p.set_defaults(func=cmd_verify)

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
