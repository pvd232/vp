"""Check committed VIPER pins independently of system image selection."""

import unittest
from pathlib import Path
from unittest.mock import patch

from vp import runtime, runtime_inputs


class RuntimeInputs(unittest.TestCase):
    def test_git_dependency_requires_the_exact_pushed_pin(self):
        name = "viper-provenance"
        url = "https://github.com/example/viper.git"
        pin = "a" * 40
        root = {
            "name": "demo",
            "source": {"editable": "."},
            "dependencies": [{"name": name}],
        }
        dependency = {"name": name, "source": {"git": f"{url}?rev={pin}#{pin}"}}
        lock = {"version": 1, "package": [root, dependency]}
        for style in ("direct", "uv"):
            for revision in (pin, "b" * 40, "main", pin[:7]):
                with self.subTest(style=style, revision=revision):
                    metadata = {"project": {"name": "demo", "dependencies": [name]}}
                    if style == "direct":
                        metadata["project"]["dependencies"] = [
                            f"{name}[gcs,hf] @ git+{url}@{revision}"
                        ]
                    else:
                        metadata["tool"] = {
                            "uv": {"sources": {name: {"git": url, "rev": revision}}}
                        }
                    if revision == pin:
                        self.assertEqual(
                            runtime._locked_sources(lock, None, metadata)[0][-1], pin
                        )
                    else:
                        with self.assertRaises(ValueError):
                            runtime._locked_sources(lock, None, metadata)

    def test_lean_targets_require_a_pinned_sibling_and_valid_names(self):
        vp = {"viper-lean-targets": ["Check"]}
        tool = {"vp": vp}
        with self.assertRaises(ValueError):
            runtime_inputs.identity({"tool": tool})
        tool["uv"] = {"sources": {"viper-provenance": {"path": "../viper"}}}
        for revision in ("main", "a" * 7, "a" * 40):
            vp["viper-revision"] = revision
            if len(revision) < 40:
                with self.assertRaises(ValueError):
                    runtime_inputs.identity({"tool": tool})
            else:
                self.assertEqual(
                    runtime_inputs.identity({"tool": tool})["viper_revision"], revision
                )
        for targets in ("Check", ["--build"], ["../Check"]):
            vp["lean-targets"] = targets
            with self.assertRaises(ValueError):
                runtime_inputs.identity({"tool": tool})

    def test_lake_failure_cannot_trigger_rebuild(self):
        with patch.object(runtime_inputs.subprocess, "run", side_effect=OSError) as run:
            with self.assertRaises(OSError):
                runtime_inputs.lake_build(Path("demo/lean"), ["Check"])
            run.assert_called_once()
            self.assertEqual(
                run.call_args.args[0][1:], ["--no-build", "build", "Check"]
            )
