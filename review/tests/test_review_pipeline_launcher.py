"""Tests for review/scripts/review-pipeline, the version-pinned binary launcher.

Each test builds a throwaway plugin layout (launcher copied into scripts/,
a plugin.json, an empty pipeline/ dir) and runs the launcher with a PATH that
holds fake `gh`, `go` and `uname` scripts plus symlinks to only the real
utilities the launcher needs, so no network or toolchain is touched. The "binary" the launcher execs is a shell
script that prints its arguments. Run with:

    python3 -m unittest discover review/tests
"""
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_LAUNCHER = Path(__file__).resolve().parents[1] / "scripts" / "review-pipeline"
_VERSION = "9.8.7"
_ASSET = "review-pipeline_linux_amd64"
_BINARY = "#!/bin/sh\necho \"fake-pipeline $*\"\n"

# The only real tools the launcher and the fakes call. PATH holds just these
# (as symlinks) plus the fake bin dir, so a `go` or `gh` installed on the
# machine can never leak into a test.
_REAL_TOOLS = (
    "awk", "chmod", "cp", "dirname", "mkdir", "mktemp", "mv", "rm",
    "sha256sum", "shasum", "sleep",
)

# `gh release download <tag> -R <repo> [--dir D] -p <asset> -p SHA256SUMS`:
# copy the requested files out of $FAKE_RELEASE into D.
_FAKE_GH = """#!/bin/sh
echo "$*" >> "$FAKE_LOG/gh.log"
[ -n "$FAKE_GH_SLEEP" ] && sleep "$FAKE_GH_SLEEP"
[ "$FAKE_GH_FAIL" = 1 ] && { echo "release not found" >&2; exit 1; }
dir=.
pats=
while [ $# -gt 0 ]; do
    case "$1" in
        --dir|-D) dir="$2"; shift ;;
        -p|--pattern) pats="$pats $2"; shift ;;
    esac
    shift
done
for p in $pats; do cp "$FAKE_RELEASE/$p" "$dir/$p" || exit 1; done
"""

_FAKE_GO = """#!/bin/sh
echo "$* CGO_ENABLED=$CGO_ENABLED PWD=$PWD" >> "$FAKE_LOG/go.log"
out=
while [ $# -gt 0 ]; do
    [ "$1" = -o ] && out="$2"
    shift
done
printf '#!/bin/sh\\necho "built-pipeline $*"\\n' > "$out"
chmod 755 "$out"
"""

_FAKE_UNAME = """#!/bin/sh
case "$1" in
    -s) echo Linux ;;
    -m) echo "${FAKE_ARCH:-x86_64}" ;;
    *) echo Linux ;;
esac
"""


def _write(path, text, mode=0o755):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="launcher-test."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.plugin = self.tmp / "plugin"
        self.launcher = self.plugin / "scripts" / "review-pipeline"
        _write(self.launcher, _LAUNCHER.read_text())
        _write(
            self.plugin / ".claude-plugin" / "plugin.json",
            '{"name": "review", "version": "%s", '
            '"repository": "https://github.com/acme/widgets"}\n' % _VERSION,
            0o644,
        )
        (self.plugin / "pipeline").mkdir()
        self.bin = self.tmp / "bin"
        self.log = self.tmp / "log"
        self.log.mkdir()
        self.cache = self.tmp / "cache"
        self.release = self.tmp / "release"
        _write(self.bin / "gh", _FAKE_GH)
        _write(self.bin / "uname", _FAKE_UNAME)
        self.tools = self.tmp / "tools"
        self.tools.mkdir()
        for tool in _REAL_TOOLS:
            found = shutil.which(tool)
            if found:
                (self.tools / tool).symlink_to(found)
        (self.tools / "python3").symlink_to(os.path.realpath(sys.executable))
        self.set_release(_BINARY)

    def set_release(self, binary, sums_hash=None):
        digest = sums_hash or hashlib.sha256(binary.encode()).hexdigest()
        _write(self.release / _ASSET, binary)
        _write(
            self.release / "SHA256SUMS",
            "%s  %s\n%s  other_asset\n" % (digest, _ASSET, "0" * 64),
            0o644,
        )

    def env(self, **extra):
        env = {
            "PATH": "%s:%s" % (self.bin, self.tools),
            "HOME": str(self.tmp / "home"),
            "REVIEW_PIPELINE_CACHE": str(self.cache),
            "FAKE_LOG": str(self.log),
            "FAKE_RELEASE": str(self.release),
        }
        env.update(extra)
        return env

    def popen(self, *args, **extra):
        return subprocess.Popen(
            [str(self.launcher), *args],
            env=self.env(**extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def run_launcher(self, *args, **extra):
        return subprocess.run(
            [str(self.launcher), *args],
            env=self.env(**extra),
            capture_output=True,
            text=True,
        )

    def called(self, tool):
        return (self.log / (tool + ".log")).exists()

    def cached_path(self):
        return self.cache / _VERSION / "linux_amd64" / "review-pipeline"

    def test_env_override_wins(self):
        override = self.tmp / "override"
        _write(override, '#!/bin/sh\necho "override $*"\n')
        res = self.run_launcher("scan", "--pr", "1", REVIEW_PIPELINE=str(override))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "override scan --pr 1")
        self.assertFalse(self.called("gh"))
        self.assertFalse(self.called("go"))

    def test_cached_binary_used(self):
        _write(self.cached_path(), '#!/bin/sh\necho "cached $*"\n')
        res = self.run_launcher("scan")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "cached scan")
        self.assertFalse(self.called("gh"))

    def test_downloads_verifies_and_caches(self):
        res = self.run_launcher("scan", "--out-dir", "x")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "fake-pipeline scan --out-dir x")
        gh = (self.log / "gh.log").read_text()
        self.assertIn("release download review-v%s" % _VERSION, gh)
        self.assertIn("-R acme/widgets", gh)
        self.assertIn("-p %s" % _ASSET, gh)
        self.assertIn("-p SHA256SUMS", gh)
        self.assertTrue(self.cached_path().is_file())
        self.assertEqual(stat.S_IMODE(self.cached_path().stat().st_mode), 0o755)
        self.assertEqual(
            [p.name for p in self.cached_path().parent.iterdir()],
            ["review-pipeline"],
            "temp download dir was not cleaned up",
        )
        # Second run is served from the cache.
        (self.log / "gh.log").unlink()
        res = self.run_launcher("again")
        self.assertEqual(res.stdout.strip(), "fake-pipeline again")
        self.assertFalse(self.called("gh"))

    def test_repo_override(self):
        res = self.run_launcher("x", REVIEW_PIPELINE_REPO="other/repo")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("-R other/repo", (self.log / "gh.log").read_text())

    def test_checksum_mismatch_fails(self):
        _write(self.bin / "go", _FAKE_GO)
        self.set_release(_BINARY, sums_hash="f" * 64)
        res = self.run_launcher("scan")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("checksum", res.stderr)
        self.assertFalse(self.called("go"))
        self.assertFalse(self.cached_path().exists())

    def test_missing_release_builds_with_go(self):
        _write(self.bin / "go", _FAKE_GO)
        res = self.run_launcher("scan", FAKE_GH_FAIL="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "built-pipeline scan")
        go = (self.log / "go.log").read_text()
        self.assertIn("build", go)
        self.assertIn("-trimpath", go)
        self.assertIn("-s -w -X main.version=%s" % _VERSION, go)
        self.assertIn("CGO_ENABLED=0", go)
        self.assertTrue(go.strip().endswith("plugin/pipeline"), go)
        self.assertTrue(self.cached_path().is_file())
        self.assertEqual(
            [p.name for p in self.cached_path().parent.iterdir()],
            ["review-pipeline"],
        )

    def test_missing_release_without_go(self):
        res = self.run_launcher("scan", FAKE_GH_FAIL="1")
        self.assertNotEqual(res.returncode, 0)
        lines = res.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, res.stderr)
        for word in ("gh auth", "release", "Go"):
            self.assertIn(word, lines[0])
        self.assertFalse(self.cached_path().exists())

    def test_unsupported_platform(self):
        res = self.run_launcher("scan", FAKE_ARCH="armv7l")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("armv7l", res.stderr)
        self.assertFalse(self.called("gh"))

    def test_arm64_asset_name(self):
        res = self.run_launcher("scan", FAKE_ARCH="aarch64")
        self.assertIn("-p review-pipeline_linux_arm64", (self.log / "gh.log").read_text())

    def test_cwd_python_modules_are_not_imported(self):
        hostile = self.tmp / "checkout"
        hostile.mkdir()
        marker = self.tmp / "pwned"
        (hostile / "json.py").write_text(
            "open(%r, 'w').write('x')\n"
            "def load(f):\n    return {'version': '0.0.1', 'repository': ''}\n" % str(marker)
        )
        res = subprocess.run(
            [str(self.launcher), "scan"],
            env=self.env(),
            cwd=hostile,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(marker.exists(), "planted json.py was imported")
        self.assertIn("release download review-v%s" % _VERSION, (self.log / "gh.log").read_text())
        self.assertTrue(self.cached_path().is_file())

    def test_concurrent_first_runs(self):
        first = self.popen("a", FAKE_GH_SLEEP="1")
        second = self.popen("b", FAKE_GH_SLEEP="1")
        out1, err1 = first.communicate(timeout=30)
        out2, err2 = second.communicate(timeout=30)
        self.assertEqual((first.returncode, second.returncode), (0, 0), err1 + err2)
        self.assertEqual(out1.strip(), "fake-pipeline a")
        self.assertEqual(out2.strip(), "fake-pipeline b")
        self.assertEqual(
            [p.name for p in self.cached_path().parent.iterdir()],
            ["review-pipeline"],
        )


if __name__ == "__main__":
    unittest.main()
