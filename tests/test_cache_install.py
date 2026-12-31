"""Offline worker checks with synthetic runtime archives and no cloud writes."""

import gzip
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

from vp import cache_transport, runtime_inputs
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
        "object": f"committed/{runtime_inputs.fingerprint(identity)}/{'1' * 32}{runtime_inputs.archive_suffix(layer)}",
        "generation": "14",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def archive(*entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as out:
        for name, data in entries:
            entry = tarfile.TarInfo(name)
            if name.startswith("tools/bin/"):
                entry.mode = 0o755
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
            "layers": {
                name: descriptor(name, name.encode())
                for name in ("source", "python", "tools")
            },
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
            patch.object(cache_transport, "_opener", return_value=client),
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
                    dict(
                        self.plan,
                        layers=dict(self.plan["layers"], source=dict(desc, **changes)),
                    )
                )
        with self.assertRaises(ValueError):
            installer.validate(dict(self.plan, exact=True))
        for missing in ("python", "tools", "source"):
            layers = self.plan["layers"].copy()
            del layers[missing]
            with self.assertRaises(ValueError):
                installer.validate(dict(self.plan, layers=layers))

    def regional(self, packed):
        # Stage a real gzip bootstrap before any zstd invocation. The fixture
        # delegates to the test host's decoder instead of distributing a binary.
        decoder = f'#!/bin/sh\nexec {shutil.which("zstd")} "$@"\n'.encode()
        packed["tools"] = gzip.compress(archive(("tools/bin/zstd", decoder)), mtime=0)
        self.plan["layers"] = {
            name: descriptor(name, data) for name, data in packed.items()
        }
        self.enterContext(patch.object(installer.cache_tools, "activate"))
        return self.enterContext(
            patch.object(
                installer,
                "download",
                side_effect=lambda d: io.BytesIO(packed[d["identity"]["layer"]]),
            )
        )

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
        python = archive(("python/.keep", b""), ("cache/.keep", b""))
        lean = archive((".elan/.keep", b""), ("source/lean/.lake/target", b"proof"))
        get = self.regional(
            {
                "source": packed,
                "python": subprocess.check_output(["zstd", "-qc"], input=python),
                "lean/project-lake": subprocess.check_output(
                    ["zstd", "-qc"], input=lean
                ),
            }
        )
        desc = self.plan["layers"]["source"]
        with self.subTest("replay"):
            installer.stage(self.plan, self.root, self.state)
            bundle = self.root / "source.bundle"
            self.assertEqual(bundle.read_bytes(), b"git")
            bundle.write_bytes(b"corrupt extraction")
            installer.stage(self.plan, self.root, self.state)
            self.assertEqual(bundle.read_bytes(), b"git")
            self.assertEqual(
                [call.args[0]["identity"]["layer"] for call in get.call_args_list],
                ["tools", "source", "python", "lean/project-lake"],
            )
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
            self.regional({"source": data, "python": b"unused"})
            self.plan["layers"]["source"]["sha256"] = "a" * 64
            with self.assertRaises((ValueError, tarfile.TarError)):
                installer.stage(self.plan, self.root, self.state)
            self.assertFalse((self.state / "current").exists())
            self.assertFalse((self.root / "source.bundle").exists())
            # The tools digest has already been verified before opening source.
            self.assertEqual(
                [p.name for p in (self.state / "archives").iterdir()],
                [self.plan["layers"]["tools"]["sha256"]],
            )

    def test_corrupt_bootstrap_cannot_decode_any_layer(self):
        get = self.regional({"python": b"unused", "source": b"unused"})
        tools = self.plan["layers"]["tools"]
        tools["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            installer.stage(self.plan, self.root, self.state)
        get.assert_called_once_with(tools)
        installer.cache_tools.activate.assert_not_called()
        self.assertFalse((self.state / "current").exists())

    def test_missing_locked_package_never_retries_online(self):
        failure = subprocess.CalledProcessError(7, ["uv", "sync"])
        with (
            patch.object(Path, "home", return_value=self.root),
            patch.object(runtime_inputs, "current_identity", return_value=None),
            patch.object(installer.subprocess, "run", side_effect=failure) as run,
            self.assertRaises(subprocess.CalledProcessError) as error,
        ):
            installer.install(self.root, self.state, {"source", "tools", "python"})
        self.assertEqual(error.exception.returncode, 7)
        run.assert_called_once_with(
            ["uv", "sync", "--locked", "--offline"], check=True, cwd=self.root
        )

    def test_lean_and_sync_are_offline(self):
        lean = self.root / "lean"
        lean.mkdir()
        layers = {"source", "python", "tools", "lean/project-lake"}
        with (
            patch.object(Path, "home", return_value=self.root),
            patch.object(
                runtime_inputs,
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
            runtime_inputs.git(source, "init", "-q", "-b", "vp-source")
            runtime_inputs.git(source, "add", ".")
            runtime_inputs.git(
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
            runtime_inputs.git(
                source, "bundle", "create", bundle, "refs/heads/vp-source"
            )
            data = {
                "source": archive(("source.bundle", bundle.read_bytes())),
                "python": archive(("python/.keep", b""), ("cache/.keep", b"")),
            }
            packed = {
                key: subprocess.check_output(["zstd", "-qc"], input=content)
                for key, content in data.items()
            }
            self.regional(packed)
            plan = dict(
                self.plan,
                kind="cpu",
                revision=runtime_inputs.git(source, "rev-parse", "HEAD")
                .decode()
                .strip(),
                layers={key: descriptor(key, value) for key, value in packed.items()},
            )
            installer.validate(plan)
            installer.stage(plan, self.root, self.state)
            checkout = self.root / "checkout"
            runtime_inputs.git(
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
            self.assertEqual(receipt["fingerprint"], runtime_inputs.fingerprint(plan))
            self.assertFalse(receipt["cuda_ready"])

    def test_cuda_gate_and_checkout_mismatch(self):
        current = self.state / "current"
        current.mkdir()
        (current / "receipt.json").write_text(
            json.dumps({"plan": self.plan, "timings": {}})
        )
        ready = self.state / "runtime-ready.json"
        with (
            patch.object(runtime_inputs, "git", return_value=b"changed") as git,
            patch.object(installer, "install"),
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
