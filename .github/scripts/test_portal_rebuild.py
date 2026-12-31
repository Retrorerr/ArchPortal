"""Tests for portal_rebuild.py: python3 -m unittest discover -s .github/scripts"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import portal_rebuild as pr  # noqa: E402


def make_elf(needed: list[str]) -> bytes:
    """A minimal ELF64 little-endian image with a dynamic section."""
    strtab = b"\0"
    offsets = []
    for name in needed:
        offsets.append(len(strtab))
        strtab += name.encode() + b"\0"
    ehdr, phdr = 64, 56
    dyn_off = ehdr + 2 * phdr
    dyn = b"".join(struct.pack("<qQ", 1, o) for o in offsets)
    str_off = dyn_off + len(dyn) + 2 * 16
    dyn += struct.pack("<qQ", 5, str_off) + struct.pack("<qQ", 0, 0)
    size = str_off + len(strtab)
    header = b"\x7fELF" + bytes([2, 1, 1]) + b"\0" * 9
    header += struct.pack("<HHIQQQIHHHHHH", 3, 183, 1, 0, ehdr, 0, 0, ehdr, phdr, 2, 64, 0, 0)
    load = struct.pack("<IIQQQQQQ", 1, 5, 0, 0, 0, size, size, 0x1000)
    dynamic = struct.pack("<IIQQQQQQ", 2, 6, dyn_off, dyn_off, dyn_off, len(dyn), len(dyn), 8)
    return header + load + dynamic + dyn + strtab


def tar_bytes(members: dict[str, bytes | None], symlinks: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        for name, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


def desc(fields: dict[str, list[str] | str]) -> bytes:
    out = []
    for key, values in fields.items():
        values = [values] if isinstance(values, str) else values
        out.append(f"%{key}%\n" + "".join(v + "\n" for v in values))
    return "\n".join(out).encode() + b"\n"


def write_db(path: Path, pkgs: list[dict], split_depends: bool = True, files: bool = False) -> None:
    members: dict[str, bytes | None] = {}
    for p in pkgs:
        entry = f"{p['NAME']}-{p['VERSION']}"
        main = {k: v for k, v in p.items() if k not in ("DEPENDS", "PROVIDES", "CONFLICTS", "FILES")}
        deps = {k: p[k] for k in ("DEPENDS", "PROVIDES", "CONFLICTS") if k in p}
        members[entry] = None
        if split_depends:
            members[f"{entry}/desc"] = desc(main)
            if deps:
                members[f"{entry}/depends"] = desc(deps)
        else:
            members[f"{entry}/desc"] = desc({**main, **deps})
        if files:
            members[f"{entry}/files"] = desc({"FILES": p.get("FILES", [])})
    path.write_bytes(gzip.compress(tar_bytes(members)))


def write_pkg(path: Path, name: str, version: str, depends: list[str], installed: dict[str, str],
              elfs: dict[str, list[str]] | None = None, base: str | None = None, builddate: int = 1000,
              symlinks: dict[str, str] | None = None) -> Path:
    pkginfo = [f"pkgname = {name}", f"pkgbase = {base or name}", f"pkgver = {version}", f"builddate = {builddate}"]
    pkginfo += [f"depend = {d}" for d in depends]
    buildinfo = ["format = 2", f"pkgname = {name}"]
    buildinfo += [f"installed = {n}-{v}-aarch64" for n, v in installed.items()]
    members: dict[str, bytes | None] = {
        ".PKGINFO": "\n".join(pkginfo).encode() + b"\n",
        ".BUILDINFO": "\n".join(buildinfo).encode() + b"\n",
        "usr/": None,
        "usr/lib/": None,
    }
    for fname, needed in (elfs or {}).items():
        members[fname] = make_elf(needed)
    path.write_bytes(tar_bytes(members, symlinks))
    return path


class VercmpTest(unittest.TestCase):
    CASES = [
        ("1.5.0", "1.5.0", 0), ("1.5.1", "1.5.0", 1), ("1.5.1", "1.5", 1), ("1.5", "1.5.0", -1),
        ("1.5.0-1", "1.5.0-2", -1), ("1.5-1", "1.5", 0), ("1.5b", "1.5", -1), ("1.0a", "1.0alpha", -1),
        ("1.0alpha", "1.0b", -1), ("1.0rc", "1.0", -1), ("1.5.a", "1.5", 1), ("1.5.b", "1.5.a", 1),
        ("1.5.1", "1.5.b", 1), ("0:1.0", "1.0", 0), ("1:1.0", "1.0", 1), ("1:1.0", "2.0", 1),
        ("2.0", "1:1.0", -1), ("3.10", "3.9", 1), ("3.1", "3", 1), ("6.12.1-1", "6.12.1", 0),
        ("6.8.3-3.10", "6.8.3-3.9", 1), ("001", "1", 0), ("1:27.0.0-93.1", "1:26.3.1-3", 1),
    ]

    def test_cases(self):
        for a, b, want in self.CASES:
            with self.subTest(a=a, b=b):
                self.assertEqual(pr.vercmp(a, b), want)
                self.assertEqual(pr.vercmp(b, a), -want)

    def test_series(self):
        self.assertEqual(pr.release_series("6.8.3-1"), "0:6.8")
        self.assertNotEqual(pr.release_series("6.9.0-1"), pr.release_series("6.8.3-3.1"))
        self.assertEqual(pr.release_series("1:27.0.1-1"), "1:27.0")


class DepTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(pr.parse_dep("qt6-base=6.12.1"), pr.Dep("qt6-base", "=", "6.12.1"))
        self.assertEqual(pr.parse_dep("mesa=1:27.0.0"), pr.Dep("mesa", "=", "1:27.0.0"))
        self.assertEqual(pr.parse_dep("kdecoration<6.9"), pr.Dep("kdecoration", "<", "6.9"))
        self.assertEqual(pr.parse_dep("libLLVM.so=23.1-64"), pr.Dep("libLLVM.so", "=", "23.1-64"))
        self.assertEqual(pr.parse_dep("plasma-keyboard: virtual keyboard"), pr.Dep("plasma-keyboard"))
        self.assertRaises(pr.CheckError, pr.parse_dep, "=1.0")


class PkgrelTest(unittest.TestCase):
    def pb(self, ver, rel, epoch=None):
        return pr.PkgbuildVersion(epoch, ver, rel)

    def test_bump(self):
        self.assertEqual(pr.bump_pkgrel("3.1"), "3.2")
        self.assertEqual(pr.bump_pkgrel("3.9"), "3.10")
        self.assertEqual(pr.bump_pkgrel("3"), "3.1")
        self.assertRaises(pr.CheckError, pr.bump_pkgrel, "3.a")

    def test_target(self):
        self.assertEqual(pr.target_pkgrel(self.pb("6.8.3", "3.1"), "6.8.3-3.1")[0], "3.2")
        self.assertEqual(pr.target_pkgrel(self.pb("6.8.3", "3.1"), "6.8.3-3.9")[0], "3.10")
        self.assertEqual(pr.target_pkgrel(self.pb("6.8.3", "4"), "6.8.3-3.1")[0], "4")
        self.assertEqual(pr.target_pkgrel(self.pb("6.8.4", "1"), "6.8.3-3.1")[0], "1")
        self.assertEqual(pr.target_pkgrel(self.pb("27.0.0", "93.1", "1"), "1:27.0.0-93.1")[0], "93.2")
        self.assertEqual(pr.target_pkgrel(self.pb("6.8.3", "3.1"), None)[0], "3.1")
        self.assertRaises(pr.CheckError, pr.target_pkgrel, self.pb("6.8.2", "9"), "6.8.3-1")

    def test_set_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "PKGBUILD"
            path.write_text("pkgname=kwin\npkgver=6.8.3\n_dirver=$(echo $pkgver)\npkgrel=3.1\n")
            pr.set_pkgbuild_version(path, "6.8.4", "1")
            self.assertEqual(pr.read_pkgbuild(path).full(), "6.8.4-1")
            self.assertIn("_dirver=$(echo $pkgver)", path.read_text())
            self.assertRaises(pr.CheckError, pr.set_pkgbuild_version, path, "6.8.4; rm -rf /", None)


class ArchiveTest(unittest.TestCase):
    def test_elf(self):
        self.assertEqual(pr.elf_needed(make_elf(["libc.so.6", "libQt6Core.so.6"]), "t"),
                         ["libc.so.6", "libQt6Core.so.6"])
        self.assertRaises(pr.CheckError, pr.elf_needed, b"\x7fELF" + b"\0" * 10, "t")

    def test_db_layouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            for split in (True, False):
                path = Path(tmp) / f"x{split}.db"
                write_db(path, [{"NAME": "a", "VERSION": "1-1", "DEPENDS": ["b>=2"], "PROVIDES": ["liba.so=1-64"]}],
                         split_depends=split)
                pkgs = pr.read_db(path, "portal")
                self.assertEqual(pkgs["a"].depends, ["b>=2"])
                self.assertEqual(pkgs["a"].provides, ["liba.so=1-64"])

    def test_truncated_db_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.db"
            write_db(path, [{"NAME": "a", "VERSION": "1-1"}])
            path.write_bytes(path.read_bytes()[:-20])
            self.assertRaises(pr.CheckError, pr.read_db, path, "portal")

    def test_small_alarm_db_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "extra.db"
            write_db(path, [{"NAME": "a", "VERSION": "1-1"}])
            self.assertRaises(pr.CheckError, pr.read_db, path, "extra")


class ResolutionTest(unittest.TestCase):
    # What pacman 7.1 printed for a [portal] kwin pinned to a Qt ALARM no
    # longer has, cascades included.
    BROKEN = """resolving dependencies...
error: failed to prepare transaction (could not satisfy dependencies)
:: unable to satisfy dependency 'qt6-base=6.12.0' required by kwin
:: unable to satisfy dependency 'libinput.so=9-64' required by kwin
:: unable to satisfy dependency 'qt6-base=6.12.0' required by kwin
:: unable to satisfy dependency 'kwin' required by plasma-workspace
:: unable to satisfy dependency 'plasma-workspace' required by plasma-desktop
"""

    def write(self, tmp: Path, with_portal: tuple[int, str], alarm_only: tuple[int, str] = (0, "")) -> Path:
        for name, (rc, log) in (("with-portal", with_portal), ("alarm-only", alarm_only)):
            (tmp / f"{name}.log").write_text(log)
            (tmp / f"{name}.exit").write_text(f"{rc}\n")
        return tmp

    def test_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = pr.read_resolution(self.write(Path(tmp), (1, self.BROKEN)))
        self.assertFalse(res.ok)
        self.assertEqual(res.unsatisfied[:2], [("qt6-base=6.12.0", "kwin"), ("libinput.so=9-64", "kwin")])
        self.assertEqual(len(res.unsatisfied), 4)
        self.assertEqual(res.errors, [])

    def test_missing_result_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertRaises(pr.CheckError, pr.read_resolution, Path(tmp))

    def test_unknown_failure_keeps_the_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = pr.read_resolution(self.write(Path(tmp), (1, "error: target not found: foo\n")))
        self.assertEqual(res.errors, ["error: target not found: foo"])

    def test_pkg_ref_name(self):
        self.assertEqual(pr.pkg_ref_name("kwin-6.8.3-3.1"), "kwin")
        self.assertEqual(pr.pkg_ref_name("mesa-1:27.0.0-93.1"), "mesa")
        self.assertEqual(pr.pkg_ref_name("xorg-xwayland"), "xorg-xwayland")

    def test_source_tag(self):
        self.assertEqual(pr.source_tag("mesa", "1:27.0.0-93.1"), "pkg/mesa/1_27.0.0-93.1")

    def test_check_sonames_accepts_package_private_usr_lib_subdirs(self):
        pkg = pr.Package(
            name="caelestia-kde",
            base="caelestia-kde",
            version="2.7.6-1.1",
            path=Path("caelestia-kde-2.7.6-1.1-aarch64.pkg.tar.zst"),
            builddate=1000,
            depends=[],
            makedepends=[],
            provides=[],
            conflicts=[],
            installed={},
            needed={
                "libc.so.6": ["usr/bin/caelestia"],
                "libm3shapes.so": ["usr/lib/qt6/qml/M3Shapes/libm3shapesplugin.so"],
                "libmissing.so.1": ["usr/bin/caelestia"],
            },
            files=[
                "usr/bin/caelestia",
                "usr/lib/qt6/qml/M3Shapes/libm3shapes.so",
                "usr/lib/qt6/qml/M3Shapes/libm3shapesplugin.so",
            ],
        )
        alarm_files = {
            "core": {
                "glibc": pr.RepoPkg(
                    name="glibc", version="2.43-1", repo="core", fields={},
                    files=["usr/lib/libc.so.6"],
                )
            }
        }
        missing = pr.check_sonames([pkg], alarm_files)
        self.assertEqual(
            missing,
            {"caelestia-kde": ["caelestia-kde: libmissing.so.1 (needed by usr/bin/caelestia) is no longer shipped"]},
        )

        # A package that keeps its private libraries in /opt.
        pkg.needed = {"libcava.so.1": ["opt/shell/qml/libplugin.so"]}
        pkg.files = ["opt/shell/qml/libplugin.so", "opt/shell/lib/libcava.so.1"]
        self.assertEqual(pr.check_sonames([pkg], alarm_files), {})


class Fixture:
    """A small [portal] + ALARM world with kwin, mesa and their inputs."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.alarm: dict[str, list[dict]] = {
            "core": [
                {"NAME": "glibc", "VERSION": "2.43-1", "FILES": ["usr/lib/libc.so.6"]},
            ],
            "extra": [
                {"NAME": "qt6-base", "VERSION": "6.12.1-1", "FILES": ["usr/lib/libQt6Core.so.6"]},
                {"NAME": "kdecoration", "VERSION": "6.8.3-1", "FILES": ["usr/lib/libkdecorations3private.so.2"]},
                {"NAME": "libinput", "VERSION": "1.32.0-2", "PROVIDES": ["libinput.so=10-64"],
                 "FILES": ["usr/lib/libinput.so.10"]},
                {"NAME": "llvm-libs", "VERSION": "23.1.5-1", "PROVIDES": ["libLLVM.so=23.1-64"],
                 "FILES": ["usr/lib/libLLVM.so.23.1"]},
                {"NAME": "kwin", "VERSION": "6.8.3-3", "FILES": []},
                {"NAME": "mesa", "VERSION": "1:26.3.1-3", "FILES": []},
                {"NAME": "plasma-workspace", "VERSION": "6.8.3-1", "DEPENDS": ["kwin"], "FILES": []},
            ],
        }
        self.installed = {"glibc": "2.43-1", "qt6-base": "6.12.1-1", "kdecoration": "6.8.3-1",
                          "libinput": "1.32.0-2", "llvm-libs": "23.1.5-1"}
        # What resolve-in-container.sh would have found: (exit code, log).
        self.pacman = (0, "")
        self.pacman_alarm = (0, "")
        self.data = tmp / "data"
        self.data.mkdir()
        self.repo = tmp / "repo"
        for base, rel in (("kwin", "3.1"), ("mesa", "93.1")):
            d = self.repo / "packages" / base
            d.mkdir(parents=True)
            ver = "6.8.3" if base == "kwin" else "27.0.0"
            epoch = "epoch=1\n" if base == "mesa" else ""
            (d / "PKGBUILD").write_text(f"pkgname={base}\npkgver={ver}\npkgrel={rel}\n{epoch}")
        for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"],
                    ["tag", "pkg/kwin/6.8.3-3.1"], ["tag", "pkg/mesa/1_27.0.0-93.1"]):
            self.git(*cmd, date=500)
        self.published_commit = self.rev("HEAD")

    def git(self, *args, date=500):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_AUTHOR_DATE=f"@{date} +0000", GIT_COMMITTER_DATE=f"@{date} +0000")
        subprocess.run(["git", *args], cwd=self.repo, env=env, check=True, capture_output=True)

    def rev(self, ref: str) -> str:
        return subprocess.run(["git", "rev-parse", ref], cwd=self.repo, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit_change(self, base: str = "kwin") -> None:
        (self.repo / "packages" / base / "kwin.patch").write_text("unpublished work\n")
        self.git("add", "-A", date=5000)
        self.git("commit", "-q", "-m", "work in progress", date=5000)

    def set(self, repo: str, name: str, **fields):
        for p in self.alarm[repo]:
            if p["NAME"] == name:
                p.update(fields)
                return
        self.alarm[repo].append({"NAME": name, **fields})

    def unsatisfied(self, *pairs: tuple[str, str], alarm_ok: bool = True):
        log = "error: failed to prepare transaction (could not satisfy dependencies)\n"
        log += "".join(f":: unable to satisfy dependency '{d}' required by {r}\n" for d, r in pairs)
        self.pacman = (1, log)
        if not alarm_ok:
            self.pacman_alarm = (1, log)

    def build(self):
        kwin = write_pkg(self.data / "kwin-6.8.3-3.1-aarch64.pkg.tar", "kwin", "6.8.3-3.1",
                         ["glibc", "qt6-base", "kdecoration", "libinput", "qt6-base=6.12.1", "libinput.so=10-64"],
                         self.installed,
                         {"usr/bin/kwin_wayland": ["libc.so.6", "libQt6Core.so.6", "libinput.so.10",
                                                   "libkdecorations3private.so.2", "libkwin.so.6"],
                          "usr/lib/libkwin.so.6.8.3": ["libc.so.6"]},
                         symlinks={"usr/lib/libkwin.so.6": "libkwin.so.6.8.3"})
        mesa = write_pkg(self.data / "mesa-1_27.0.0-93.1-aarch64.pkg.tar", "mesa", "1:27.0.0-93.1",
                         ["glibc", "llvm-libs", "libLLVM.so=23.1-64"], self.installed,
                         {"usr/lib/libgallium-27.so": ["libc.so.6", "libLLVM.so.23.1"]})
        portal = []
        for pkg in (kwin, mesa):
            p = pr.read_package(pkg)
            portal.append({"NAME": p.name, "VERSION": p.version, "BASE": p.base, "FILENAME": pkg.name,
                           "SHA256SUM": pr.sha256_file(pkg), "DEPENDS": p.depends, "FILES": p.files})
        write_db(self.data / "portal.db", portal, split_depends=False)
        write_db(self.data / "portal.files", portal, split_depends=False, files=True)
        for repo, pkgs in self.alarm.items():
            write_db(self.data / f"{repo}.db", pkgs)
            write_db(self.data / f"{repo}.files", pkgs, files=True)
        resolve = self.tmp / "resolve"
        resolve.mkdir(exist_ok=True)
        for name, (rc, log) in (("with-portal", self.pacman), ("alarm-only", self.pacman_alarm)):
            (resolve / f"{name}.log").write_text(log)
            (resolve / f"{name}.exit").write_text(f"{rc}\n")

    def check(self, *extra, issues=None) -> dict:
        self.build()
        plan = self.tmp / "plan.json"
        args = ["check", "--alarm", str(self.data), "--portal", str(self.data), "--packages-dir",
                str(self.repo / "packages"), "--plan", str(plan), "--resolve", str(self.tmp / "resolve"), *extra]
        if issues is not None:
            (self.tmp / "issues.json").write_text(json.dumps(issues))
            args += ["--issues-json", str(self.tmp / "issues.json")]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = pr.main(args)
        if rc != 0:
            raise AssertionError(f"check exited {rc}")
        data = json.loads(plan.read_text())
        self.matrix = data["matrix"]
        return {b["base"]: b for b in data["bases"]}


class PlanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._min = dict(pr.MIN_PACKAGES)
        pr.MIN_PACKAGES.clear()
        self.addCleanup(pr.MIN_PACKAGES.update, self._min)
        self.f = Fixture(Path(self._tmp.name))

    def summary(self, p):
        return (p["status"], p["action"], p["target_version"])

    def test_nothing_changed(self):
        plan = self.f.check()
        self.assertEqual([plan[b]["status"] for b in ("kwin", "mesa", "repository")], ["ok", "ok", "ok"])
        self.assertEqual(self.f.matrix, [])

    def test_unsatisfied_pin_rebuilds_from_the_published_commit(self):
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        self.f.unsatisfied(("qt6-base=6.12.1", "kwin"), ("kwin", "plasma-workspace"))
        plan = self.f.check()
        kwin = plan["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebuild", "6.8.3-3.2"))
        self.assertEqual((kwin["source"], kwin["source_ref"]), (self.f.published_commit, "pkg/kwin/6.8.3-3.1"))
        self.assertIn("qt6-base=6.12.1", kwin["rebuild"][0])
        # plasma-workspace only failed because kwin did.
        self.assertEqual(kwin["attention"], [])
        self.assertEqual(plan["repository"]["status"], "ok")
        self.assertEqual(self.f.matrix[0]["source"], self.f.published_commit)

    def test_unpublished_work_on_main_does_not_block_a_rebuild(self):
        self.f.commit_change()
        self.f.unsatisfied(("qt6-base=6.12.1", "kwin"))
        kwin = self.f.check()["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebuild", "6.8.3-3.2"))
        self.assertEqual(kwin["source"], self.f.published_commit)

    def test_llvm_soname_rebuilds_mesa(self):
        self.f.unsatisfied(("libLLVM.so=23.1-64", "mesa"))
        self.assertEqual(self.summary(self.f.check()["mesa"]), ("build", "rebuild", "1:27.0.0-93.2"))

    def test_soname_without_a_versioned_provide_is_checked_in_files(self):
        self.f.set("extra", "qt6-base", VERSION="6.13.0-1", FILES=["usr/lib/libQt6Core.so.7"])
        kwin = self.f.check()["kwin"]
        self.assertEqual(kwin["status"], "build")
        self.assertTrue(any("libQt6Core.so.6" in r for r in kwin["rebuild"]))

    def test_missing_tag_blocks_until_published_from_main(self):
        self.f.git("tag", "-d", "pkg/kwin/6.8.3-3.1")
        self.f.unsatisfied(("qt6-base=6.12.1", "kwin"))
        kwin = self.f.check()["kwin"]
        self.assertEqual(kwin["status"], "blocked")
        self.assertIn("from_main=kwin", kwin["attention"][-1])
        kwin = self.f.check("--from-main", "kwin")["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebuild", "6.8.3-3.2"))
        self.assertEqual((kwin["source"], kwin["source_ref"]), (self.f.rev("HEAD"), "main"))

    def test_from_main_publishes_unpublished_work(self):
        self.f.commit_change()
        kwin = self.f.check("--from-main", "kwin")["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebuild", "6.8.3-3.2"))
        self.assertEqual(kwin["source"], self.f.rev("HEAD"))

    def test_alarm_point_release_rebases_kwin(self):
        self.f.set("extra", "kwin", VERSION="6.8.4-1")
        kwin = self.f.check()["kwin"]
        self.assertEqual((kwin["status"], kwin["action"], kwin["target_version"], kwin["hold"], kwin["update_sums"]),
                         ("build", "rebase", "6.8.4-1", False, True))
        self.assertEqual(kwin["source"], self.f.rev("HEAD"))

    def test_rebase_waits_for_unpublished_work(self):
        self.f.commit_change()
        self.f.set("extra", "kwin", VERSION="6.8.4-1")
        self.assertEqual(self.f.check()["kwin"]["status"], "blocked")
        kwin = self.f.check("--from-main", "kwin")["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebase", "6.8.4-1"))

    def test_new_plasma_series_is_held(self):
        self.f.set("extra", "kwin", VERSION="6.9.0-1")
        self.assertTrue(self.f.check()["kwin"]["hold"])
        self.assertEqual(self.f.matrix[0]["publish"], "false")
        self.assertFalse(self.f.check("--publish-series-upgrade", "kwin")["kwin"]["hold"])

    def test_follow_policy_publishes_a_new_series(self):
        self.f.set("extra", "kwin", VERSION="6.9.0-1")
        saved = pr.REBASE_POLICY["kwin"]
        pr.REBASE_POLICY["kwin"] = "follow"
        try:
            kwin = self.f.check()["kwin"]
        finally:
            pr.REBASE_POLICY["kwin"] = saved
        self.assertEqual((kwin["action"], kwin["target_version"], kwin["hold"]), ("rebase", "6.9.0-1", False))

    def test_newer_alarm_mesa_asks_for_a_manual_rebase(self):
        self.f.set("extra", "mesa", VERSION="1:27.0.1-1")
        mesa = self.f.check()["mesa"]
        self.assertEqual(mesa["status"], "manual")
        self.assertTrue(mesa["needs_issue"])

    def driver_policy(self, vetted, blocked=()):
        path = self.f.tmp / "policy.json"
        path.write_text(json.dumps({"mesa_layer": {"mode": "vetted", "vetted": vetted, "blocked": list(blocked)}}))
        return "--driver-policy", str(path)

    def test_mesa_moves_to_the_driver_portal_approved(self):
        policy = self.driver_policy(["26.3.0-20261205", "27.0.0-20261223", "27.0.0-20261230"])
        mesa = self.f.check(*policy)["mesa"]
        self.assertEqual((mesa["status"], mesa["action"], mesa["target_version"], mesa["hold"], mesa["update_sums"]),
                         ("build", "rebase", "1:27.0.0.20261230-1", False, True))
        self.assertEqual(self.f.matrix[0]["publish"], "true")
        # A newer date wins over the order in the file; a blocked driver never ships.
        policy = self.driver_policy(["27.0.0-20261230", "27.0.0-20261223"], blocked=["27.0.0-20261230"])
        self.assertEqual(self.f.check(*policy)["mesa"]["target_version"], "1:27.0.0.20261223-1")

    def test_mesa_stays_without_a_newer_approved_driver(self):
        # Drivers from before the shared source have no archive to build.
        policy = self.driver_policy(["26.3.0-20261205", "28.0.0-20261222"])
        self.assertEqual(self.f.check(*policy)["mesa"]["status"], "ok")

    def test_unreadable_driver_policy_fails_closed(self):
        path = self.f.tmp / "policy.json"
        path.write_text("{}")
        with self.assertRaises(AssertionError):
            self.f.check("--driver-policy", str(path))

    def releases(self, **tags):
        # The fixture's kwin stands in for a base that follows its upstream.
        self.addCleanup(pr.UPSTREAM_RELEASES.pop, "kwin", None)
        pr.UPSTREAM_RELEASES["kwin"] = "up/stream"
        path = self.f.tmp / "releases.json"
        path.write_text(json.dumps(tags))
        return "--upstream-releases", str(path)

    def test_a_new_upstream_release_is_built_and_published(self):
        kwin = self.f.check(*self.releases(kwin="v6.10.0"))["kwin"]
        self.assertEqual((kwin["status"], kwin["action"], kwin["target_version"], kwin["hold"], kwin["update_sums"]),
                         ("build", "rebase", "6.10.0-1", False, True))
        self.assertEqual(self.f.matrix[0]["publish"], "true")

    def test_no_newer_upstream_release_changes_nothing(self):
        for tags in ({"kwin": "v6.8.3"}, {"kwin": "v6.8.2"}, {}, {"kwin": "nightly"}):
            with self.subTest(tags=tags):
                kwin = self.f.check(*self.releases(**tags))["kwin"]
                self.assertEqual((kwin["status"], kwin["needs_issue"]), ("ok", False))

    def test_a_new_major_upstream_release_waits_for_a_person(self):
        releases = self.releases(kwin="v7.0.0")
        kwin = self.f.check(*releases)["kwin"]
        self.assertEqual((kwin["status"], kwin["action"], kwin["needs_issue"]), ("manual", "none", True))
        kwin = self.f.check(*releases, "--publish-series-upgrade", "kwin")["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebase", "7.0.0-1"))
        # Waiting must not hold back a rebuild that ALARM makes necessary.
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        self.f.unsatisfied(("qt6-base=6.12.1", "kwin"))
        kwin = self.f.check(*releases)["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebuild", "6.8.3-3.2"))
        self.assertEqual(self.f.matrix[0]["publish"], "true")

    def test_alarm_package_needing_a_newer_kwin_blocks(self):
        self.f.unsatisfied(("kwin>=6.8.4", "plasma-workspace"))
        kwin = self.f.check()["kwin"]
        self.assertEqual(kwin["status"], "blocked")
        self.assertIn("plasma-workspace", kwin["attention"][0])

    def test_alarm_package_needing_a_newer_kwin_is_fixed_by_the_rebase(self):
        self.f.set("extra", "kwin", VERSION="6.8.4-1")
        self.f.unsatisfied(("kwin>=6.8.4", "plasma-workspace"))
        kwin = self.f.check()["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebase", "6.8.4-1"))

    def test_conflict_blocks(self):
        self.f.pacman = (1, ":: kwin-6.8.3-3.1 and kwin-ng-1.0-1 are in conflict\n"
                            "error: unresolvable package conflicts detected\n")
        self.assertEqual(self.f.check()["kwin"]["status"], "blocked")

    def test_failure_pacman_cannot_attribute_opens_a_repository_issue(self):
        self.f.pacman = (1, "error: target not found: inter-font\n")
        plan = self.f.check()
        self.assertEqual(plan["repository"]["status"], "blocked")
        self.assertEqual((plan["kwin"]["status"], plan["mesa"]["status"]), ("ok", "ok"))

    def test_alarm_broken_on_its_own_is_only_a_warning(self):
        self.f.pacman = self.f.pacman_alarm = (1, "error: target not found: inter-font\n")
        repo = self.f.check()["repository"]
        self.assertEqual(repo["status"], "ok")
        self.assertIn("not caused by [portal]", repo["warnings"][0])

    def test_force(self):
        kwin = self.f.check("--force", "kwin")["kwin"]
        self.assertEqual(self.summary(kwin), ("build", "rebuild", "6.8.3-3.2"))
        self.assertEqual(kwin["source"], self.f.published_commit)

    def test_known_failure_is_not_retried_until_inputs_move(self):
        self.f.unsatisfied(("qt6-base=6.12.1", "kwin"))
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        fp = self.f.check()["kwin"]["fingerprint"]
        issues = [{"number": 7, "title": "[portal] kwin: automatic rebuild needs attention", "body": "x",
                   "comments": [{"body": f"<!-- portal-rebuild fingerprint={fp} -->"}]}]
        self.assertEqual(self.f.check(issues=issues)["kwin"]["status"], "known")
        self.f.set("extra", "qt6-base", VERSION="6.12.3-1")
        self.assertEqual(self.f.check(issues=issues)["kwin"]["status"], "build")
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        self.assertEqual(self.f.check("--force", "kwin", issues=issues)["kwin"]["status"], "build")

    def test_built_but_unpublished_is_retried(self):
        self.f.unsatisfied(("qt6-base=6.12.1", "kwin"))
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        fp = self.f.check()["kwin"]["fingerprint"]
        issues = [{"number": 7, "title": "[portal] kwin: automatic rebuild needs attention",
                   "body": f"<!-- portal-rebuild fingerprint={fp} -->",
                   "comments": [{"body": "<!-- portal-rebuild fingerprint=retry -->"}]}]
        self.assertEqual(self.f.check(issues=issues)["kwin"]["status"], "build")

    def test_source_tags_command(self):
        self.f.build()
        built = self.f.tmp / "built"
        built.mkdir()
        for pkg in self.f.data.glob("*.pkg.tar"):
            (built / (pkg.name + ".gz")).write_bytes(gzip.compress(pkg.read_bytes()))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(pr.main(["source-tags", "--packages", str(built)]), 0)
        self.assertEqual(out.getvalue().split("\n")[:2], ["kwin pkg/kwin/6.8.3-3.1", "mesa pkg/mesa/1_27.0.0-93.1"])


class IssueTest(unittest.TestCase):
    def base(self, **kw):
        p = {"base": "kwin", "status": "build", "action": "rebuild", "target_version": "6.8.3-3.2",
             "published": "6.8.3-3.1", "alarm": "6.8.3-3", "hold": False, "manual": [], "attention": [],
             "rebuild": ["x"], "fingerprint": "f1", "issue": None, "issue_fingerprint": None}
        p.update(kw)
        return {"bases": [p]}

    def test_success_without_issue_does_nothing(self):
        self.assertEqual(pr.issue_actions(self.base(), {"kwin": "success"}, {"kwin"}), [])

    def test_success_closes_open_issue(self):
        acts = pr.issue_actions(self.base(issue=3), {"kwin": "success"}, {"kwin"})
        self.assertEqual([(a["op"], a["issue"]) for a in acts], [("close", 3)])

    def test_failure_reports(self):
        acts = pr.issue_actions(self.base(issue=3), {"kwin": "failure"}, set())
        self.assertEqual([(a["op"], a["issue"]) for a in acts], [("report", 3)])
        self.assertIn("fingerprint=f1", pr.issue_text(acts[0], "run"))

    def test_unpublished_build_records_a_retry(self):
        acts = pr.issue_actions(self.base(issue=3), {"kwin": "success"}, set())
        self.assertEqual([(a["op"], a["issue"]) for a in acts], [("report", 3)])
        text = pr.issue_text(acts[0], "run")
        self.assertIn("fingerprint=retry", text)
        self.assertEqual(pr.FINGERPRINT_RE.findall(text), ["retry"])

    def test_held_build_stays_known(self):
        acts = pr.issue_actions(self.base(hold=True), {"kwin": "success"}, set())
        self.assertIn("fingerprint=f1", pr.issue_text(acts[0], "run"))

    def test_held_series_reports(self):
        acts = pr.issue_actions(self.base(hold=True), {"kwin": "success"}, set())
        self.assertEqual(acts[0]["op"], "report")
        self.assertIn("publish_series_upgrade=kwin", acts[0]["problems"][0])

    def test_known_is_quiet(self):
        self.assertEqual(pr.issue_actions(self.base(status="known", issue=3), {}, set()), [])

    def test_repository_issue(self):
        plan = self.base(base="repository", status="blocked", action="none", target_version=None,
                         published=None, alarm=None, rebuild=[], attention=["pacman cannot ..."])
        acts = pr.issue_actions(plan, {}, set())
        self.assertEqual(acts[0]["op"], "report")
        self.assertIn("pacman's resolution", pr.issue_text(acts[0], "run"))


if __name__ == "__main__":
    unittest.main()
