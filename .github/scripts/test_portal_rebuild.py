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

    def test_matches(self):
        dep = pr.parse_dep("qt6-base=6.12.1")
        self.assertTrue(pr.version_matches("6.12.1-2", dep))
        self.assertFalse(pr.version_matches("6.12.2-1", dep))
        self.assertTrue(pr.version_matches("6.8.3-1", pr.parse_dep("kdecoration<6.9")))
        self.assertFalse(pr.version_matches("6.9.0-1", pr.parse_dep("kdecoration<6.9")))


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
        self.data = tmp / "data"
        self.data.mkdir()
        self.repo = tmp / "repo"
        for base, rel in (("kwin", "3.1"), ("mesa", "93.1")):
            d = self.repo / "packages" / base
            d.mkdir(parents=True)
            ver = "6.8.3" if base == "kwin" else "27.0.0"
            epoch = "epoch=1\n" if base == "mesa" else ""
            (d / "PKGBUILD").write_text(f"pkgname={base}\npkgver={ver}\npkgrel={rel}\n{epoch}")
        for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
            self.git(*cmd, date=500)

    def git(self, *args, date=500):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_AUTHOR_DATE=f"@{date} +0000", GIT_COMMITTER_DATE=f"@{date} +0000")
        subprocess.run(["git", *args], cwd=self.repo, env=env, check=True, capture_output=True)

    def set(self, repo: str, name: str, **fields):
        for p in self.alarm[repo]:
            if p["NAME"] == name:
                p.update(fields)
                return
        self.alarm[repo].append({"NAME": name, **fields})

    def build(self):
        kwin = write_pkg(self.data / "kwin-6.8.3-3.1-aarch64.pkg.tar", "kwin", "6.8.3-3.1",
                         ["glibc", "qt6-base", "kdecoration", "libinput", "qt6-base=6.12.1"], self.installed,
                         {"usr/bin/kwin_wayland": ["libc.so.6", "libQt6Core.so.6", "libinput.so.10",
                                                   "libkdecorations3private.so.2", "libkwin.so.6"],
                          "usr/lib/libkwin.so.6.8.3": ["libc.so.6"]},
                         symlinks={"usr/lib/libkwin.so.6": "libkwin.so.6.8.3"})
        mesa = write_pkg(self.data / "mesa-1_27.0.0-93.1-aarch64.pkg.tar", "mesa", "1:27.0.0-93.1",
                         ["glibc", "llvm-libs"], self.installed,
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

    def check(self, *extra, issues=None) -> dict:
        self.build()
        plan = self.tmp / "plan.json"
        args = ["check", "--alarm", str(self.data), "--portal", str(self.data), "--packages-dir",
                str(self.repo / "packages"), "--plan", str(plan), "--soname-check", "auto", *extra]
        if issues is not None:
            (self.tmp / "issues.json").write_text(json.dumps(issues))
            args += ["--issues-json", str(self.tmp / "issues.json")]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = pr.main(args)
        if rc != 0:
            raise AssertionError(f"check exited {rc}")
        return {b["base"]: b for b in json.loads(plan.read_text())["bases"]}


class PlanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._min = dict(pr.MIN_PACKAGES)
        pr.MIN_PACKAGES.clear()
        self.addCleanup(pr.MIN_PACKAGES.update, self._min)
        self.f = Fixture(Path(self._tmp.name))

    def test_nothing_changed(self):
        plan = self.f.check()
        self.assertEqual(plan["kwin"]["status"], "ok")
        self.assertEqual(plan["mesa"]["status"], "ok")

    def test_qt_pkgrel_bump_is_ignored(self):
        self.f.set("extra", "qt6-base", VERSION="6.12.1-2")
        self.assertEqual(self.f.check()["kwin"]["status"], "ok")

    def test_qt_patch_release_rebuilds_kwin(self):
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        kwin = self.f.check()["kwin"]
        self.assertEqual((kwin["status"], kwin["action"], kwin["target_version"]), ("build", "rebuild", "6.8.3-3.2"))
        self.assertIn("qt6-base=6.12.1", kwin["rebuild"][0])

    def test_soname_bump_rebuilds(self):
        self.f.set("extra", "libinput", VERSION="1.33.0-1", PROVIDES=["libinput.so=11-64"],
                   FILES=["usr/lib/libinput.so.11"])
        kwin = self.f.check()["kwin"]
        self.assertEqual(kwin["status"], "build")
        self.assertTrue(any("libinput.so.10" in r for r in kwin["rebuild"]))

    def test_llvm_bump_rebuilds_mesa(self):
        self.f.set("extra", "llvm-libs", VERSION="24.1.0-1", PROVIDES=["libLLVM.so=24.1-64"],
                   FILES=["usr/lib/libLLVM.so.24.1"])
        mesa = self.f.check()["mesa"]
        self.assertEqual((mesa["status"], mesa["target_version"]), ("build", "1:27.0.0-93.2"))

    def test_soname_moved_to_other_package_needs_attention(self):
        self.f.set("extra", "libinput", VERSION="1.33.0-1", FILES=[])
        self.f.set("extra", "libinput-tools", VERSION="1.33.0-1", FILES=["usr/lib/libinput.so.10"])
        self.assertEqual(self.f.check()["kwin"]["status"], "blocked")

    def test_alarm_point_release_rebases_kwin(self):
        self.f.set("extra", "kwin", VERSION="6.8.4-1")
        kwin = self.f.check()["kwin"]
        self.assertEqual((kwin["status"], kwin["action"], kwin["target_version"], kwin["hold"], kwin["update_sums"]),
                         ("build", "rebase", "6.8.4-1", False, True))

    def test_new_plasma_series_is_held(self):
        self.f.set("extra", "kwin", VERSION="6.9.0-1")
        self.assertTrue(self.f.check()["kwin"]["hold"])
        self.assertFalse(self.f.check("--publish-series-upgrade", "kwin")["kwin"]["hold"])

    def test_newer_alarm_mesa_asks_for_a_manual_rebase(self):
        self.f.set("extra", "mesa", VERSION="1:27.0.1-1")
        mesa = self.f.check()["mesa"]
        self.assertEqual(mesa["status"], "manual")
        self.assertTrue(mesa["needs_issue"])

    def test_versioned_reverse_dependency_blocks(self):
        self.f.set("extra", "plasma-workspace", DEPENDS=["kwin>=6.8.4"])
        self.assertEqual(self.f.check()["kwin"]["status"], "blocked")

    def test_missing_dependency_blocks(self):
        self.f.alarm["extra"] = [p for p in self.f.alarm["extra"] if p["NAME"] != "kdecoration"]
        self.assertEqual(self.f.check()["kwin"]["status"], "blocked")

    def test_force(self):
        kwin = self.f.check("--force", "kwin")["kwin"]
        self.assertEqual((kwin["status"], kwin["target_version"]), ("build", "6.8.3-3.2"))

    def test_unpublished_source_change_blocks_until_allowed(self):
        (self.f.repo / "packages/kwin/kwin.patch").write_text("change\n")
        self.f.git("add", "-A", date=5000)
        self.f.git("commit", "-q", "-m", "patch", date=5000)
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        self.assertEqual(self.f.check()["kwin"]["status"], "blocked")
        self.assertEqual(self.f.check("--allow-source-changes")["kwin"]["status"], "build")

    def test_version_bookkeeping_commit_is_not_a_source_change(self):
        path = self.f.repo / "packages/kwin/PKGBUILD"
        path.write_text(path.read_text().replace("pkgrel=3.1", "pkgrel=3.2"))
        self.f.git("commit", "-q", "-am", "bump", date=5000)
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        kwin = self.f.check()["kwin"]
        self.assertEqual((kwin["status"], kwin["target_version"]), ("build", "6.8.3-3.2"))

    def test_known_failure_is_not_retried_until_inputs_move(self):
        self.f.set("extra", "qt6-base", VERSION="6.12.2-1")
        fp = self.f.check()["kwin"]["fingerprint"]
        issues = [{"number": 7, "title": "[portal] kwin: automatic rebuild needs attention", "body": "x",
                   "comments": [{"body": f"<!-- portal-rebuild fingerprint={fp} -->"}]}]
        self.assertEqual(self.f.check(issues=issues)["kwin"]["status"], "known")
        self.f.set("extra", "kdecoration", VERSION="6.8.3-2")
        self.assertEqual(self.f.check(issues=issues)["kwin"]["status"], "build")
        self.assertEqual(self.f.check("--force", "kwin", issues=issues)["kwin"]["status"], "build")


class IssueTest(unittest.TestCase):
    def base(self, **kw):
        p = {"base": "kwin", "status": "build", "action": "rebuild", "target_version": "6.8.3-3.2",
             "published": "6.8.3-3.1", "alarm": "6.8.3-3", "hold": False, "manual": [], "attention": [],
             "rebuild": ["x"], "source_changes": [], "fingerprint": "f1", "issue": None, "issue_fingerprint": None}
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

    def test_held_series_reports(self):
        acts = pr.issue_actions(self.base(hold=True), {"kwin": "success"}, set())
        self.assertEqual(acts[0]["op"], "report")
        self.assertIn("publish_series_upgrade=kwin", acts[0]["problems"][0])

    def test_known_is_quiet(self):
        self.assertEqual(pr.issue_actions(self.base(status="known", issue=3), {}, set()), [])


class BookkeepingTest(unittest.TestCase):
    def test_lines(self):
        for line in ("+pkgver=6.8.4", "-pkgrel=3.1", "+sha256sums=('abc'", "+  'fd5cb783f220ea4526a9afee2f72b582c3e87ef7f91b19bc5c7a6662ffe7fbdc'",
                     "-  'SKIP'", "+  'SKIP')"):
            self.assertTrue(pr.BOOKKEEPING_RE.match(line), line)
        for line in ("+depends+=(foo)", "+  patch -Np1 -i x", "-_dirver=6.8"):
            self.assertFalse(pr.BOOKKEEPING_RE.match(line), line)


if __name__ == "__main__":
    unittest.main()
