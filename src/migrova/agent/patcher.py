"""
Applies guarded code patches to the target repo on a dedicated branch.

- Refuses to start if the target clone has uncommitted changes (never stashes or resets).
- Patches are exact find-and-replace of a snippet that must exist once in the file.
- revert() restores only the files this patcher changed and returns to the base commit.
- commit() records the approved change on branch migrova/<session> and returns to base.
Nothing is pushed; the branch plus reports/pr_<session>.md is the PR artifact.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from ..config import get_settings
from ..models import CodePatch, GuardVerdict, MigrationPlan
from ..sie.guard import DualLayerGuard

ROOT = Path(__file__).resolve().parents[3]


class RepoError(Exception):
    pass


class CodePatcher:
    def __init__(self, guard: DualLayerGuard, repo_path: str | None = None, session_id: str = "default") -> None:
        self.guard = guard
        self.repo = (ROOT / (repo_path or get_settings().target_repo_path)).resolve()
        self.session_id = session_id
        self.branch = f"migrova/{session_id}"
        self.base_ref: str | None = None
        self.changed_files: list[str] = []

    def _git(self, *args: str, check: bool = True) -> str:
        r = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True)
        if check and r.returncode != 0:
            raise RepoError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
        return r.stdout.strip()

    def start(self) -> None:
        if self._git("status", "--porcelain"):
            raise RepoError(f"{self.repo} has uncommitted changes; refusing to patch")
        self.base_ref = self._git("rev-parse", "HEAD")
        self.changed_files = []

    async def apply(self, patches: list[CodePatch]) -> list[dict]:
        results = []
        for p in patches:
            target = (self.repo / p.file_path).resolve()
            entry = {"file": p.file_path, "applied": False}
            if self.repo not in target.parents:
                entry["reason"] = "path outside target repo"
            elif not target.exists():
                entry["reason"] = "file not found"
            else:
                verdict, reason = await self.guard.check_code_patch(p.patched_snippet)
                text = target.read_text(encoding="utf-8")
                if verdict == GuardVerdict.BLOCKED:
                    entry["reason"] = f"guard blocked: {reason}"
                elif not p.original_snippet or text.count(p.original_snippet) != 1:
                    entry["reason"] = (f"original_snippet found {text.count(p.original_snippet)} times "
                                       "(must be exactly once)") if p.original_snippet else "empty original_snippet"
                else:
                    target.write_text(text.replace(p.original_snippet, p.patched_snippet, 1), encoding="utf-8")
                    self.changed_files.append(p.file_path)
                    entry.update(applied=True, reason="applied")
            results.append(entry)
        return results

    def revert(self) -> None:
        for f in self.changed_files:
            self._git("checkout", "--", f)
        self.changed_files = []

    def commit(self, message: str) -> str | None:
        if not self.changed_files:
            return None
        self._git("checkout", "-B", self.branch)
        self._git("add", "--", *self.changed_files)
        self._git("-c", "user.name=Migr-Ova", "-c", "user.email=migrova@localhost", "commit", "-m", message)
        sha = self._git("rev-parse", "HEAD")
        self._git("checkout", "--detach", self.base_ref or "HEAD~1")
        self.changed_files = []
        return sha

    def diff(self) -> str:
        return self._git("diff", "--", *self.changed_files) if self.changed_files else ""

    @staticmethod
    def pr_summary(plan: MigrationPlan, gates_table: str, branch: str | None, sha: str | None,
                   migration_sql: str, deferred_sql: str) -> str:
        return (
            f"# Migr-Ova: {plan.target_table} zero-downtime migration\n\n"
            f"{plan.change_description}\n\n"
            f"## Verification (live, sandbox database)\n\n{gates_table}\n\n"
            f"## Migration SQL (phases A-D, verified)\n\n```sql\n{migration_sql}\n```\n\n"
            f"## Deferred contract step (phase E, needs separate sign-off)\n\n```sql\n{deferred_sql or '-- none'}\n```\n\n"
            f"Branch: `{branch or 'no code changes'}`  Commit: `{sha or '-'}`\n"
        )
