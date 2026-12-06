"""A linked git worktree resolves to the project of its main repo. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent / "skills" / "vault"
sys.path.insert(0, str(SKILL / "lib"))

from vaultlib import cli, core  # noqa: E402
from vaultlib import gitutil as g  # noqa: E402

ENV_KEYS = ("VAULT_ROOT", "CLAUDE_VAULT_DIR", "AGENT_VAULT_DIR", "AGENT_VAULT_HARNESS_DIR", "CLAUDE_VAULT_HARNESS_DIR",
            "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "CODEX_HOME", "HOME",
            "HERDR_ENV", "HERDR_AGENT")


def sh(cwd, *args):
    p = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise AssertionError(f"{args} failed: {p.stderr}")
    return p.stdout.strip()


class WorktreeResolveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault-wt-")).resolve()
        self.vault = self.tmp / "vault"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["HOME"] = str(self.tmp / "home")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "xdg-config")
        os.environ["XDG_DATA_HOME"] = str(self.tmp / "xdg-data")
        os.environ["XDG_CACHE_HOME"] = str(self.tmp / "cache")
        os.environ["CODEX_HOME"] = str(self.tmp / "codex-home")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "claude-config")
        os.environ["CLAUDE_VAULT_HARNESS_DIR"] = str(self.tmp / "harness-vault" / "_harness")
        os.environ["VAULT_ROOT"] = str(self.vault)
        sh(self.repo, "git", "init", "-q", "-b", "master")
        sh(self.repo, "git", "config", "user.email", "t@example.com")
        sh(self.repo, "git", "config", "user.name", "T")
        (self.repo / "README.md").write_text("# demo\n", encoding="utf-8")
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-q", "-m", "init")
        self.inner = self.repo / ".worktrees" / "x"
        self.outer = self.tmp / "repo-wt-y"
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "task/x", str(self.inner))
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "task/y", str(self.outer))

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv, cwd):
        buf = io.StringIO()
        old = os.getcwd()
        os.chdir(cwd)
        try:
            with contextlib.redirect_stdout(buf):
                try:
                    rc = cli.main(list(argv))
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else 1
        finally:
            os.chdir(old)
        self.assertEqual(rc, 0, buf.getvalue())
        return buf.getvalue()

    def resolve_json(self, cwd, *extra):
        return json.loads(self.run_cli("resolve", *extra, cwd=cwd))

    def test_main_worktree_root_from_every_checkout(self):
        for p in (self.repo, self.inner, self.outer, self.inner / "sub"):
            (self.inner / "sub").mkdir(exist_ok=True)
            self.assertEqual(g.main_worktree_root(p), self.repo, str(p))

    def test_main_worktree_root_outside_repo_is_none(self):
        self.assertIsNone(g.main_worktree_root(self.tmp))

    def test_worktrees_share_the_main_slug_and_project(self):
        main = self.resolve_json(self.repo, "--create")
        self.assertEqual(main["slug"], "repo")
        for wt in (self.inner, self.outer):
            data = self.resolve_json(wt)
            self.assertEqual(data["slug"], "repo", str(wt))
            self.assertTrue(data["initialized"], str(wt))
            self.assertEqual(data["main_root"], str(self.repo))
            self.assertEqual(data["repo_root"], str(wt))
            self.assertEqual(data["vault_dir"], main["vault_dir"])

    def test_worktree_without_main_project_gets_main_basename_slug(self):
        for wt in (self.inner, self.outer):
            data = self.resolve_json(wt)
            self.assertEqual(data["slug"], "repo", str(wt))
            self.assertFalse(data["initialized"])

    def test_create_from_worktree_registers_main_root_only(self):
        self.resolve_json(self.outer, "--create")
        meta = core.read_meta(self.vault / "repo")
        self.assertEqual(meta["paths"], [str(self.repo)])

    def test_commit_does_not_register_worktree_path(self):
        self.resolve_json(self.repo, "--create")
        self.run_cli("commit", "-m", "sync", cwd=self.outer)
        self.run_cli("commit", "-m", "sync", cwd=self.inner)
        self.assertEqual(core.read_meta(self.vault / "repo")["paths"], [str(self.repo)])

    def test_head_and_branch_come_from_the_worktree(self):
        (self.outer / "new.txt").write_text("x\n", encoding="utf-8")
        sh(self.outer, "git", "add", "-A")
        sh(self.outer, "git", "commit", "-q", "-m", "wt")
        data = self.resolve_json(self.outer)
        self.assertEqual(data["branch"], "task/y")
        self.assertEqual(data["target_sha"], sh(self.repo, "git", "rev-parse", "master"))
        self.assertFalse(data["head_matches_target"])
        self.assertEqual(data["code_root"], None)

    def test_repo_local_config_in_main_only_applies_in_worktree(self):
        custom = self.tmp / "custom-vault"
        (self.repo / ".agent-vault.local.json").write_text(json.dumps({"vault_dir": str(custom / "{project}")}),
                                                           encoding="utf-8")
        for wt in (self.inner, self.outer):
            data = self.resolve_json(wt)
            self.assertEqual(data["vault_root"], str(custom), str(wt))
            self.assertTrue(data["dir_source"].endswith(".agent-vault.local.json"), data["dir_source"])

    def test_worktree_config_wins_over_main(self):
        main_vault, wt_vault = self.tmp / "main-vault", self.tmp / "wt-vault"
        (self.repo / ".agent-vault.local.json").write_text(json.dumps({"vault_dir": str(main_vault / "{project}")}),
                                                           encoding="utf-8")
        (self.outer / ".agent-vault.local.json").write_text(json.dumps({"vault_dir": str(wt_vault / "{project}")}),
                                                            encoding="utf-8")
        self.assertEqual(self.resolve_json(self.outer)["vault_root"], str(wt_vault))
        self.assertEqual(self.resolve_json(self.inner)["vault_root"], str(main_vault))

    def test_create_with_save_local_from_worktree_writes_config_in_main_only(self):
        target = self.tmp / "v" / "{project}"
        for wt in (self.outer, self.inner):
            (self.repo / ".agent-vault.local.json").unlink(missing_ok=True)
            data = self.resolve_json(wt, "--create", "--vault-dir", str(target), "--save", "local")
            saved = self.repo / ".agent-vault.local.json"
            self.assertEqual(data["saved_setting"], str(saved), str(wt))
            self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["vault_dir"], str(target), str(wt))
            self.assertFalse((wt / ".agent-vault.local.json").exists(), str(wt))
            self.assertEqual(self.resolve_json(self.repo)["vault_root"], str(self.tmp / "v"), str(wt))
            self.assertEqual(self.resolve_json(wt)["vault_root"], str(self.tmp / "v"), str(wt))

    def test_relative_vault_dir_in_main_config_resolves_against_main_root(self):
        (self.repo / ".agent-vault.local.json").write_text(json.dumps({"vault_dir": "vault-rel/{project}"}),
                                                           encoding="utf-8")
        for wt in (self.outer, self.inner):
            self.assertEqual(self.resolve_json(wt)["vault_root"], str(self.repo / "vault-rel"), str(wt))
        self.assertEqual(self.resolve_json(self.repo)["vault_root"], str(self.repo / "vault-rel"))

    def test_claude_settings_in_main_apply_in_worktree(self):
        custom = self.tmp / "settings-vault"
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "settings.local.json").write_text(
            json.dumps({"env": {"CLAUDE_VAULT_DIR": str(custom / "{project}")}}), encoding="utf-8")
        data = self.resolve_json(self.outer)
        self.assertEqual(data["vault_root"], str(custom))

    def test_plain_repo_is_unchanged(self):
        data = self.resolve_json(self.repo, "--create")
        self.assertEqual(data["slug"], "repo")
        self.assertEqual(data["repo_root"], data["main_root"])
        self.assertEqual(core.read_meta(self.vault / "repo")["paths"], [str(self.repo)])
        self.assertEqual(self.resolve_json(self.repo)["slug"], "repo")

    def test_status_names_the_main_checkout_for_a_worktree(self):
        self.resolve_json(self.repo, "--create")
        self.assertIn(f"Main:     {self.repo}", self.run_cli("status", cwd=self.outer))
        self.assertNotIn("Main:", self.run_cli("status", cwd=self.repo))

    def make_submodule(self):
        src = self.tmp / "subsrc"
        src.mkdir()
        sh(src, "git", "init", "-q", "-b", "master")
        sh(src, "git", "config", "user.email", "t@example.com")
        sh(src, "git", "config", "user.name", "T")
        (src / "s.txt").write_text("s\n", encoding="utf-8")
        sh(src, "git", "add", "-A")
        sh(src, "git", "commit", "-q", "-m", "init")
        sh(self.repo, "git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(src), "sub")
        return self.repo / "sub"

    def test_submodule_resolves_to_itself_not_to_its_git_dir(self):
        sub = self.make_submodule()
        self.assertTrue((sub / ".git").is_file())
        self.assertEqual(g.main_worktree_root(sub), sub)
        data = self.resolve_json(sub, "--create")
        self.assertEqual(data["main_root"], str(sub))
        self.assertEqual(data["repo_root"], str(sub))
        paths = core.read_meta(self.vault / data["slug"])["paths"]
        self.assertEqual(paths, [str(sub)])
        self.assertFalse([p for p in paths if "/.git/" in p or p.endswith("/.git")])

    def test_separate_git_dir_repo_resolves_to_its_toplevel(self):
        work = self.tmp / "sepwork"
        gitdir = self.tmp / "sepgit"
        sh(self.tmp, "git", "init", "-q", "-b", "master", "--separate-git-dir", str(gitdir), str(work))
        self.assertEqual(g.main_worktree_root(work), work)


if __name__ == "__main__":
    unittest.main()
