import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from enum import Enum, auto
from importlib import metadata
from pathlib import Path

from pydantic import ValidationError
from rich import print
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt
from rich.rule import Rule

from commity.commit_message import (
    CommitMessageError,
    SubjectLengthError,
    parse_generated_commit,
    validate_commit_message,
)
from commity.config import LLMConfig, get_llm_config
from commity.core import (
    DEFAULT_MAX_SUBJECT_CHARS,
    ChangeGroup,
    GitOperationError,
    detect_change_groups,
    generate_prompt,
    get_git_diff,
    get_repository_context,
)
from commity.llm import BaseLLMClient, LLMGenerationError, SensitiveDataError, llm_client_factory
from commity.prompt_budget import prepare_diff
from commity.repository_tools import ReadOnlyRepositoryTools
from commity.sensitive_data import redact_sensitive_text
from commity.utils.spinner import spinner
from commity.utils.token_counter import count_tokens

MAX_SUBJECT_REWRITE_ATTEMPTS = 2


@dataclass(frozen=True)
class GitSnapshot:
    """Repository identity and staged tree used as the generation evidence."""

    root: str
    head: str | None
    head_ref: str | None
    index_tree: str


class WorkflowStatus(Enum):
    """Final state of the CLI generation and commit workflow."""

    COMPLETED = auto()
    CANCELLED = auto()
    FAILED = auto()
    REGENERATE = auto()


def _is_context_overflow(error: LLMGenerationError) -> bool:
    text = f"{error} {error.details or ''}".lower()
    markers = ("context length", "context window", "too many tokens", "token limit")
    return error.status_code in {400, 413} and any(marker in text for marker in markers)


def _confirm_sensitive_data(error: SensitiveDataError) -> bool:
    """Require explicit consent before sending a flagged request."""
    from rich.markup import escape

    print(
        Panel(
            "⚠️ Sensitive data detected. The request was not sent:\n" + escape(str(error)),
            title="Sensitive data",
            border_style="yellow",
        )
    )
    return (
        Prompt.ask(
            "Sensitive data may be sent to the LLM. Continue?",
            choices=["y", "n"],
            default="n",
        )
        == "y"
    )


def _subject_rewrite_guidance(error: SubjectLengthError) -> str:
    return (
        f"The previous generated commit message was {json.dumps(error.commit_msg)}. "
        f"It failed validation with this exact error: {json.dumps(str(error))}. "
        "Correct that validation failure. If you keep the same type and scope, the JSON subject "
        f"field must be at most {error.description_char_budget} characters. You may shorten or "
        "remove the scope to gain space. Rewrite the complete JSON response with a shorter, "
        "self-contained subject that preserves the umbrella outcome. Preserve useful body "
        "details. Do not truncate the phrase or return the previous subject unchanged."
    )


def _split_commit_message(commit_msg: str) -> list[str]:
    lines = [line.rstrip() for line in commit_msg.strip().splitlines()]
    paragraphs: list[str] = []
    block: list[str] = []

    for line in lines:
        if not line.strip():
            if block:
                paragraphs.append("\n".join(block).strip())
                block = []
            continue
        block.append(line)

    if block:
        paragraphs.append("\n".join(block).strip())

    return paragraphs or [commit_msg.strip()]


def _build_commit_command(commit_msg: str) -> list[str]:
    paragraphs = _split_commit_message(commit_msg)
    command = ["git", "commit"]
    for paragraph in paragraphs:
        command.extend(["-m", paragraph])
    return command


def _is_git_repository() -> bool:
    """Return whether the current directory belongs to a Git worktree."""
    try:
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        )
        return True
    except subprocess.CalledProcessError:
        return False


def _git_text(args: list[str], env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
        env=env,
    )
    return result.stdout.strip()


def _get_staged_tree() -> str:
    """Return the tree object representing the current Git index."""
    return _git_text(["write-tree"])


def _get_git_snapshot() -> GitSnapshot:
    """Capture repository root, HEAD identity, branch reference, and index tree."""
    root = _git_text(["rev-parse", "--show-toplevel"])
    operation_markers = (
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "REBASE_HEAD",
        "rebase-merge",
        "rebase-apply",
        "sequencer",
    )
    marker_paths = _git_text(
        [
            "rev-parse",
            *(part for marker in operation_markers for part in ("--git-path", marker)),
        ]
    ).splitlines()
    for marker, marker_path in zip(operation_markers, marker_paths, strict=True):
        if Path(marker_path).exists():
            raise GitOperationError(
                f"Commity will not create a commit while Git operation state '{marker}' "
                "is active. Complete or abort that operation first."
            )

    head_ref_result = subprocess.run(
        ["git", "symbolic-ref", "-q", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    head_ref = head_ref_result.stdout.strip() if head_ref_result.returncode == 0 else None

    head_result = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if head_result.returncode == 0:
        head = head_result.stdout.strip()
    elif head_ref is not None:
        ref_exists = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", head_ref],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
        )
        if ref_exists.returncode != 1:
            raise GitOperationError(
                "Unable to determine the current HEAD: " + head_result.stderr.strip()
            )
        head = None
    else:
        raise GitOperationError(
            "Unable to determine the current HEAD: " + head_result.stderr.strip()
        )

    return GitSnapshot(
        root=str(Path(root).resolve()),
        head=head,
        head_ref=head_ref,
        index_tree=_get_staged_tree(),
    )


def _verify_repository_snapshot(expected: GitSnapshot) -> bool:
    """Reject repository, branch, HEAD, or index changes since generation began."""
    from rich.markup import escape

    try:
        current = _get_git_snapshot()
    except (OSError, subprocess.CalledProcessError, GitOperationError) as error:
        print(
            Panel(
                "Unable to verify the repository before committing: " + escape(str(error)),
                title="Git repository verification failed",
                border_style="red",
            )
        )
        return False

    if current != expected:
        changes = []
        if current.root != expected.root:
            changes.append("repository root changed")
        if current.head_ref != expected.head_ref:
            changes.append("current branch or HEAD reference changed")
        if current.head != expected.head:
            changes.append("HEAD commit changed")
        if current.index_tree != expected.index_tree:
            changes.append("staged changes changed")
        print(
            Panel(
                "Repository state changed since the commit message was generated: "
                + ", ".join(changes)
                + ". The commit was aborted; run Commity again.",
                title="Repository changed",
                border_style="yellow",
            )
        )
        return False
    return True


def _verify_staged_tree(expected_staged_tree: str) -> bool:
    """Backward-compatible index-only verification for direct workflow callers."""
    from rich.markup import escape

    try:
        current_staged_tree = _get_staged_tree()
    except (OSError, subprocess.CalledProcessError) as error:
        print(
            Panel(
                "Unable to verify the staged changes before committing: " + escape(str(error)),
                title="Git index verification failed",
                border_style="red",
            )
        )
        return False

    if current_staged_tree != expected_staged_tree:
        print(
            Panel(
                "Staged changes have changed since the commit message was generated. "
                "The commit was aborted. Run commity again to regenerate the message.",
                title="Staged changes changed",
                border_style="yellow",
            )
        )
        return False
    return True


def _run_commit(commit_msg: str, expected_snapshot: GitSnapshot | None = None) -> bool:
    """Commit only the staged tree that was used to generate the message.

    When a snapshot is supplied, Git hooks operate on a temporary index. If a hook
    changes that index, the resulting commit is rolled back without replacing the
    user's real index; hook-created working-tree files are left untouched.
    """
    try:
        if expected_snapshot is None:
            subprocess.run(
                _build_commit_command(commit_msg),
                check=True,
                capture_output=True,
                text=True,
            )
        else:
            if not _verify_repository_snapshot(expected_snapshot):
                return False

            with tempfile.TemporaryDirectory(prefix="commity-index-") as temporary_directory:
                temporary_index = str(Path(temporary_directory) / "index")
                hook_env = os.environ.copy()
                hook_env["GIT_INDEX_FILE"] = temporary_index

                subprocess.run(
                    ["git", "read-tree", expected_snapshot.index_tree],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=hook_env,
                )
                prepared_tree = _git_text(["write-tree"], env=hook_env)
                if prepared_tree != expected_snapshot.index_tree:
                    raise GitOperationError(
                        "Temporary Git index does not match the staged snapshot"
                    )

                subprocess.run(
                    _build_commit_command(commit_msg),
                    check=True,
                    capture_output=True,
                    text=True,
                    env=hook_env,
                )

                created_head = _git_text(["rev-parse", "--verify", "HEAD^{commit}"])
                created_tree = _git_text(["rev-parse", "--verify", f"{created_head}^{{tree}}"])
                created_parents = tuple(
                    _git_text(["show", "-s", "--format=%P", created_head]).split()
                )
                expected_parents = (expected_snapshot.head,) if expected_snapshot.head else ()

                created_message = _git_text(["show", "-s", "--format=%B", created_head])
                expected_message = "\n\n".join(_split_commit_message(commit_msg)).strip()
                current_root = str(Path(_git_text(["rev-parse", "--show-toplevel"])).resolve())
                current_ref_result = subprocess.run(
                    ["git", "symbolic-ref", "-q", "HEAD"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
                current_head_ref = (
                    current_ref_result.stdout.strip()
                    if current_ref_result.returncode == 0
                    else None
                )

                mismatches = []
                if created_tree != expected_snapshot.index_tree:
                    mismatches.append("commit tree changed")
                if created_parents != expected_parents:
                    mismatches.append("commit parent changed")
                if created_message != expected_message:
                    mismatches.append("commit message was changed by a Git hook")
                if current_root != expected_snapshot.root:
                    mismatches.append("repository root changed")
                if current_head_ref != expected_snapshot.head_ref:
                    mismatches.append("branch reference changed")

                if mismatches:
                    rollback_message = (
                        "Commit snapshot verification failed: " + ", ".join(mismatches) + "."
                    )
                    if (
                        created_parents == expected_parents
                        and current_root == expected_snapshot.root
                        and current_head_ref == expected_snapshot.head_ref
                    ):
                        target_ref = expected_snapshot.head_ref or "HEAD"
                        update = (
                            [target_ref, expected_snapshot.head, created_head]
                            if expected_snapshot.head
                            else ["-d", target_ref, created_head]
                        )
                        rollback = subprocess.run(
                            ["git", "update-ref", "--no-deref", *update],
                            check=False,
                            capture_output=True,
                            text=True,
                        )
                        if rollback.returncode == 0:
                            rollback_message += (
                                " The hook-modified commit was rolled back; the original index "
                                "was preserved. Review hook changes and stage them explicitly."
                            )
                        else:
                            rollback_message += (
                                " The Git ref could not be restored. Inspect Git history manually."
                            )
                    else:
                        rollback_message += (
                            " Repository state changed during the hook/commit sequence, so "
                            "Commity did not attempt an unsafe automatic rollback. Inspect "
                            "Git history manually."
                        )
                    print(
                        Panel(
                            rollback_message,
                            title="Commit snapshot verification failed",
                            border_style="red",
                        )
                    )
                    return False

                try:
                    actual_index_tree = _get_staged_tree()
                except (OSError, subprocess.CalledProcessError):
                    actual_index_tree = None
                if actual_index_tree != expected_snapshot.index_tree:
                    print(
                        Panel(
                            "The commit matches the generated snapshot, but a Git hook changed "
                            "the real index. Those additional staged changes were not included "
                            "in this commit; inspect them before the next commit.",
                            title="Post-commit index changed",
                            border_style="yellow",
                        )
                    )

        print(
            Panel(
                "[bold green]✅ Committed successfully.[/bold green]",
                title="Success",
                border_style="green",
            )
        )
        return True
    except (OSError, subprocess.CalledProcessError, GitOperationError) as error:
        details = getattr(error, "stderr", None)
        error_details = (
            details.strip() if isinstance(details, str) and details.strip() else str(error)
        )
        error_details = redact_sensitive_text(error_details)
        error_message = f"Failed to commit: {error_details}"
        print(Panel(f"[bold red]❌ {error_message}[/bold red]", title="Error", border_style="red"))
        return False


def _run_push() -> bool:
    try:
        subprocess.run(["git", "push"], check=True, capture_output=True, text=True)
        print(
            Panel(
                "[bold green]✅ Pushed successfully.[/bold green]",
                title="Success",
                border_style="green",
            )
        )
        return True
    except (OSError, subprocess.CalledProcessError) as error:
        error_details = (
            (error.stderr or error.stdout or str(error)).strip()
            if isinstance(error, subprocess.CalledProcessError)
            else str(error)
        )
        error_details = redact_sensitive_text(error_details)
        error_message = (
            "Local commit succeeded, but push failed: "
            f"{error_details}. The commit remains local; retry with git push."
        )
        print(Panel(f"[bold red]❌ {error_message}[/bold red]", title="Error", border_style="red"))
        return False


def _edit_commit_message(commit_msg: str) -> str:
    """Open the suggested message in the user's configured editor."""
    editor = os.environ.get("GIT_EDITOR") or os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor:
        try:
            editor = subprocess.run(
                ["git", "var", "GIT_EDITOR"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except subprocess.CalledProcessError:
            editor = "vi"

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".commit-message", encoding="utf-8", delete=False
        ) as file:
            file.write(commit_msg + "\n")
            temp_path = Path(file.name)
        subprocess.run([*shlex.split(editor), str(temp_path)], check=False)
        return temp_path.read_text(encoding="utf-8").strip()
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


def _show_commit_message(commit_msg: str) -> None:
    print(Rule("[bold green] Suggested Commit Message[/bold green]"))
    print(Markdown(commit_msg))
    print(Rule(style="green"))


def _show_tool_use(tool_name: str) -> None:
    print(f"[cyan]🔍 Model is using repository tool:[/cyan] [bold]{tool_name}[/bold]")


def _positive_int(value: str) -> int:
    """Parse a strictly positive integer for bounded CLI settings."""
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _create_argument_parser() -> argparse.ArgumentParser:
    try:
        version = metadata.version("commity")
    except metadata.PackageNotFoundError:
        version = "unknown"

    parser = argparse.ArgumentParser(description="AI-powered git commit message generator")
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {version}")
    parser.add_argument("--provider", type=str, help="LLM provider")
    parser.add_argument("--base_url", type=str, help="LLM base URL")
    parser.add_argument("--model", type=str, help="LLM model name")
    parser.add_argument("--api_key", type=str, help="LLM API key")
    parser.add_argument(
        "--language",
        "--lang",
        dest="language",
        type=str,
        default="en",
        help="Language for commit message",
    )
    parser.add_argument("--temperature", type=float, help="Temperature for generation")
    parser.add_argument("--max_tokens", type=int, help="Max tokens for LLM response generation")
    parser.add_argument(
        "--context_window_tokens",
        type=int,
        help="Maximum tokens accepted by the model context window",
    )
    parser.add_argument(
        "--max_subject_chars",
        type=_positive_int,
        default=DEFAULT_MAX_SUBJECT_CHARS,
        help="Max characters for the generated commit message (subject)",
    )
    parser.add_argument("--timeout", type=int, help="Timeout in seconds")
    parser.add_argument("--max_attempts", type=int, help="Maximum LLM request attempts")
    parser.add_argument("--proxy", type=str, help="Proxy URL")
    parser.add_argument("--emoji", action="store_true", help="Include emojis")
    parser.add_argument(
        "--type",
        choices=["conventional"],
        default="conventional",
        help="Commit message format (currently Conventional Commits only)",
    )
    parser.add_argument(
        "--ollama-num-ctx",
        type=_positive_int,
        help="Optional Ollama runtime context length (num_ctx)",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Commit and push without interactive confirmation",
    )
    parser.add_argument("--show-config", action="store_true", help="Show current configuration")
    parser.add_argument(
        "--debug",
        action="store_true",
        default=None,
        help="Show prompt budgeting and diff compression diagnostics",
    )
    parser.add_argument(
        "--disable-thinking",
        "--disable_thinking",
        dest="disable_thinking",
        action="store_true",
        default=None,
        help="Disable thinking for supported BigModel GLM models",
    )
    parser.add_argument(
        "--allow_tools",
        action="store_true",
        default=None,
        help="Allow the model to inspect the repository with read-only tools",
    )
    parser.add_argument(
        "--allowed_tools",
        nargs="+",
        help="Read-only repository tools available to the model",
    )
    parser.add_argument(
        "--confirm",
        type=str,
        default="y",
        choices=["y", "n"],
        help="Confirm before committing (y/n)",
    )
    return parser


def _show_config(config: LLMConfig) -> None:
    config_dict = {key: value for key, value in config.__dict__.items() if value is not None}
    if config_dict.get("api_key"):
        config_dict["api_key"] = "***"
    safe_config = redact_sensitive_text(
        str(config_dict),
        [config.api_key, config.proxy],
    )
    print(
        Panel(
            safe_config,
            title="[bold blue]✅ Current Configuration[/bold blue]",
            border_style="blue",
        )
    )


def _confirm_combined_changes(change_groups: list[ChangeGroup], confirm: str) -> bool:
    if len(change_groups) <= 1:
        return True

    group_summary = "\n".join(
        f"- {group.name}: {', '.join(group.files)}" for group in change_groups
    )
    print(
        Panel(
            "Potentially independent staged changes were detected:\n" + group_summary,
            title="Consider splitting this commit",
            border_style="yellow",
        )
    )
    if confirm == "n":
        return True

    proceed = Prompt.ask(
        "Generate one message for all staged changes?", choices=["y", "n"], default="y"
    )
    return proceed == "y"


def _compress_diff(
    args: argparse.Namespace,
    config: LLMConfig,
    original_diff: str,
    repository_context: str,
    change_groups: list[ChangeGroup],
    repository_tools: ReadOnlyRepositoryTools | None = None,
    guidance: str = "",
    max_diff_tokens: int | None = None,
) -> str:
    base_prompt = generate_prompt(
        "",
        language=args.language,
        emoji=args.emoji,
        type_=args.type,
        max_subject_chars=args.max_subject_chars,
        repository_context=repository_context,
        guidance=guidance,
    )
    prepared = prepare_diff(
        original_diff,
        base_prompt,
        config,
        repository_context=repository_context,
        tool_definitions=repository_tools.definitions if repository_tools is not None else None,
        max_diff_tokens=max_diff_tokens,
    )
    if config.debug:
        diagnostics = {
            **prepared.diagnostics,
            "change_groups": [group.name for group in change_groups],
        }
        print(Panel(str(diagnostics), title="Debug diagnostics", border_style="blue"))
    return prepared.diff


def _generate_raw_message(
    client: BaseLLMClient,
    repository_tools: ReadOnlyRepositoryTools | None,
    prompt: str,
) -> str | None:
    with spinner("🚀 Generating commit message..."):
        if repository_tools is None:
            return client.generate(prompt)
        return client.generate_with_tools(prompt, repository_tools)


def _handle_commit_actions(
    commit_msg: str,
    confirm: str,
    max_subject_chars: int,
    auto_push: bool = False,
    expected_staged_tree: str | None = None,
    expected_snapshot: GitSnapshot | None = None,
) -> tuple[WorkflowStatus, str | None]:
    """Commit the message or return guidance when regeneration is requested."""
    _show_commit_message(commit_msg)
    failed_commit = False

    while True:
        action = "c"
        if confirm == "y":
            try:
                action = Prompt.ask(
                    "Choose an action: commit, edit, regenerate, or cancel",
                    choices=["c", "e", "r", "n"],
                    default="n",
                )
            except EOFError:
                if failed_commit:
                    return WorkflowStatus.FAILED, None
                raise

        if action == "r":
            guidance = Prompt.ask(
                "Optional guidance for regeneration", default="", show_default=False
            )
            return WorkflowStatus.REGENERATE, guidance
        if action == "e":
            edited = _edit_commit_message(commit_msg)
            try:
                commit_msg = validate_commit_message(edited, max_subject_chars)
            except CommitMessageError as error:
                print(Panel(str(error), title="Invalid edited message", border_style="yellow"))
                continue
            _show_commit_message(commit_msg)
            if confirm == "y":
                action = Prompt.ask("Commit the edited message?", choices=["c", "n"], default="n")
        if action == "n":
            print(
                Panel(
                    "[bold yellow]Commit cancelled.[/bold yellow]",
                    title="[bold yellow]Cancelled[/bold yellow]",
                    border_style="yellow",
                )
            )
            status = WorkflowStatus.FAILED if failed_commit else WorkflowStatus.CANCELLED
            return status, None
        if action == "c":
            if expected_snapshot is not None:
                if not _verify_repository_snapshot(expected_snapshot):
                    return WorkflowStatus.FAILED, None
                committed = _run_commit(commit_msg, expected_snapshot=expected_snapshot)
            else:
                if expected_staged_tree is not None and not _verify_staged_tree(
                    expected_staged_tree
                ):
                    return WorkflowStatus.FAILED, None
                committed = _run_commit(commit_msg)
            if not committed:
                failed_commit = True
                if confirm == "n":
                    return WorkflowStatus.FAILED, None
                continue
            if auto_push:
                status = WorkflowStatus.COMPLETED if _run_push() else WorkflowStatus.FAILED
                return status, None
            push_input = Prompt.ask("Do you want to push changes?", choices=["y", "n"], default="n")
            if push_input.lower() == "y" and not _run_push():
                return WorkflowStatus.FAILED, None
            return WorkflowStatus.COMPLETED, None


def _run_generation_workflow(
    args: argparse.Namespace,
    config: LLMConfig,
    client: BaseLLMClient,
    repository_tools: ReadOnlyRepositoryTools | None,
    original_diff: str,
    initial_diff: str,
    repository_context: str,
    auto_push: bool = False,
    expected_staged_tree: str | None = None,
    change_groups: list[ChangeGroup] | None = None,
    expected_snapshot: GitSnapshot | None = None,
) -> WorkflowStatus:
    diff = initial_diff
    guidance = ""
    context_retry_used = False
    subject_rewrite_attempts = 0
    rebudget_before_next_request = False
    diff_token_cap: int | None = None
    groups = change_groups or []

    while True:
        if rebudget_before_next_request:
            diff = _compress_diff(
                args,
                config,
                original_diff,
                repository_context,
                groups,
                repository_tools,
                guidance=guidance,
                max_diff_tokens=diff_token_cap,
            )
            rebudget_before_next_request = False

        prompt = generate_prompt(
            diff,
            language=args.language,
            emoji=args.emoji,
            type_=args.type,
            max_subject_chars=args.max_subject_chars,
            repository_context=repository_context,
            guidance=guidance,
        )
        try:
            raw_message = _generate_raw_message(client, repository_tools, prompt)
        except LLMGenerationError as error:
            if isinstance(error, SensitiveDataError):
                if _confirm_sensitive_data(error):
                    client.allow_sensitive_request_once()
                    continue
                return WorkflowStatus.CANCELLED
            if context_retry_used or not _is_context_overflow(error):
                raise

            diff_token_cap = max(count_tokens(diff, config.model, config.provider) // 2, 1)
            context_retry_used = True
            rebudget_before_next_request = True
            guidance += (
                "\n" if guidance else ""
            ) + "Keep the response concise because the model context is limited."
            if config.debug:
                print(
                    Panel(
                        f"Context overflow detected; retrying with at most {diff_token_cap} diff tokens.",
                        title="Debug diagnostics",
                        border_style="blue",
                    )
                )
            continue

        if not raw_message:
            raise CommitMessageError("model returned an empty response")

        try:
            commit_msg = parse_generated_commit(
                raw_message,
                max_subject_chars=args.max_subject_chars,
                emoji=args.emoji,
            )
        except CommitMessageError as error:
            if (
                isinstance(error, SubjectLengthError)
                and subject_rewrite_attempts < MAX_SUBJECT_REWRITE_ATTEMPTS
            ):
                subject_rewrite_attempts += 1
                _show_commit_message(error.commit_msg)
                print(
                    f"[yellow]Generated subject is {len(error.subject)} characters; asking the "
                    f"model to rewrite it ({subject_rewrite_attempts}/"
                    f"{MAX_SUBJECT_REWRITE_ATTEMPTS}).[/yellow]"
                )
                guidance = _subject_rewrite_guidance(error)
                rebudget_before_next_request = True
                continue
            if isinstance(error, SubjectLengthError):
                _show_commit_message(error.commit_msg)
            if args.confirm == "n":
                raise
            print(Panel(str(error), title="Invalid generated message", border_style="yellow"))
            retry = Prompt.ask("Regenerate?", choices=["r", "n"], default="r")
            if retry == "r":
                guidance = (
                    _subject_rewrite_guidance(error)
                    if isinstance(error, SubjectLengthError)
                    else str(error)
                )
                subject_rewrite_attempts = 0
                rebudget_before_next_request = True
                continue
            return WorkflowStatus.CANCELLED

        action_kwargs = {
            "confirm": args.confirm,
            "max_subject_chars": args.max_subject_chars,
        }
        if auto_push:
            action_kwargs["auto_push"] = True
        if expected_staged_tree is not None:
            action_kwargs["expected_staged_tree"] = expected_staged_tree
        if expected_snapshot is not None:
            action_kwargs["expected_snapshot"] = expected_snapshot
        action_status, regeneration_guidance = _handle_commit_actions(
            commit_msg,
            **action_kwargs,
        )
        if action_status is WorkflowStatus.REGENERATE:
            guidance = regeneration_guidance or ""
            rebudget_before_next_request = True
            continue
        return action_status


def _show_llm_error(error: LLMGenerationError) -> None:
    from rich.markup import escape

    details = []
    if error.status_code is not None:
        details.append(f"Status: {error.status_code}")
    if error.details:
        details.append(error.details.strip())
    error_message = escape("\n".join(details) or str(error))
    print(
        Panel(
            "❌ LLM request failed:\n" + error_message,
            title="Error",
            border_style="red",
        )
    )


def main() -> int:
    parser = _create_argument_parser()
    args = parser.parse_args()
    if args.yes:
        args.confirm = "n"

    try:
        if args.show_config:
            _show_config(get_llm_config(args))
            return 0

        if not _is_git_repository():
            print(
                Panel(
                    "Current directory is not inside a Git repository.",
                    title="Git repository required",
                    border_style="red",
                )
            )
            return 2

        snapshot = _get_git_snapshot()
        original_diff = get_git_diff()
        repository_context = get_repository_context() if original_diff else ""
        if not _verify_repository_snapshot(snapshot):
            return 1

        if not original_diff:
            print(
                Panel(
                    "[bold yellow]⚠️ No staged changes detected.[/bold yellow]",
                    title="Warning",
                    border_style="yellow",
                )
            )
            return 0

        config = get_llm_config(args)
        change_groups = detect_change_groups(original_diff)
        if not _confirm_combined_changes(change_groups, args.confirm):
            return 0

        repository_tools = (
            ReadOnlyRepositoryTools(config.allowed_tools, on_tool_use=_show_tool_use)
            if config.allow_tools
            else None
        )
        client = llm_client_factory(config)
        diff = _compress_diff(
            args,
            config,
            original_diff,
            repository_context,
            change_groups,
            repository_tools,
        )
        status = _run_generation_workflow(
            args,
            config,
            client,
            repository_tools,
            original_diff,
            diff,
            repository_context,
            auto_push=args.yes,
            expected_snapshot=snapshot,
            change_groups=change_groups,
        )
        return 1 if status is WorkflowStatus.FAILED else 0
    except KeyboardInterrupt:
        print(
            Panel(
                "[bold yellow]Operation interrupted by user.[/bold yellow]",
                title="Cancelled",
                border_style="yellow",
            )
        )
        return 130
    except EOFError:
        print(
            Panel(
                "[bold yellow]Operation cancelled by user.[/bold yellow]",
                title="Cancelled",
                border_style="yellow",
            )
        )
        return 0
    except LLMGenerationError as error:
        _show_llm_error(error)
        return 1
    except ValidationError as error:
        issues = [
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_input=False)
        ]
        print(
            Panel(
                "Invalid configuration:\n" + "\n".join(issues),
                title="Configuration error",
                border_style="red",
            )
        )
        return 2
    except (GitOperationError, ValueError, OSError, subprocess.CalledProcessError) as error:
        message = redact_sensitive_text(
            str(error),
            [getattr(args, "api_key", None), getattr(args, "proxy", None)],
        )
        print(Panel(message, title="Configuration or Git error", border_style="red"))
        return 1
    except Exception as error:
        from rich.markup import escape

        error_message = escape(
            redact_sensitive_text(
                str(error),
                [getattr(args, "api_key", None), getattr(args, "proxy", None)],
            )
        )
        print(Panel("❌ An error occurred: " + error_message, title="Error", border_style="red"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
