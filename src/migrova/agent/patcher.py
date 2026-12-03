"""
Safe git branch creator, code patcher, and test runner.

Creates a dedicated git branch, applies code patches to ORM models/views,
and runs the target repo's test suite to verify everything still passes.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

from rich.console import Console

from ..config import get_settings
from ..models import CodePatch, GuardVerdict, MigrationPlan
from ..sie.guard import DualLayerGuard

console = Console()


class RepoError(Exception):
    """Raised when a git or file operation fails."""
    pass


class CodePatcher:
    """
    Applies code patches to the target repository in a safe git branch.

    Every patch is validated by the guardrail before writing.
    """

    def __init__(
        self,
        guard: DualLayerGuard,
        repo_path: str | None = None,
        session_id: str = "default",
    ) -> None:
        self.guard = guard
        self.repo_path = Path(repo_path or get_settings().target_repo_path)
        self.session_id = session_id

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        """Run a git command in the target repo."""
        result = subprocess.run(
            ["git", *args],
            cwd=str(self.repo_path),
            capture_output=True,
            text=True,
        )
        if check and result.returncode != 0:
            raise RepoError(
                f"git {' '.join(args)} failed: {result.stderr[:500]}"
            )
        return result

    def create_branch(self, branch_name: str) -> str:
        """Create a new git branch from HEAD. Returns branch name."""
        # Ensure we're on a clean state (don't clobber existing work)
        status = self._git("status", "--porcelain", check=False)
        if status.stdout.strip():
            console.print("[yellow]Working directory has uncommitted changes — stashing before branch creation[/]")
            self._git("stash", "push", "-m", "Migr-Ova-pre-branch-stash")

        # Create branch
        try:
            self._git("checkout", "-b", branch_name)
        except RepoError:
            # Branch might already exist
            self._git("checkout", branch_name, check=False)
            self._git("reset", "--hard", "HEAD", check=False)

        console.print(f"[green]Created branch:[/] {branch_name}")
        return branch_name

    async def apply_patches(
        self,
        patches: list[CodePatch],
        dry_run: bool = False,
    ) -> list[tuple[CodePatch, bool, str]]:
        """
        Apply a list of code patches.

        Returns list of (patch, success, reason) tuples.
        Each patch is validated by the guardrail before writing.
        """
        results = []
        for patch in patches:
            # Guard check on the patch content
            verdict, reason = await self.guard.check_code_patch(patch.patched_snippet)
            if verdict == GuardVerdict.BLOCKED:
                results.append((patch, False, f"Guardrail blocked: {reason}"))
                continue

            if dry_run:
                results.append((patch, True, "dry_run — not applied"))
                continue

            # Find the file
            target_path = self.repo_path / patch.file_path
            if not target_path.exists():
                results.append((patch, False, f"File not found: {patch.file_path}"))
                continue

            # Read current content
            try:
                current_content = target_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                results.append((patch, False, f"Could not read file: {exc}"))
                continue

            # Apply patch (find-and-replace original with patched snippet)
            if patch.original_snippet and patch.original_snippet in current_content:
                new_content = current_content.replace(
                    patch.original_snippet,
                    patch.patched_snippet,
                    1,  # Replace only first occurrence
                )
                try:
                    target_path.write_text(new_content, encoding="utf-8")
                    results.append((patch, True, f"Applied patch to {patch.file_path}"))
                    console.print(f"[green]✓ Patched:[/] {patch.file_path}")
                except OSError as exc:
                    results.append((patch, False, f"Write failed: {exc}"))
            elif not patch.original_snippet:
                # Append mode
                try:
                    with open(target_path, "a", encoding="utf-8") as f:
                        f.write("\n\n# Migr-Ova patch\n" + patch.patched_snippet)
                    results.append((patch, True, f"Appended patch to {patch.file_path}"))
                except OSError as exc:
                    results.append((patch, False, f"Append failed: {exc}"))
            else:
                results.append((
                    patch, False,
                    f"Original snippet not found in {patch.file_path}"
                ))

        return results

    def commit_changes(self, message: str) -> str:
        """Stage and commit all changes in the working directory."""
        self._git("add", "-A")
        result = self._git("commit", "-m", message, check=False)
        if result.returncode != 0 and "nothing to commit" in result.stdout:
            return "nothing_to_commit"
        if result.returncode != 0:
            raise RepoError(f"Commit failed: {result.stderr[:300]}")
        # Return commit SHA
        sha = self._git("rev-parse", "HEAD").stdout.strip()
        return sha

    def run_tests(
        self,
        test_command: list[str] | None = None,
        timeout: int = 300,
    ) -> tuple[bool, str]:
        """Run the repository test suite and return (passed, output)."""
        cmd = test_command or ["python", "-m", "pytest", "--tb=short", "-q", "--no-header", "-x"]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(self.repo_path),
            )
            passed = result.returncode == 0
            output = (result.stdout + result.stderr)[-3000:]
            return passed, output
        except subprocess.TimeoutExpired:
            return False, f"Tests timed out after {timeout}s"
        except FileNotFoundError:
            return False, f"Test runner not found: {cmd[0]}"

    def build_pr_summary(
        self,
        plan: MigrationPlan,
        verification_summary: str,
        branch_name: str,
    ) -> str:
        """Generate a PR description summarizing the migration and verification."""
        return f"""## Migr-Ova: Zero-Downtime Migration

**Change:** {plan.change_description}

**Target:** `{plan.target_table}` table, columns: `{', '.join(plan.target_columns)}`

**Phases:**
{chr(10).join(f'- {p.value}' for p in plan.phases)}

**Verification Results:**
{verification_summary}

**Branch:** `{branch_name}`

**Session ID:** `{self.session_id}`

---
*Generated by Migr-Ova — Autonomous Zero-Downtime Migration Agent*
"""
