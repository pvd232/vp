"""Offline worker checks with synthetic runtime archives and no cloud writes."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vp import seed
from vp.scripts import cache_install as installer


def descriptor(layer, data):
    identity = {
        "schema": 1,
        "scope": "a" * 64,
        "key": "b" * 64,
        "layer": layer,
        "image": "lab/worker@sha256:" + "c" * 64,
    }
    return {
        "identity": identity,
        "bucket": "vp-runtime-" + "d" * 40,
        "object": f"committed/{seed.fingerprint(identity)}/{'1' * 32}.tar.zst",
        "generation": "14",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def archive(*entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as out:
        for name, data in entries:
            entry = tarfile.TarInfo(name)
            if isinstance(data, tuple):
                entry.type, entry.linkname = data
                out.addfile(entry)
            else:
                entry.size = len(data)
                out.addfile(entry, io.BytesIO(data))
    return stream.getvalue()


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.root / ".vp"
        self.state.mkdir()
        self.plan = {
            "kind": "gpu",
            "revision": "2" * 40,
            "region": "asia-east1",
            "exact": True,
            "layers": {"source": descriptor("source", b"source")},
        }

    def test_descriptor_and_transport_pin(self):
        installer.validate(self.plan)
        desc = self.plan["layers"]["source"]
        client = Mock()
        response = io.BytesIO(b"x")
        response.status = 200
        response.headers = {"x-goog-generation": "15"}
        client.open.side_effect = [io.BytesIO(b'{"access_token":"test"}'), response]
        with (
            patch.object(installer.source_cache, "_opener", return_value=client),
            self.assertRaisesRegex(ValueError, "generation"),
        ):
            installer.download(desc)
        self.assertTrue(response.closed)
        self.assertIn("generation=14", client.open.call_args.args[0].full_url)
        for changes in (
            {"generation": "latest"},
            {"object": "candidate/a"},
            {"size": True},
            {"bucket": "private"},
            {"sha256": "abc"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                installer.validate(
                    dict(self.plan, layers={"source": dict(desc, **changes)})
                )
        with self.assertRaises(ValueError):
            installer.validate(dict(self.plan, exact=False))

    def unpack(self, data, budget=100):
        directory = Path(tempfile.mkdtemp(dir=self.root))
        installer.extract(io.BytesIO(data), directory, "python", budget)
        return directory

    def test_extract_confines_links_and_strips_privileges(self):
        directory = self.unpack(
            archive(
                ("cache/tool", b"cached"),
                ("python/bin/tool", (tarfile.SYMTYPE, "../../cache/tool")),
                ("cache/hard", (tarfile.LNKTYPE, "cache/tool")),
            )
        )
        self.assertEqual((directory / "python/bin/tool").read_bytes(), b"cached")
        self.assertTrue((directory / "cache/hard").samefile(directory / "cache/tool"))
        self.assertEqual((directory / "cache/tool").stat().st_mode & 0o777, 0o600)

    def test_relocate_uv_interpreter_alias_only(self):
        alias = "python/cpython-3.13-linux-x86_64-gnu"
        target = "python/cpython-3.13.18-linux-x86_64-gnu"
        entries = [("cache/tool", b"x"), (target + "/bin/python", b"binary")]
        root = self.unpack(
            archive(*entries, (alias, (tarfile.SYMTYPE, "/home/runner/" + target)))
        )
        self.assertEqual((root / alias).readlink(), Path(target).relative_to("python"))
        self.assertTrue((root / alias).samefile(root / target))
        for wrong in (
            "/tmp/" + target,
            "/home/runner/" + target.replace("3.13", "3.12"),
            "/home/runner/" + target + "/..",
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.unpack(archive(*entries, (alias, (tarfile.SYMTYPE, wrong))))

    def test_rejects_escape_special_duplicate_truncation_and_disk_limit(self):
        base = [("cache/item", b"x"), ("python/tool", b"y")]
        for extra in (
            [("/tmp/escape", b"")],
            [("cache/../../escape", b"")],
            [("cache/item", b"")],
            [("cache/special", (tarfile.FIFOTYPE, ""))],
            [("cache/link", (tarfile.SYMTYPE, "/tmp"))],
            [("cache/link", (tarfile.SYMTYPE, "../../outside"))],
            [("cache/link", (tarfile.LNKTYPE, "../../outside"))],
            [
                ("cache/link", (tarfile.SYMTYPE, "../../outside")),
                ("cache/link/tool", b"x"),
            ],
        ):
            with self.subTest(extra=extra), self.assertRaises((ValueError, OSError)):
                self.unpack(archive(*base, *extra))
        self.assertFalse((self.root / "outside").exists())
        with self.assertRaises(ValueError):
            self.unpack(archive(*base), budget=1)
        with self.assertRaises((ValueError, tarfile.TarError)):
            self.unpack(archive(*base)[:2048])
        with self.assertRaises(ValueError):
            self.unpack(archive(*base) + b"data")
        broken = bytearray(archive(*base))
        broken[2048] = 65
        with self.assertRaises(ValueError):
            self.unpack(bytes(broken))

    @unittest.skipUnless(shutil.which("zstd"), "requires zstd decoder")
    def test_single_stream_atomic_commit_and_verified_local_replay(self):
        raw = archive(("source.bundle", b"git"))
        packed = subprocess.check_output(["zstd", "-qc"], input=raw)
        desc = descriptor("source", packed)
        self.plan["layers"]["source"] = desc
        with patch.object(
            installer, "download", return_value=io.BytesIO(packed)
        ) as get:
            installer.stage(self.plan, self.root, self.state)
            bundle = self.root / "source.bundle"
            self.assertEqual(bundle.read_bytes(), b"git")
            bundle.write_bytes(b"corrupt extraction")
            installer.stage(self.plan, self.root, self.state)
            self.assertEqual(bundle.read_bytes(), b"git")
            get.assert_called_once_with(desc)
            self.assertTrue(
                json.loads((self.state / "current/receipt.json").read_text())[
                    "timings"
                ]["source"]["local"]
            )
            (self.state / "archives" / desc["sha256"]).write_bytes(packed + b"x")
            with self.assertRaises((ValueError, tarfile.TarError)):
                installer.stage(self.plan, self.root, self.state)
            self.assertFalse((self.state / "runtime-ready.json").exists())
            self.assertEqual(bundle.read_bytes(), b"git")

    @unittest.skipUnless(shutil.which("zstd"), "requires zstd decoder")
    def test_reject_digest_and_truncation_before_exposure(self):
        packed = subprocess.check_output(
            ["zstd", "-qc"], input=archive(("source.bundle", b"git"))
        )
        for data in (packed, packed[:-2]):
            self.plan["layers"]["source"] = dict(
                descriptor("source", data), sha256="a" * 64
            )
            with (
                patch.object(installer, "download", return_value=io.BytesIO(data)),
                self.assertRaises((ValueError, tarfile.TarError)),
            ):
                installer.stage(self.plan, self.root, self.state)
            self.assertFalse((self.state / "current").exists())
            self.assertFalse((self.root / "source.bundle").exists())
            self.assertEqual(list((self.state / "archives").iterdir()), [])

    def test_lean_and_sync_are_offline(self):
        lean = self.root / "lean"
        lean.mkdir()
        layers = {"source", "python", "lean/project-lake"}
        with (
            patch.object(Path, "home", return_value=self.root),
            patch.object(
                seed,
                "current_identity",
                return_value={"lean-targets": ["Proof"], "viper-lean-targets": []},
            ),
            patch.object(installer.subprocess, "run") as run,
        ):
            installer.install(self.root, self.state, layers)
            self.assertEqual(
                run.call_args_list[0].args[0], ["uv", "sync", "--locked", "--offline"]
            )
            self.assertEqual(
                run.call_args_list[1].args[0][1:], ["--no-build", "build", "Proof"]
            )
            with self.assertRaisesRegex(ValueError, "Lean"):
                installer.install(self.root, self.state, layers - {"lean/project-lake"})

    @unittest.skipUnless(
        shutil.which("uv") and shutil.which("zstd"), "requires uv and zstd"
    )
    def test_offline_synthetic_checkout_to_ready_receipt(self):
        """Use only a local, dependency-free project, a temporary HOME and the test interpreter."""
        source = self.root / "demo"
        source.mkdir()
        source.joinpath("pyproject.toml").write_text(
            '[project]\nname="demo"\nversion="1"\nrequires-python=">=3.11"\n'
        )
        source.joinpath(".python-version").write_text(
            f"{sys.version_info.major}.{sys.version_info.minor}"
        )
        with patch.dict(
            os.environ,
            HOME=str(self.root),
            UV_OFFLINE="1",
            UV_PYTHON_DOWNLOADS="never",
            UV_PYTHON=sys.executable,
        ):
            subprocess.run(
                ["uv", "lock", "--offline", "--no-cache"], cwd=source, check=True
            )
            seed.git(source, "init", "-q", "-b", "vp-source")
            seed.git(source, "add", ".")
            seed.git(
                source,
                "-c",
                "user.email=test@example.org",
                "-c",
                "user.name=Test",
                "commit",
                "-qm",
                "local test",
            )
            bundle = self.root / "test.bundle"
            seed.git(source, "bundle", "create", bundle, "refs/heads/vp-source")
            data = {
                "source": archive(("source.bundle", bundle.read_bytes())),
                "python": archive(("python/.keep", b""), ("cache/.keep", b"")),
            }
            packed = {
                key: subprocess.check_output(["zstd", "-qc"], input=content)
                for key, content in data.items()
            }
            plan = dict(
                self.plan,
                kind="cpu",
                exact=False,
                revision=seed.git(source, "rev-parse", "HEAD").decode().strip(),
                layers={key: descriptor(key, value) for key, value in packed.items()},
            )
            installer.validate(plan)
            with patch.object(
                installer,
                "download",
                side_effect=lambda d: io.BytesIO(packed[d["identity"]["layer"]]),
            ):
                installer.stage(plan, self.root, self.state)
            checkout = self.root / "checkout"
            seed.git(
                self.root,
                "clone",
                "-q",
                "--branch",
                "vp-source",
                self.root / "source.bundle",
                checkout,
            )
            installer.verify(plan, checkout, self.state)
            self.assertTrue((checkout / ".venv/bin/python").is_file())
            receipt = json.loads((self.state / "runtime-ready.json").read_bytes())
            self.assertTrue(receipt["verified"])
            self.assertEqual(receipt["fingerprint"], seed.fingerprint(plan))
            self.assertFalse(receipt["cuda_ready"])

    def test_cuda_gate_and_checkout_mismatch(self):
        current = self.state / "current"
        current.mkdir()
        (current / "receipt.json").write_text(
            json.dumps({"plan": self.plan, "timings": {}})
        )
        ready = self.state / "runtime-ready.json"
        with (
            patch.object(seed, "git", return_value=b"changed") as git,
            patch.object(installer.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "checkout"):
                installer.verify(self.plan, self.root, self.state)
            run.assert_not_called()
            git.return_value = self.plan["revision"].encode()
            run.side_effect = [None, RuntimeError("CUDA failed")]
            with self.assertRaisesRegex(RuntimeError, "CUDA failed"):
                installer.verify(self.plan, self.root, self.state)
            self.assertFalse(ready.exists())
            run.side_effect = None
            installer.verify(self.plan, self.root, self.state)
            self.assertIn("torch.cuda.synchronize()", run.call_args.args[0][-1])
            self.assertTrue(json.loads(ready.read_text())["cuda_ready"])
