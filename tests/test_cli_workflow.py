"""Tests for interactive CLI state transitions and Git safety."""

import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

import commity.cli as cli
import commity.prompt_budget as prompt_budget
from commity.cli import (
    WorkflowStatus,
    _compress_diff,
    _confirm_combined_changes,
    _confirm_sensitive_data,
    _create_argument_parser,
    _handle_commit_actions,
    _run_generation_workflow,
    _run_push,
    _show_config,
)
from commity.core import ChangeGroup
from commity.llm import LLMGenerationError, SensitiveDataError
from commity.utils.token_counter import TOKEN_SAFETY_MARGIN, count_tokens


def _config(**overrides):
    values = {
        "context_window_tokens": 32768,
        "debug": False,
        "max_tokens": 500,
        "model": "test-model",
        "provider": "ollama",
        "allow_tools": False,
        "allowed_tools": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _mock_main_environment(mocker, config=None, argv=None):
    client = mocker.Mock()
    client.generate.return_value = '{"type":"fix"}'
    mocker.patch("sys.argv", argv or ["commity", "-y"])
    mocker.patch.object(cli, "get_llm_config", return_value=config or _config())
    mocker.patch.object(cli, "llm_client_factory", return_value=client)
    mocker.patch.object(cli, "get_git_diff", return_value="diff")
    mocker.patch.object(cli, "_get_staged_tree", return_value="index-tree")
    mocker.patch.object(
        cli,
        "_get_git_snapshot",
        return_value=cli.GitSnapshot(
            root=str(Path.cwd()),
            head="head",
            head_ref="refs/heads/main",
            index_tree="index-tree",
        ),
    )
    mocker.patch.object(cli, "_verify_repository_snapshot", return_value=True)
    mocker.patch.object(cli, "_verify_staged_tree", return_value=True)
    mocker.patch.object(cli, "detect_change_groups", return_value=[])
    mocker.patch.object(cli, "get_repository_context", return_value="")
    mocker.patch.object(cli, "_compress_diff", return_value="diff")
    mocker.patch.object(cli, "parse_generated_commit", return_value="fix: test change")
    mocker.patch.object(cli, "spinner", side_effect=lambda _text: nullcontext())
    return client


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout.strip()


def test_subject_limit_defaults_to_60_and_accepts_override():
    parser = _create_argument_parser()

    assert parser.parse_args([]).max_subject_chars == 60
    assert parser.parse_args(["--max_subject_chars", "72"]).max_subject_chars == 72
    assert parser.parse_args(["-y"]).yes is True
    assert parser.parse_args(["--disable-thinking"]).disable_thinking is True
    assert parser.parse_args(["--disable_thinking"]).disable_thinking is True
    assert parser.parse_args(["--ollama-num-ctx", "16384"]).ollama_num_ctx == 16384
    with pytest.raises(SystemExit):
        parser.parse_args(["--max_subject_chars", "0"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--type", "angular"])


def test_yes_commits_and_pushes_without_prompts(mocker):
    client = _mock_main_environment(mocker)
    commit = mocker.patch.object(cli, "_run_commit", return_value=True)
    push = mocker.patch.object(cli, "_run_push", return_value=True)
    prompt = mocker.patch.object(cli.Prompt, "ask")

    assert cli.main() == 0

    commit.assert_called_once_with("fix: test change", expected_snapshot=mocker.ANY)
    push.assert_called_once_with()
    prompt.assert_not_called()
    client.generate.assert_called_once()


@pytest.mark.parametrize("next_input", ["n", EOFError()])
def test_commit_failure_returns_nonzero_and_keeps_generated_message(mocker, next_input):
    client = _mock_main_environment(mocker, argv=["commity"])
    commit = mocker.patch.object(cli, "_run_commit", return_value=False)
    mocker.patch.object(cli.Prompt, "ask", side_effect=["c", next_input])

    assert cli.main() == 1

    client.generate.assert_called_once()
    client.generate_with_tools.assert_not_called()
    commit.assert_called_once_with("fix: test change", expected_snapshot=mocker.ANY)


def test_model_request_failure_returns_nonzero(mocker):
    client = _mock_main_environment(mocker)
    client.generate.side_effect = LLMGenerationError("model unavailable")
    mocker.patch.object(cli, "_show_llm_error")

    assert cli.main() == 1


def test_push_failure_returns_nonzero_after_local_commit(mocker):
    _mock_main_environment(mocker)
    mocker.patch.object(cli, "_run_commit", return_value=True)
    mocker.patch.object(cli, "_run_push", return_value=False)

    assert cli.main() == 1


def test_non_git_directory_is_not_reported_as_empty_staging_area(mocker, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    mocker.patch("sys.argv", ["commity"])
    mocker.patch.object(cli, "get_llm_config", return_value=_config())
    output = mocker.patch.object(cli, "print")
    client_factory = mocker.patch.object(cli, "llm_client_factory")

    assert cli.main() == 2

    assert "not inside a Git repository" in output.call_args.args[0].renderable
    client_factory.assert_not_called()


def test_enabled_tools_are_filtered_and_passed_to_client(mocker):
    config = _config(provider="openai", allow_tools=True, allowed_tools=["read_file"])
    client = mocker.Mock()
    client.generate_with_tools.return_value = '{"type":"fix"}'
    repository_tools = mocker.Mock()
    repository_tools.definitions = [{"type": "function", "function": {"name": "read_file"}}]

    mocker.patch("sys.argv", ["commity"])
    mocker.patch.object(cli, "get_llm_config", return_value=config)
    mocker.patch.object(cli, "llm_client_factory", return_value=client)
    mocker.patch.object(cli, "get_git_diff", return_value="diff")
    mocker.patch.object(
        cli,
        "_get_git_snapshot",
        return_value=cli.GitSnapshot(
            root=str(Path.cwd()),
            head="head",
            head_ref="refs/heads/main",
            index_tree="index-tree",
        ),
    )
    mocker.patch.object(cli, "_verify_repository_snapshot", return_value=True)
    mocker.patch.object(cli, "_get_staged_tree", return_value="index-tree")
    mocker.patch.object(cli, "detect_change_groups", return_value=[])
    mocker.patch.object(cli, "get_repository_context", return_value="")
    mocker.patch.object(cli, "_compress_diff", return_value="diff")
    mocker.patch.object(cli, "parse_generated_commit", return_value="fix: inspect context")
    mocker.patch.object(cli, "spinner", side_effect=lambda _text: nullcontext())
    tools_class = mocker.patch.object(cli, "ReadOnlyRepositoryTools", return_value=repository_tools)
    mocker.patch.object(cli, "_run_commit", return_value=False)
    mocker.patch.object(cli.Prompt, "ask", side_effect=["c", "n"])

    assert cli.main() == 1

    tools_class.assert_called_once_with(["read_file"], on_tool_use=mocker.ANY)
    client.generate_with_tools.assert_called_once_with(mocker.ANY, repository_tools)
    client.generate.assert_not_called()


def test_combined_changes_respect_confirmation_mode(mocker):
    groups = [
        ChangeGroup(name="code", files=("commity/cli.py",)),
        ChangeGroup(name="docs", files=("README.md",)),
    ]
    prompt = mocker.patch.object(cli.Prompt, "ask", return_value="n")
    mocker.patch.object(cli, "print")

    assert _confirm_combined_changes(groups, confirm="n") is True
    prompt.assert_not_called()

    assert _confirm_combined_changes(groups, confirm="y") is False
    prompt.assert_called_once()


def test_compress_diff_uses_available_context_budget_and_guidance(mocker):
    args = SimpleNamespace(
        language="en",
        emoji=False,
        type="conventional",
        max_subject_chars=50,
    )
    config = _config(context_window_tokens=1000, max_tokens=100)
    prompt = mocker.patch.object(cli, "generate_prompt", return_value="base prompt")
    token_count = mocker.patch.object(prompt_budget, "count_tokens", return_value=100)
    compress = mocker.patch.object(
        prompt_budget,
        "summary_and_tokens_checker",
        return_value="compressed diff",
    )

    result = _compress_diff(
        args,
        config,
        "original diff",
        "repository",
        [],
        guidance="Focus on the changed API",
    )

    expected_budget = 1000 - 100 - 100 - TOKEN_SAFETY_MARGIN
    assert result == "compressed diff"
    prompt.assert_called_once_with(
        "",
        language="en",
        emoji=False,
        type_="conventional",
        max_subject_chars=50,
        repository_context="repository",
        guidance="Focus on the changed API",
    )
    token_count.assert_called_once_with("base prompt", "test-model", "ollama")
    compress.assert_called_once_with(
        "original diff",
        max_output_tokens=expected_budget,
        model_name="test-model",
        provider="ollama",
    )


def test_generation_workflow_rebudgets_after_context_overflow(mocker):
    args = SimpleNamespace(
        language="en",
        emoji=False,
        type="conventional",
        max_subject_chars=50,
        confirm="n",
    )
    config = _config()
    client = mocker.Mock()
    overflow = LLMGenerationError(
        "request failed",
        status_code=400,
        details="maximum context length exceeded",
    )
    generate = mocker.patch.object(
        cli,
        "_generate_raw_message",
        side_effect=[overflow, '{"type":"fix"}'],
    )
    mocker.patch.object(
        cli,
        "generate_prompt",
        side_effect=lambda diff, **kwargs: f"{diff}|{kwargs['guidance']}",
    )
    mocker.patch.object(cli, "count_tokens", return_value=500)
    compress = mocker.patch.object(cli, "_compress_diff", return_value="smaller diff")
    mocker.patch.object(cli, "parse_generated_commit", return_value="fix: handle overflow")
    actions = mocker.patch.object(
        cli, "_handle_commit_actions", return_value=(WorkflowStatus.COMPLETED, None)
    )

    result = _run_generation_workflow(
        args,
        config,
        client,
        None,
        "original diff",
        "initial diff",
        "repository",
    )

    assert result is WorkflowStatus.COMPLETED
    assert [call.args[2] for call in generate.call_args_list] == [
        "initial diff|",
        "smaller diff|Keep the response concise because the model context is limited.",
    ]
    compress.assert_called_once_with(
        args,
        config,
        "original diff",
        "repository",
        [],
        None,
        guidance="Keep the response concise because the model context is limited.",
        max_diff_tokens=250,
    )
    actions.assert_called_once_with(
        "fix: handle overflow",
        confirm="n",
        max_subject_chars=50,
    )


def test_sensitive_data_confirmation_retries_once_after_explicit_consent(mocker):
    args = SimpleNamespace(
        language="en",
        emoji=False,
        type="conventional",
        max_subject_chars=50,
        confirm="n",
    )
    config = _config()
    client = mocker.Mock()
    generate = mocker.patch.object(
        cli,
        "_generate_raw_message",
        side_effect=[SensitiveDataError("Sensitive data detected"), '{"type":"fix"}'],
    )
    mocker.patch.object(cli, "_confirm_sensitive_data", return_value=True)
    mocker.patch.object(cli, "parse_generated_commit", return_value="fix: send after consent")
    mocker.patch.object(
        cli, "_handle_commit_actions", return_value=(WorkflowStatus.COMPLETED, None)
    )

    result = _run_generation_workflow(
        args,
        config,
        client,
        None,
        "original diff",
        "initial diff",
        "repository",
    )

    assert result is WorkflowStatus.COMPLETED
    assert generate.call_count == 2
    client.allow_sensitive_request_once.assert_called_once_with()


def test_sensitive_data_confirmation_defaults_to_no(mocker):
    error = SensitiveDataError("Sensitive data detected")
    output = mocker.patch.object(cli, "print")
    prompt = mocker.patch.object(cli.Prompt, "ask", return_value="n")

    assert _confirm_sensitive_data(error) is False
    assert "The request was not sent" in str(output.call_args.args[0].renderable)
    prompt.assert_called_once_with(
        "Sensitive data may be sent to the LLM. Continue?", choices=["y", "n"], default="n"
    )


def test_generation_workflow_rebudgets_after_subject_rewrite(mocker):
    args = SimpleNamespace(
        language="en",
        emoji=False,
        type="conventional",
        max_subject_chars=40,
        confirm="n",
    )
    config = _config()
    client = mocker.Mock()
    generate = mocker.patch.object(
        cli,
        "_generate_raw_message",
        side_effect=[
            (
                '{"type":"fix","scope":"token-budget",'
                '"subject":"truncate tool and diff outputs",'
                '"body":["Keep useful implementation details."]}'
            ),
            '{"type":"fix","scope":"budget","subject":"enforce context limits","body":[]}',
        ],
    )
    prompts = mocker.patch.object(
        cli,
        "generate_prompt",
        side_effect=lambda _diff, **kwargs: kwargs["guidance"],
    )
    show_message = mocker.patch.object(cli, "_show_commit_message")
    output = mocker.patch.object(cli, "print")
    rebudget = mocker.patch.object(cli, "_compress_diff", return_value="rebudgeted diff")
    actions = mocker.patch.object(
        cli, "_handle_commit_actions", return_value=(WorkflowStatus.COMPLETED, None)
    )

    result = _run_generation_workflow(
        args,
        config,
        client,
        None,
        "original diff",
        "initial diff",
        "repository",
    )

    assert result is WorkflowStatus.COMPLETED
    assert generate.call_count == 2
    retry_guidance = prompts.call_args_list[1].kwargs["guidance"]
    assert (
        json.dumps(
            "fix(token-budget): truncate tool and diff outputs\n\n"
            "Keep useful implementation details."
        )
        in retry_guidance
    )
    assert '"subject is 49 characters; maximum is 40"' in retry_guidance
    assert "JSON subject field must be at most 21 characters" in retry_guidance
    assert "preserves the umbrella outcome" in retry_guidance
    show_message.assert_called_once_with(
        "fix(token-budget): truncate tool and diff outputs\n\nKeep useful implementation details."
    )
    assert "asking the model to rewrite it (1/2)" in output.call_args.args[0]
    rebudget.assert_called_once_with(
        args,
        config,
        "original diff",
        "repository",
        [],
        None,
        guidance=mocker.ANY,
        max_diff_tokens=None,
    )
    actions.assert_called_once_with(
        "fix(budget): enforce context limits",
        confirm="n",
        max_subject_chars=40,
    )


def test_generation_workflow_rejects_subject_after_bounded_rewrites(mocker):
    args = SimpleNamespace(
        language="en",
        emoji=False,
        type="conventional",
        max_subject_chars=30,
        confirm="y",
    )
    config = _config()
    client = mocker.Mock()
    raw = (
        '{"type":"fix","scope":"budget","subject":"enforce strict context window limits","body":[]}'
    )
    generate = mocker.patch.object(cli, "_generate_raw_message", side_effect=[raw, raw, raw])
    mocker.patch.object(cli, "generate_prompt", return_value="prompt")
    rebudget = mocker.patch.object(cli, "_compress_diff", return_value="rebudgeted diff")
    show_message = mocker.patch.object(cli, "_show_commit_message")
    mocker.patch.object(cli, "print")
    mocker.patch.object(cli.Prompt, "ask", return_value="n")
    actions = mocker.patch.object(cli, "_handle_commit_actions")

    result = _run_generation_workflow(
        args,
        config,
        client,
        None,
        "original diff",
        "initial diff",
        "repository",
    )

    assert result is WorkflowStatus.CANCELLED
    assert generate.call_count == 3
    assert rebudget.call_count == 2
    assert show_message.call_args_list == [
        mocker.call("fix(budget): enforce strict context window limits"),
        mocker.call("fix(budget): enforce strict context window limits"),
        mocker.call("fix(budget): enforce strict context window limits"),
    ]
    actions.assert_not_called()


def test_commit_actions_return_regeneration_guidance(mocker):
    mocker.patch.object(cli, "_show_commit_message")
    commit = mocker.patch.object(cli, "_run_commit")
    mocker.patch.object(cli.Prompt, "ask", side_effect=["r", "focus on tests"])

    result = _handle_commit_actions(
        "refactor(cli): split workflow",
        confirm="y",
        max_subject_chars=50,
    )

    assert result == (WorkflowStatus.REGENERATE, "focus on tests")
    commit.assert_not_called()


def test_regeneration_with_user_guidance_fits_context_budget(mocker):
    args = SimpleNamespace(
        language="en", emoji=False, type="conventional", max_subject_chars=60, confirm="y"
    )
    config = _config(context_window_tokens=4096, max_tokens=512)
    original_diff = (
        "diff --git a/app.py b/app.py\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/app.py\n@@ -0,0 +1,110 @@\n"
        + "".join(f"+value_{line:03d} = load_value({line})\n" for line in range(110))
    )
    initial_diff = _compress_diff(args, config, original_diff, "", [])
    guidance = "Focus on the initialization sequence. " * 70
    client = mocker.Mock()
    client.generate.return_value = "feat: initialize test values"
    mocker.patch.object(
        cli,
        "_handle_commit_actions",
        side_effect=[(WorkflowStatus.REGENERATE, guidance), (WorkflowStatus.COMPLETED, None)],
    )

    assert _run_generation_workflow(
        args, config, client, None, original_diff, initial_diff, ""
    ) is (WorkflowStatus.COMPLETED)
    first, regenerated = (call.args[0] for call in client.generate.call_args_list)
    assert guidance in regenerated
    assert "value_109" in first
    assert regenerated.count("load_value(") < first.count("load_value(")
    assert count_tokens(regenerated, config.model, config.provider) <= (
        config.context_window_tokens - config.max_tokens - TOKEN_SAFETY_MARGIN
    )


def test_staged_tree_change_aborts_commit(tmp_path, monkeypatch, mocker):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test User")
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("baseline\n", encoding="utf-8")
    _git(tmp_path, "add", "baseline.txt")
    _git(tmp_path, "commit", "-m", "chore: initialize")
    original_head = _git(tmp_path, "rev-parse", "HEAD")

    first = tmp_path / "first.py"
    first.write_text("print('first')\n", encoding="utf-8")
    _git(tmp_path, "add", "first.py")
    generated_tree = _git(tmp_path, "write-tree")

    second = tmp_path / "second.py"
    second.write_text("print('second')\n", encoding="utf-8")
    _git(tmp_path, "add", "second.py")
    monkeypatch.chdir(tmp_path)
    output = mocker.patch.object(cli, "print")

    mocker.patch.object(cli, "_show_commit_message")
    commit = mocker.patch.object(cli, "_run_commit")
    status, _ = _handle_commit_actions(
        "feat: commit first file",
        confirm="n",
        max_subject_chars=60,
        expected_staged_tree=generated_tree,
    )

    assert status is WorkflowStatus.FAILED
    commit.assert_not_called()
    assert _git(tmp_path, "rev-parse", "HEAD") == original_head
    assert "first.py" in _git(tmp_path, "diff", "--cached", "--name-only")
    assert "second.py" in _git(tmp_path, "diff", "--cached", "--name-only")
    assert output.call_args.args[0].title == "Staged changes changed"


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(1, ["git", "push"], stderr="remote rejected"),
        FileNotFoundError("git is unavailable"),
    ],
)
def test_push_failure_explains_local_commit_is_retained(mocker, error):
    mocker.patch.object(cli.subprocess, "run", side_effect=error)
    output = mocker.patch.object(cli, "print")

    assert _run_push() is False
    message = output.call_args.args[0].renderable
    assert "Local commit succeeded, but push failed" in message
    assert "The commit remains local" in message


def test_show_config_masks_api_key(mocker):
    config = cli.LLMConfig(
        provider="openai",
        base_url="https://example.invalid",
        model="test-model",
        api_key="super-secret",
        proxy="http://test:proxy-secret@localhost:8080",
    )
    output = mocker.patch.object(cli, "print")

    _show_config(config)

    panel = output.call_args.args[0]
    assert "super-secret" not in panel.renderable
    assert "proxy-secret" not in panel.renderable
    assert "'api_key': '***'" in panel.renderable


def test_empty_staging_area_does_not_load_llm_configuration(mocker):
    mocker.patch("sys.argv", ["commity"])
    mocker.patch.object(cli, "_is_git_repository", return_value=True)
    snapshot = cli.GitSnapshot(
        root=str(Path.cwd()),
        head="head",
        head_ref="refs/heads/main",
        index_tree="empty-tree",
    )
    mocker.patch.object(cli, "_get_git_snapshot", return_value=snapshot)
    mocker.patch.object(cli, "_verify_repository_snapshot", return_value=True)
    mocker.patch.object(cli, "get_git_diff", return_value="")
    config_loader = mocker.patch.object(cli, "get_llm_config")

    assert cli.main() == 0
    config_loader.assert_not_called()


def _initialize_commit_repo(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "core.hooksPath", str(root / ".git" / "hooks"))
    baseline = root / "baseline.txt"
    baseline.write_text("baseline\n", encoding="utf-8")
    _git(root, "add", "baseline.txt")
    _git(root, "commit", "-m", "chore: initialize")
    return _git(root, "rev-parse", "HEAD")


def test_cli_aborts_when_the_index_changes_during_generation(tmp_path, monkeypatch, mocker):
    original_head = _initialize_commit_repo(tmp_path)
    (tmp_path / "first.py").write_text("# first change\n", encoding="utf-8")
    _git(tmp_path, "add", "first.py")
    monkeypatch.chdir(tmp_path)

    def generate(prompt):
        assert "first change" in prompt
        assert "second change" not in prompt
        (tmp_path / "second.py").write_text("# second change\n", encoding="utf-8")
        _git(tmp_path, "add", "second.py")
        return "feat: add first change"

    mocker.patch("sys.argv", ["commity", "--yes"])
    mocker.patch.object(cli, "get_llm_config", return_value=_config())
    mocker.patch.object(cli, "llm_client_factory", return_value=SimpleNamespace(generate=generate))

    assert cli.main() == 1
    assert _git(tmp_path, "rev-parse", "HEAD") == original_head
    assert _git(tmp_path, "diff", "--cached", "--name-only").splitlines() == [
        "first.py",
        "second.py",
    ]


def test_commit_hook_index_mutation_is_rolled_back_without_losing_user_index(
    tmp_path, monkeypatch, mocker
):
    original_head = _initialize_commit_repo(tmp_path)
    feature = tmp_path / "feature.py"
    feature.write_text("print('generated')\n", encoding="utf-8")
    _git(tmp_path, "add", "feature.py")
    monkeypatch.chdir(tmp_path)
    snapshot = cli._get_git_snapshot()  # noqa: SLF001

    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\nprintf 'generated by hook\n' > hook-added.txt\ngit add hook-added.txt\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    output = mocker.patch.object(cli, "print")

    assert cli._run_commit("feat: add feature", expected_snapshot=snapshot) is False  # noqa: SLF001

    assert _git(tmp_path, "rev-parse", "HEAD") == original_head
    assert _git(tmp_path, "write-tree") == snapshot.index_tree
    assert _git(tmp_path, "diff", "--cached", "--name-only").splitlines() == ["feature.py"]
    assert (tmp_path / "hook-added.txt").exists()
    assert output.call_args.args[0].title == "Commit snapshot verification failed"


def test_commit_uses_the_generated_snapshot_when_hooks_do_not_change_index(tmp_path, monkeypatch):
    original_head = _initialize_commit_repo(tmp_path)
    feature = tmp_path / "feature.py"
    feature.write_text("print('generated')\n", encoding="utf-8")
    _git(tmp_path, "add", "feature.py")
    monkeypatch.chdir(tmp_path)
    snapshot = cli._get_git_snapshot()  # noqa: SLF001

    assert cli._run_commit(  # noqa: SLF001
        "feat: add feature\n\nparent process starts the feature", expected_snapshot=snapshot
    )

    assert _git(tmp_path, "rev-parse", "HEAD^") == original_head
    assert _git(tmp_path, "rev-parse", "HEAD^{tree}") == snapshot.index_tree


def test_repository_snapshot_detects_head_changes(tmp_path, monkeypatch, mocker):
    _initialize_commit_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    snapshot = cli._get_git_snapshot()  # noqa: SLF001
    _git(tmp_path, "commit", "--allow-empty", "-m", "chore: concurrent commit")
    output = mocker.patch.object(cli, "print")

    assert cli._verify_repository_snapshot(snapshot) is False  # noqa: SLF001
    assert output.call_args.args[0].title == "Repository changed"


def test_initial_commit_hook_index_mutation_is_rolled_back(tmp_path, monkeypatch, mocker):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.name", "Test User")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "core.hooksPath", str(tmp_path / ".git" / "hooks"))
    first = tmp_path / "first.py"
    first.write_text("print('first')\n", encoding="utf-8")
    _git(tmp_path, "add", "first.py")
    monkeypatch.chdir(tmp_path)
    snapshot = cli._get_git_snapshot()  # noqa: SLF001
    assert snapshot.head is None

    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\nprintf 'hook generated\n' > hook-added.txt\ngit add hook-added.txt\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    mocker.patch.object(cli, "print")

    assert cli._run_commit("feat: initial commit", expected_snapshot=snapshot) is False  # noqa: SLF001
    assert _git(tmp_path, "write-tree") == snapshot.index_tree
    assert _git(tmp_path, "diff", "--cached", "--name-only").splitlines() == ["first.py"]
    assert (
        subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=tmp_path,
            capture_output=True,
            check=False,
        ).returncode
        != 0
    )
    assert (tmp_path / "hook-added.txt").exists()


def test_commit_message_hook_rewrite_is_rolled_back(tmp_path, monkeypatch, mocker):
    original_head = _initialize_commit_repo(tmp_path)
    feature = tmp_path / "feature.py"
    feature.write_text("print('generated')\n", encoding="utf-8")
    _git(tmp_path, "add", "feature.py")
    monkeypatch.chdir(tmp_path)
    snapshot = cli._get_git_snapshot()  # noqa: SLF001

    hook = tmp_path / ".git" / "hooks" / "commit-msg"
    hook.write_text("#!/bin/sh\nprintf 'fix: rewritten by hook\n' > \"$1\"\n", encoding="utf-8")
    hook.chmod(0o755)
    mocker.patch.object(cli, "print")

    assert cli._run_commit("feat: add feature", expected_snapshot=snapshot) is False  # noqa: SLF001
    assert _git(tmp_path, "rev-parse", "HEAD") == original_head
    assert _git(tmp_path, "write-tree") == snapshot.index_tree


def test_rollback_preserves_a_concurrent_branch_update(tmp_path, monkeypatch):
    original_head = _initialize_commit_repo(tmp_path)
    (tmp_path / "feature.py").write_text("# generated\n", encoding="utf-8")
    _git(tmp_path, "add", "feature.py")
    monkeypatch.chdir(tmp_path)
    snapshot = cli._get_git_snapshot()  # noqa: SLF001
    assert snapshot.head_ref is not None
    concurrent_head = _git(
        tmp_path, "commit-tree", snapshot.index_tree, "-p", original_head, "-m", "chore: update"
    )
    hook = tmp_path / ".git" / "hooks" / "commit-msg"
    hook.write_text("#!/bin/sh\nprintf 'fix: rewritten by hook\n' > \"$1\"\n", encoding="utf-8")
    hook.chmod(0o755)
    run = subprocess.run

    def run_with_concurrent_update(command, **kwargs):
        if command[:2] == ["git", "update-ref"]:
            run(["git", "update-ref", snapshot.head_ref, concurrent_head], check=True)
        return run(command, **kwargs)

    with monkeypatch.context() as patches:
        patches.setattr(cli.subprocess, "run", run_with_concurrent_update)
        assert cli._run_commit("feat: add feature", expected_snapshot=snapshot) is False  # noqa: SLF001

    assert _git(tmp_path, "rev-parse", "HEAD") == concurrent_head
    assert _git(tmp_path, "write-tree") == snapshot.index_tree


def test_post_commit_hook_real_index_change_is_reported_but_not_committed(
    tmp_path, monkeypatch, mocker
):
    original_head = _initialize_commit_repo(tmp_path)
    feature = tmp_path / "feature.py"
    feature.write_text("print('generated')\n", encoding="utf-8")
    _git(tmp_path, "add", "feature.py")
    monkeypatch.chdir(tmp_path)
    snapshot = cli._get_git_snapshot()  # noqa: SLF001

    hook = tmp_path / ".git" / "hooks" / "post-commit"
    hook.write_text(
        "#!/bin/sh\nunset GIT_INDEX_FILE\nprintf 'staged by post hook\n' > post-hook.txt\ngit add post-hook.txt\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    output = mocker.patch.object(cli, "print")

    assert cli._run_commit("feat: add feature", expected_snapshot=snapshot) is True  # noqa: SLF001
    assert _git(tmp_path, "rev-parse", "HEAD^") == original_head
    assert _git(tmp_path, "rev-parse", "HEAD^{tree}") == snapshot.index_tree
    assert _git(tmp_path, "diff", "--cached", "--name-only").splitlines() == ["post-hook.txt"]
    assert any(call.args[0].title == "Post-commit index changed" for call in output.call_args_list)


def test_git_diff_failure_returns_nonzero_instead_of_no_staged_changes(mocker):
    mocker.patch("sys.argv", ["commity"])
    mocker.patch.object(cli, "_is_git_repository", return_value=True)
    snapshot = cli.GitSnapshot(
        root=str(Path.cwd()),
        head="head",
        head_ref="refs/heads/main",
        index_tree="index-tree",
    )
    mocker.patch.object(cli, "_get_git_snapshot", return_value=snapshot)
    mocker.patch.object(
        cli,
        "get_git_diff",
        side_effect=cli.GitOperationError("simulated Git diff failure"),
    )
    mocker.patch.object(cli, "print")
    config_loader = mocker.patch.object(cli, "get_llm_config")

    assert cli.main() == 1
    config_loader.assert_not_called()


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"])
def test_repository_snapshot_refuses_in_progress_git_operations(tmp_path, monkeypatch, marker):
    _initialize_commit_repo(tmp_path)
    (tmp_path / ".git" / marker).write_text("operation-in-progress\\n", encoding="utf-8")
    subdirectory = tmp_path / "subdirectory"
    subdirectory.mkdir()
    monkeypatch.chdir(subdirectory)

    with pytest.raises(cli.GitOperationError, match="Complete or abort that operation first"):
        cli._get_git_snapshot()  # noqa: SLF001
