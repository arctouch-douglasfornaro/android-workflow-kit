from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import hosts, watch

COMPANY = "scm.example.test"


def shell(*answers: tuple[str, int, str]):
    """A `gh` whose `auth token --hostname X` succeeds only for the hosts given."""
    logged = {host: (code, out) for host, code, out in answers}

    def gh(args, env=None, **_kwargs):
        code, out = logged.get(args[3], (1, "")) if args[:2] == ["auth", "token"] else (1, "")
        return subprocess.CompletedProcess(args, code, out, "")

    return mock.patch.object(watch, "_gh", side_effect=gh)


def answering(status: int, headers: dict[str, str] | None = None):
    return mock.patch.object(hosts, "request", return_value=(status, headers or {}, b""))


class HostsTests(unittest.TestCase):
    def setUp(self) -> None:
        hosts._SEEN.clear()
        self.addCleanup(hosts._SEEN.clear)

    def test_every_form_of_a_remote_reads_as_host_and_repository(self) -> None:
        for url in (f"git@{COMPANY}:team/app.git", f"ssh://git@{COMPANY}/team/app.git", f"ssh://git@{COMPANY}:2222/team/app",
                    f"https://{COMPANY}/team/app.git/", f"https://user@{COMPANY}:8443/team/app", f"org-123@{COMPANY}:team/app.git",
                    f"{COMPANY}:team/app.git", f"git@{COMPANY.upper()}:team/app.git"):
            with self.subTest(url):
                self.assertEqual(hosts.parse(url), (COMPANY, "team/app"))
        for folder in ("/srv/app.git", "../app.git", "", "file:///srv/app.git"):
            with self.subTest(folder):
                self.assertIsNone(hosts.parse(folder))

    def test_an_ssh_alias_reads_as_the_host_it_stands_for(self) -> None:
        with shell(), mock.patch.object(hosts, "_ssh_host", side_effect=lambda name: {"work": COMPANY, "gh": "ssh.github.com",
                                                                                      "box": "10.0.0.7"}.get(name, name)):
            self.assertEqual(hosts.web_host("git@work:team/app.git"), COMPANY)
            self.assertEqual(hosts.web_host("git@gh:team/app.git"), "github.com")
            self.assertEqual(hosts.web_host("git@box:team/app.git"), "box")
            self.assertEqual(hosts.web_host("git@github-work:team/app.git"), "github.com")  # only `insteadOf` knows it
            self.assertEqual(hosts.web_host("git@ssh.github.com:team/app.git"), "github.com")

    def test_a_login_is_the_evidence_whatever_the_host_is_called(self) -> None:
        with shell((COMPANY, 0, "token\n")), mock.patch.object(hosts, "request", side_effect=AssertionError("asked")):
            self.assertEqual((hosts.forge(COMPANY)["kind"], hosts.missing(COMPANY)), ("github", None))

    def test_without_a_login_the_api_answer_decides(self) -> None:
        cases = ((200, {"x-github-enterprise-version": "3.19.1"}, "github", "gh auth login --hostname"),
                 (401, {"x-github-request-id": "a"}, "github", "gh auth login --hostname"),
                 (404, {}, "other", "no PR can be opened there"),
                 (200, {"server": "forge"}, "other", "no PR can be opened there"),
                 (302, {"location": "https://sso.example.test"}, "unknown", "HTTP 302"),
                 (503, {}, "unknown", "HTTP 503"))
        for status, headers, kind, says in cases:
            hosts._SEEN.clear()
            with self.subTest(status=status, kind=kind), shell(), answering(status, headers), \
                    mock.patch("android_workflow.toolenv.find_gh", return_value="gh"):
                self.assertEqual(hosts.forge(COMPANY)["kind"], kind)
                self.assertIn(says, hosts.missing(COMPANY))

    def test_a_token_variable_alone_never_makes_a_host_github(self) -> None:
        def gh(args, env=None, **_kwargs):  # `gh` answers the variable for any host that is not github.com
            token = {**os.environ, **(env or {})}.get("GH_ENTERPRISE_TOKEN", "")
            return subprocess.CompletedProcess(args, 0 if token else 1, token, "")

        with mock.patch.dict(os.environ, {"GH_ENTERPRISE_TOKEN": "t"}), mock.patch.object(watch, "_gh", side_effect=gh):
            with answering(404):
                self.assertEqual(hosts.forge(COMPANY)["kind"], "other")
            hosts._SEEN.clear()
            with answering(401, {"x-github-request-id": "a"}):
                self.assertIsNone(hosts.missing(COMPANY))

    def test_a_name_with_github_in_it_is_no_evidence(self) -> None:
        with shell(), answering(404):
            self.assertEqual(hosts.forge("github.example.test")["kind"], "other")

    def test_no_answer_and_no_gh_are_named(self) -> None:
        with shell(), mock.patch.object(hosts, "request", side_effect=ValueError("could not resolve")), \
                mock.patch("android_workflow.toolenv.find_gh", return_value="gh"):
            self.assertIn("VPN", hosts.missing(COMPANY))
        with shell(), answering(200, {"x-github-request-id": "a"}), \
                mock.patch("android_workflow.toolenv.find_gh", return_value=None):
            hosts._SEEN.clear()
            self.assertIn("not installed", hosts.missing(COMPANY))

    def test_github_com_is_never_asked(self) -> None:
        with mock.patch.object(watch, "_gh", side_effect=AssertionError("asked")), \
                mock.patch.object(hosts, "request", side_effect=AssertionError("asked")):
            self.assertIsNone(hosts.missing("github.com"))
            self.assertEqual(hosts.web_host("git@github.com:o/r.git"), "github.com")

    def test_a_request_keeps_the_token_off_the_command_line_and_follows_no_redirect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            curl = Path(tmp) / "curl"
            curl.write_text(f"#!/bin/sh\necho \"$@\" > {tmp}/args\ncat > {tmp}/stdin\n"
                            "while [ $# -gt 0 ]; do case $1 in -D) head=$2;; -o) body=$2;; esac; shift; done\n"
                            "printf 'HTTP/1.1 302 Found\\r\\nLocation: https://x.example.test/a\\r\\n\\r\\n' > \"$head\"\n"
                            "printf hi > \"$body\"; printf 302\n", encoding="utf-8")
            curl.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": f"{tmp}:/usr/bin:/bin"}):
                answer = hosts.request(f"https://{COMPANY}/a", "s3cret")
            args, stdin = (Path(tmp) / "args").read_text(), (Path(tmp) / "stdin").read_text()
        self.assertEqual(answer, (302, {"location": "https://x.example.test/a"}, b"hi"))
        self.assertNotIn("s3cret", args)
        self.assertNotIn(" -L", args)
        self.assertIn("s3cret", stdin)


class LoginTests(unittest.TestCase):
    """`github_env` on a repository of a company host."""

    def env(self, host: str, accounts: str, environ: dict[str, str] | None = None) -> tuple[dict[str, str], list]:
        calls = []

        def gh(args, env=None, **_kwargs):
            calls.append((args, env))
            if args[:2] == ["auth", "status"]:
                return subprocess.CompletedProcess(args, 0, accounts, "")
            if args[:2] == ["auth", "token"]:
                return subprocess.CompletedProcess(args, 0, "t\n", "")
            seen = bool(env) and any(name.endswith("_TOKEN") for name in env)
            return subprocess.CompletedProcess(args, 0 if seen else 1, "", "HTTP 404")

        clean = {key: value for key, value in os.environ.items() if not key.startswith(("GH_", "GITHUB_"))}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(watch, "_remote", return_value=(host, "team/app")), \
                mock.patch.object(watch, "cache_dir", return_value=Path(tmp)), \
                mock.patch.object(watch, "_gh", side_effect=gh), \
                mock.patch.dict(os.environ, {**clean, **(environ or {})}, clear=True):
            return watch.github_env(Path(tmp)), calls

    def test_the_token_of_the_company_host_goes_in_its_own_variable(self) -> None:
        env, calls = self.env(COMPANY, "account dev (keyring)\n")
        self.assertEqual(env, {"GH_HOST": COMPANY, "GH_ENTERPRISE_TOKEN": "t"})
        self.assertTrue(all((env or {}).get("GH_HOST") == COMPANY for args, env in calls if args[0] == "api"))

    def test_a_github_com_token_in_the_environment_is_not_the_companys(self) -> None:
        env, _ = self.env(COMPANY, "account dev (keyring)\n", {"GH_TOKEN": "public"})
        self.assertEqual(env["GH_ENTERPRISE_TOKEN"], "t")
        env, calls = self.env(COMPANY, "", {"GH_ENTERPRISE_TOKEN": "given"})
        self.assertEqual((env, calls), ({"GH_HOST": COMPANY}, []))

    def test_github_com_keeps_its_login(self) -> None:
        env, _ = self.env("github.com", "account dev (keyring)\n")
        self.assertEqual(env, {"GH_TOKEN": "t"})
        self.assertEqual(self.env("github.com", "", {"GH_TOKEN": "given"}), ({}, []))
        env, _ = self.env("github.com", "account dev (keyring)\n", {"GH_HOST": COMPANY})
        self.assertEqual(env, {"GH_HOST": "github.com", "GH_TOKEN": "t"})

    def test_the_error_names_the_login_of_that_host(self) -> None:
        with self.assertRaisesRegex(ValueError, f"gh auth login --hostname {COMPANY}`"):
            self.env(COMPANY, "")


if __name__ == "__main__":
    unittest.main()
