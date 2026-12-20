"""Exercise checkout diagnostics using synthetic processes with all network I/O replaced."""

import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from vp.git_access import github_project, inspect


class GitAccessTests(unittest.TestCase):
    """Model one checkout with independently configurable Git and GitHub responses."""

    def setUp(self):
        """Intercept every subprocess before inspecting the synthetic project."""
        self.url = "git@github.com:example/project.git"
        self.answers = {
            "rev-parse": "true",
            "--is-shallow-repository": "false",
            "config": "configured",
            "symbolic-ref": "main",
            "--verify": "a" * 40,
            "status": "",
            "remote": "origin",
            "get-url": self.url,
            "ls-remote": "",
            ".login": "build-bot",
            ".permissions.push": "true",
        }
        self.run = self.enterContext(
            patch("vp.git_access.subprocess.run", side_effect=self.respond)
        )

    def respond(self, args, **kwargs):
        """Supply fake stdout, a command failure or an execution exception."""
        self.assertEqual(kwargs["cwd"], Path("checkout"))
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(kwargs["env"]["GH_PROMPT_DISABLED"], "1")
        self.assertEqual(kwargs["env"]["GIT_ASKPASS"], "/usr/bin/false")
        self.assertEqual(kwargs["env"]["SSH_ASKPASS_REQUIRE"], "never")
        self.assertEqual(kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "https:ssh")
        self.assertEqual(kwargs["env"]["GIT_NO_LAZY_FETCH"], "1")
        self.assertIn("BatchMode=yes", kwargs["env"]["GIT_SSH_COMMAND"])
        self.assertTrue(0 < kwargs["timeout"] <= 15)
        key = next(k for k in reversed(args) if k in self.answers)
        value = self.answers[key]
        if isinstance(value, Exception):
            raise value
        return subprocess.CompletedProcess(
            args, int(value is None), value or "", "private stderr"
        )

    def report(self, **options):
        """Check the public schema and index diagnostics by unique name."""
        rows = inspect(Path("checkout"), **options)
        for row in rows:
            self.assertEqual(set(row), {"name", "status", "detail", "fix"})
            self.assertIn(row["status"], ("ok", "warning", "error"))
            if row["status"] != "ok":
                self.assertTrue(row["fix"])
        self.assertEqual(len(rows), len({r["name"] for r in rows}))
        self.assertNotIn("private stderr", repr(rows))
        return {r["name"]: r for r in rows}

    def commands(self):
        """Return process arguments in execution order."""
        return [call.args[0] for call in self.run.call_args_list]

    def test_checkout(self):
        """A clean checkout exposes its branch and commit without probing push rights."""
        rows = self.report()
        self.assertTrue(all(row["status"] == "ok" for row in rows.values()))
        self.assertEqual(rows["branch"]["detail"], "main")
        self.assertEqual(rows["commit"]["detail"], "a" * 40)
        self.assertTrue(any("ls-remote" in cmd for cmd in self.commands()))
        self.assertEqual(
            [cmd[-1] for cmd in self.commands() if cmd[0] == "gh"], [".login"]
        )

    def test_local(self):
        """A detached local snapshot tolerates missing identity and excludes dirty files."""
        self.answers.update(remote="", config=None, status=" M tracked\0?? extra\0")
        self.answers["symbolic-ref"] = None
        rows = self.report()
        for name in ("identity", "branch", "worktree"):
            self.assertEqual(rows[name]["status"], "warning")
        self.assertIn("Missing Git settings", rows["identity"]["detail"])
        self.assertIn("detached HEAD", rows["branch"]["detail"])
        self.assertIn("only committed", rows["worktree"]["detail"])
        self.assertEqual(rows["remote"]["status"], "ok")
        self.assertIn("bundle", rows["remote"]["detail"])
        self.assertTrue(
            all(cmd[0] == "git" and "ls-remote" not in cmd for cmd in self.commands())
        )
        self.assertEqual(self.report(push=True)["push"]["status"], "error")

    def test_missing_checkout_or_commit(self):
        """Reject unreadable revisions and stop early outside a worktree."""
        self.answers["--verify"] = None
        row = self.report()["commit"]
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["fix"], "git commit")
        self.answers["rev-parse"] = FileNotFoundError()
        self.assertEqual(list(self.report()), ["repository"])

    def test_other_host(self):
        """Similar hostnames receive zero GitHub calls and credentials stay private."""
        self.answers["get-url"] = (
            "https://secret@github.com.invalid/example/project.git"
        )
        rows = self.report(push=True)
        self.assertNotIn("secret", repr(rows))
        self.assertEqual(rows["push"]["status"], "error")
        self.assertFalse(any(cmd[0] == "gh" for cmd in self.commands()))

    def test_offline(self):
        """Timeout and absent gh preserve local bundles while blocking push verification."""
        self.answers["ls-remote"] = subprocess.TimeoutExpired("git", 10)
        self.answers[".login"] = FileNotFoundError()
        rows = self.report()
        self.assertIn("timed out", rows["read"]["detail"])
        self.assertEqual(rows["github"]["status"], "warning")
        self.assertFalse(any(r["status"] == "error" for r in rows.values()))
        self.assertEqual(self.report(push=True)["push"]["status"], "error")

    def test_unknown_account(self):
        """An inconclusive GitHub probe cannot justify switching or signing in."""
        for failure in (
            subprocess.TimeoutExpired("gh", 10, stderr="private stderr"),
            None,
        ):
            with self.subTest(failure=failure):
                self.answers[".login"] = failure
                rows = self.report(push=True, github_account="build-bot")
                self.assertEqual(rows["github"]["status"], "warning")
                self.assertEqual(rows["push"]["status"], "error")
                for name in ("github", "push"):
                    self.assertEqual(
                        rows[name]["fix"], "gh auth status --hostname github.com"
                    )
                    if failure:
                        self.assertIn("timed out", rows[name]["detail"])
                self.assertFalse(
                    any(".permissions.push" in cmd for cmd in self.commands())
                )

    def test_git_timeout(self):
        """Slow probes give read-only retry guidance and preserve local settings."""
        for probe, checks in (
            ("rev-parse", ["repository"]),
            ("config", ["identity"]),
            ("symbolic-ref", ["branch"]),
            ("--verify", ["commit"]),
            ("remote", ["remote", "push"]),
            ("get-url", ["remote", "push"]),
            ("--push", ["push"]),
        ):
            with (
                self.subTest(probe=probe),
                patch.dict(self.answers, {probe: subprocess.TimeoutExpired("git", 10)}),
            ):
                rows = self.report(push=True)
                for name in checks:
                    self.assertIn("timed out", rows[name]["detail"])
                    self.assertNotRegex(
                        rows[name]["fix"], r"--edit|set-url|remote add|git commit"
                    )

    def test_worker_probe_checks_scoped_transport_and_never_pushes(self):
        from vp.git_access import _worker_probe

        def metadata(path):
            return ("vp-cpu-1-2" if path == "instance/name" else "a" * 64, None)

        rows = []
        repo = Path("checkout").resolve()
        with (
            patch("vp.lifecycle.local_name", return_value="vp-cpu-1-2"),
            patch("vp.peers.root", return_value=repo),
            patch("vp.metadata.read", side_effect=metadata),
            patch.object(Path, "read_text", return_value="main"),
            patch("vp.git_sync.Sync") as sync,
            patch("vp.git_sync._transport", return_value=b"") as transport,
        ):
            sync.return_value.slug = "example/project"
            self.assertTrue(_worker_probe(repo, "example/project", "main",
                                          "example/project", True, lambda *v: rows.append(v)))
            self.assertEqual([r[1] for r in rows], ["ok", "ok", "ok"])
            self.assertEqual(transport.call_args.args[2:],
                             ("push", "--dry-run", "--no-follow-tags",
                              "--recurse-submodules=no", "HEAD:refs/heads/main"))
            transport.reset_mock()
            rows.clear()
            _worker_probe(repo, "example/project", "main", "example/other", True,
                          lambda *v: rows.append(v))
            self.assertEqual(rows[-1][1], "error")
            transport.assert_called_once_with(repo, "example/project", "ls-remote",
                                              "--refs", "refs/heads/*")

    def test_push_timeout(self):
        """A slow permission check leaves the verified account intact."""
        self.answers[".permissions.push"] = subprocess.TimeoutExpired("gh", 10)
        rows = self.report(push=True)
        self.assertEqual(rows["github"]["status"], "ok")
        self.assertEqual(rows["push"]["status"], "error")
        self.assertIn("timed out", rows["push"]["detail"])
        self.assertIn("gh api", rows["push"]["fix"])

    def test_push(self):
        """Verify the actual push destination via a read-only repository API request."""
        self.answers["--push"] = "https://github.com/example/fork.git"
        rows = self.report(push=True, github_account="BUILD-BOT")
        self.assertEqual(rows["push"]["status"], "ok")
        self.assertEqual(
            self.commands()[-1],
            (
                "gh",
                "api",
                "--hostname",
                "github.com",
                "repos/example/fork",
                "--jq",
                ".permissions.push",
            ),
        )
        self.answers[".permissions.push"] = "false"
        self.assertEqual(self.report(push=True)["push"]["status"], "error")

    def test_wrong_account(self):
        """A mismatched account cannot attest to the requested account's rights."""
        rows = self.report(push=True, github_account="other-bot")
        self.assertEqual(rows["push"]["status"], "error")
        self.assertFalse(any(".permissions.push" in cmd for cmd in self.commands()))

    def test_multiple_push_urls(self):
        """A single API result cannot establish permissions for several destinations."""
        self.answers["--push"] = self.url + "\nhttps://github.com/example/second.git"
        self.assertEqual(self.report(push=True)["push"]["status"], "error")
        self.assertFalse(any(".permissions.push" in cmd for cmd in self.commands()))

    def test_failed_status(self):
        """Failed status inspection never certifies a clean checkout."""
        self.answers["status"] = None
        rows = self.report()
        self.assertEqual(rows["worktree"]["status"], "warning")
        probe = next(cmd for cmd in self.commands() if "ls-remote" in cmd)
        self.assertIn("credential.helper=", probe)

    def test_local_origin_is_optional(self):
        """Neither zero remotes nor an unrelated remote requires GitHub for bundles."""
        for remotes in ("", "upstream", "first\\nsecond"):
            with self.subTest(remotes=remotes):
                self.answers["remote"] = remotes
                self.assertTrue(
                    all(item["status"] == "ok" for item in self.report().values())
                )
                rows = self.report(push=True)
                self.assertEqual(rows["push"]["status"], "error")
                self.assertIn("git remote add origin", rows["push"]["fix"])
                self.assertFalse(
                    any(cmd[0] == "gh" or "ls-remote" in cmd for cmd in self.commands())
                )

    def test_shallow_history(self):
        """Flag the same missing history that prevents a worker bundle."""
        self.answers["--is-shallow-repository"] = "true"
        rows = self.report()
        self.assertEqual(rows["history"]["status"], "error")
        self.assertEqual(rows["history"]["fix"], "git fetch --unshallow")

    def test_unsafe_remotes_are_neither_probed_nor_echoed(self):
        """Suppress embedded credentials, query parameters and unsupported transports."""
        for url in (
            "https://user:secret@github.com/example/project.git",
            "https://secret@github.com/example/project.git",
            "https://github.com/example/project.git?access_token=secret",
            "https://github.com/example/project.git#secret",
            "ssh://secret@github.com/example/project.git",
            "file:///home/secret/repository",
            "http://github.com/example/secret",
            "https://github.com/../secret",
        ):
            with self.subTest(url=url):
                self.run.reset_mock()
                self.answers["get-url"] = url
                rows = self.report(push=True)
                self.assertEqual(rows["remote"]["status"], "warning")
                self.assertEqual(rows["push"]["status"], "error")
                self.assertNotIn("secret", repr(rows))
                self.assertFalse(
                    any(cmd[0] == "gh" or "ls-remote" in cmd for cmd in self.commands())
                )

    def test_separate_unsafe_push_url_is_rejected(self):
        """A clean fetch URL cannot validate an unsafe push URL."""
        self.answers["--push"] = "https://secret@github.com/example/fork.git"
        rows = self.report(push=True)
        self.assertEqual(rows["read"]["status"], "ok")
        self.assertEqual(rows["push"]["status"], "error")
        self.assertNotIn("secret", repr(rows))
        self.assertFalse(
            any(".permissions.push" in command for command in self.commands())
        )

    def test_supported_github_urls(self):
        """Ordinary organization and repository names survive GitHub URL parsing."""
        for url in (
            "https://github.com/Example-Org/model_lib.v2",
            "git@github.com:Example-Org/model_lib.v2.git",
            "ssh://git@github.com/Example-Org/model_lib.v2.git",
            "ssh://git@github.com:22/Example-Org/model_lib.v2.git",
        ):
            with self.subTest(url=url):
                self.answers["get-url"] = url
                rows = self.report(push=True)
                self.assertEqual(rows["push"]["status"], "ok")
                self.assertIn("repos/Example-Org/model_lib.v2", self.commands()[-1])


@patch("vp.git_access._probe")
class GithubProjectTests(unittest.TestCase):
    def test_signed_in_owner_wins_without_scanning_other_repositories(self, probe):
        probe.side_effect = [("MyUser", ""), ("MyUser/Viper", ""), ("ssh", "")]
        self.assertEqual(github_project("viper"), "git@github.com:MyUser/Viper.git")
        self.assertIn("repos/MyUser/viper", probe.call_args_list[1].args)
        self.assertEqual(probe.call_count, 3)

    def test_exact_private_match_and_ambiguity(self, probe):
        for names in ("org/Viper\norg/viper-extra", "org/Viper\nteam/viper"):
            probe.side_effect = [
                ("me", ""),
                (None, "gh check failed"),
                (names, ""),
                ("https", ""),
            ]
            if "team" in names:
                with self.assertRaisesRegex(ValueError, "org/Viper, team/viper"):
                    github_project("viper")
            else:
                self.assertEqual(
                    github_project("viper"), "https://github.com/org/Viper.git"
                )
                self.assertIn("--paginate", probe.call_args_list[2].args)

    def test_explicit_and_local_inputs(self, probe):
        for value in (
            ".",
            "./viper",
            "~/Developer/viper",
            "/tmp/viper",
            "git@github.com:org/viper.git",
            "https://github.com/org/viper.git",
        ):
            self.assertEqual(github_project(value), value)
        probe.assert_not_called()
        probe.side_effect = [
            (None, "gh unavailable"),
            ("me", ""),
            (None, "gh check failed"),
            ("me/viper-extra", ""),
        ]
        self.assertEqual(github_project("viper"), "viper")
        self.assertEqual(github_project("viper"), "viper")
        probe.side_effect = [
            ("me", ""),
            (None, "gh check failed"),
            (None, "gh timed out"),
        ]
        with self.assertRaisesRegex(ValueError, "GitHub lookup failed"):
            github_project("viper")
