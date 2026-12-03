"""Tests for core module."""

import subprocess
from unittest.mock import Mock, call, patch

from commity.core import GitOperationError, generate_prompt, get_git_diff, get_repository_context


class TestGetGitDiff:
    """Tests for get_git_diff function."""

    @patch("commity.core.subprocess.run")
    def test_get_git_diff_success(self, mock_run):
        """Test successful git diff retrieval."""
        mock_result = Mock()
        mock_result.stdout = "diff --git a/file.py b/file.py\n+new line"
        mock_result.returncode = 0
        mock_run.return_value = mock_result

        result = get_git_diff()
        assert result == "diff --git a/file.py b/file.py\n+new line"
        mock_run.assert_called_once_with(
            ["git", "diff", "--staged"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )

    @patch("commity.core.subprocess.run")
    def test_get_git_diff_empty(self, mock_run):
        """Test git diff with no changes."""
        mock_result = Mock()
        mock_result.stdout = "  \n  "
        mock_result.returncode = 0
        mock_run.return_value = mock_result

        result = get_git_diff()
        assert result == ""

    @patch("commity.core.subprocess.run")
    def test_get_git_diff_error(self, mock_run):
        """Git command failures must not masquerade as an empty staging area."""
        mock_run.side_effect = subprocess.CalledProcessError(
            returncode=128,
            cmd=["git", "diff", "--staged"],
            stderr="fatal: not a git repository",
        )

        import pytest

        with pytest.raises(GitOperationError, match="not a git repository"):
            get_git_diff()

    @patch("commity.core.subprocess.run")
    def test_get_git_diff_unexpected_error(self, mock_run):
        """Unexpected programming errors must remain visible to the caller."""
        mock_run.side_effect = RuntimeError("Unexpected error")

        import pytest

        with pytest.raises(RuntimeError, match="Unexpected error"):
            get_git_diff()


class TestGeneratePrompt:
    """Tests for generate_prompt function."""

    def test_generate_prompt_basic(self):
        """Test basic prompt generation."""
        diff = "diff --git a/test.py b/test.py\n+print('hello')"
        prompt = generate_prompt(diff)

        assert "Git Diff:" in prompt
        assert diff in prompt
        assert "JSON object" in prompt
        assert "primary observable behavior" in prompt
        assert "single invariant, outcome, or user-facing behavior" in prompt
        assert "umbrella outcome in the subject" in prompt
        assert "tests as evidence of intended behavior" in prompt
        assert "must not exceed 60 characters" in prompt

    def test_generate_prompt_with_language(self):
        """Test prompt generation with custom language."""
        diff = "diff --git a/test.py b/test.py\n+print('hello')"
        prompt = generate_prompt(diff, language="zh")

        assert "zh" in prompt
        assert diff in prompt

    def test_generate_prompt_with_emoji(self):
        """Test prompt generation with emoji enabled."""
        diff = "diff --git a/test.py b/test.py\n+print('hello')"
        prompt = generate_prompt(diff, emoji=True)

        assert "emoji" in prompt.lower()
        assert "program will add the correct emoji" in prompt
        assert "Do not include an emoji in the JSON subject" in prompt

    def test_generate_prompt_without_emoji(self):
        """Test prompt generation without emoji."""
        diff = "diff --git a/test.py b/test.py\n+print('hello')"
        prompt = generate_prompt(diff, emoji=False)

        assert "Do not include emojis" in prompt

    def test_generate_prompt_conventional_type(self):
        """Test prompt generation with conventional commits."""
        diff = "diff --git a/test.py b/test.py\n+print('hello')"
        prompt = generate_prompt(diff, type_="conventional")

        assert "Conventional Commits" in prompt
        assert "`feat`" in prompt
        assert "`fix`" in prompt
        assert "type(scope): description" in prompt

    def test_generate_prompt_custom_max_subject_chars(self):
        """Test prompt generation with custom max subject chars."""
        diff = "diff --git a/test.py b/test.py\n+print('hello')"
        prompt = generate_prompt(diff, max_subject_chars=72)

        assert "72 characters" in prompt
        assert "within 50 characters" in prompt
        assert "JSON subject field within" not in prompt

    def test_generate_prompt_all_options(self):
        """Test prompt generation with all options."""
        diff = "diff --git a/test.py b/test.py\n+print('hello')"
        prompt = generate_prompt(
            diff,
            language="zh",
            emoji=True,
            type_="conventional",
            max_subject_chars=60,
        )

        assert "zh" in prompt
        assert "emoji" in prompt.lower()
        assert "Conventional Commits" in prompt
        assert "60 characters" in prompt
        assert diff in prompt

    def test_generate_prompt_empty_diff(self):
        """Test prompt generation with empty diff."""
        prompt = generate_prompt("", language="en", emoji=True)

        assert "Git Diff:" in prompt
        assert "commit message" in prompt
        # Should still have the full prompt structure

    def test_generate_prompt_multiline_diff(self):
        """Test prompt generation with multiline diff."""
        diff = """diff --git a/file1.py b/file1.py
index 1234567..abcdefg 100644
--- a/file1.py
+++ b/file1.py
@@ -1,5 +1,6 @@
 import os
+import sys

 def main():
-    print('old')
+    print('new')
"""
        prompt = generate_prompt(diff)

        assert diff in prompt
        assert "import sys" in prompt
        assert "print('new')" in prompt

    def test_generate_prompt_with_repository_context_and_guidance(self):
        prompt = generate_prompt(
            "diff",
            repository_context="Project: commity",
            guidance="Focus on validation",
        )

        assert "Repository Context:\nProject: commity" in prompt
        assert "Final Generation Guidance:\nFocus on validation" in prompt
        assert prompt.index("Git Diff:\ndiff") < prompt.index("Final Generation Guidance:")


class TestRepositoryContext:
    """Tests for staged-only repository context collection."""

    @patch("commity.core._run_git")
    def test_uses_only_staged_metadata(self, mock_git):
        mock_git.side_effect = [
            "M\tcommity/core.py",
            " commity/core.py | 20 +-------------------\n 1 file changed, 1 insertion(+), 19 deletions(-)",
        ]

        context = get_repository_context()

        assert context == (
            "Staged files:\nM\tcommity/core.py\n\n"
            "Change statistics:\n"
            " commity/core.py | 20 +-------------------\n"
            " 1 file changed, 1 insertion(+), 19 deletions(-)"
        )
        assert mock_git.call_args_list == [
            call(["diff", "--staged", "--name-status"]),
            call(["diff", "--staged", "--stat"]),
        ]

    @patch("commity.core._run_git")
    def test_propagates_context_error_when_git_fails(self, mock_git):
        import pytest

        mock_git.side_effect = subprocess.CalledProcessError(128, ["git"])

        with pytest.raises(subprocess.CalledProcessError):
            get_repository_context()
