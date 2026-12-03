"""Read-only repository tools exposed to tool-capable models."""

import json
import os
import subprocess
from collections.abc import Callable
from io import BufferedReader, TextIOWrapper
from itertools import islice
from pathlib import Path
from typing import Any, ClassVar

REPOSITORY_TOOL_NAMES = (
    "get_staged_summary",
    "get_staged_diff",
    "list_recent_commits",
    "get_commit",
    "read_file",
)


class RepositoryToolError(Exception):
    """Raised when a repository tool request is invalid or cannot be completed."""


class ReadOnlyRepositoryTools:
    """Execute a small, read-only set of repository inspection operations."""

    max_result_chars = 30_000
    max_total_chars = 80_000
    max_calls = 5
    sensitive_names: ClassVar[set[str]] = {
        ".env",
        ".git-credentials",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".condarc",
        ".yarnrc",
        ".yarnrc.yml",
        "npmrc",
        "pip.conf",
        "pip.ini",
        "settings.xml",
        "token.json",
        "auth.json",
        "credentials",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "id_dsa",
        "id_ed25519",
        "id_rsa",
    }
    sensitive_directories: ClassVar[set[str]] = {
        ".aws",
        ".azure",
        ".docker",
        ".gnupg",
        ".kube",
        ".ssh",
    }
    max_file_bytes = 2 * 1024 * 1024

    all_definitions: ClassVar[list[dict[str, Any]]] = [
        {
            "type": "function",
            "function": {
                "name": "get_staged_summary",
                "description": "List staged files and their change statistics.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_staged_diff",
                "description": "Read the staged diff for all or selected staged files.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional staged repository-relative paths.",
                        },
                        "context_lines": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 20,
                            "default": 3,
                        },
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_recent_commits",
                "description": "List recent commits, optionally limited to selected tracked paths.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "paths": {"type": "array", "items": {"type": "string"}},
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 20,
                            "default": 10,
                        },
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_commit",
                "description": "Read the message and patch of a commit reachable from HEAD.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "commit": {"type": "string"},
                        "paths": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["commit"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": (
                    "Read a line range from a tracked text file using the staged index version, "
                    "or HEAD when the file is not staged. Never reads unstaged working-tree content."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "offset": {
                            "type": "integer",
                            "minimum": 1,
                            "default": 1,
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 400,
                            "default": 200,
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        },
    ]

    def __init__(
        self,
        allowed_tools: list[str] | None = None,
        on_tool_use: Callable[[str], None] | None = None,
    ) -> None:
        self.root = Path(self._git(["rev-parse", "--show-toplevel"])).resolve()
        self.allowed_tools = (
            set(REPOSITORY_TOOL_NAMES) if allowed_tools is None else set(allowed_tools)
        )
        self.definitions = [
            definition
            for definition in self.all_definitions
            if definition["function"]["name"] in self.allowed_tools
        ]
        self.on_tool_use = on_tool_use
        self.calls = 0
        self.total_chars = 0

    def execute(self, name: str, arguments: dict[str, Any]) -> str:
        if self.calls >= self.max_calls:
            return self._error("repository tool call limit reached")
        if name not in self.allowed_tools:
            return self._error(f"repository tool is not allowed: {name}")

        self.calls += 1
        if self.on_tool_use is not None:
            self.on_tool_use(name)
        try:
            handlers = {
                "get_staged_summary": self._get_staged_summary,
                "get_staged_diff": self._get_staged_diff,
                "list_recent_commits": self._list_recent_commits,
                "get_commit": self._get_commit,
                "read_file": self._read_file,
            }
            handler = handlers.get(name)
            if handler is None:
                raise RepositoryToolError(f"unknown repository tool: {name}")
            result = handler(arguments)
        except (OSError, UnicodeError, subprocess.CalledProcessError, RepositoryToolError) as error:
            return self._error(str(error))

        remaining = self.max_total_chars - self.total_chars
        if remaining <= 0:
            return self._error("repository tool output budget exhausted")
        result = self._truncate(result, min(self.max_result_chars, remaining))
        self.total_chars += len(result)
        return result

    def _git(self, args: list[str]) -> str:
        result = subprocess.run(
            ["git", "-C", str(getattr(self, "root", Path.cwd())), "--no-pager", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def _git_bytes(self, args: list[str]) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(getattr(self, "root", Path.cwd())), "--no-pager", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return result.stdout

    def _get_staged_summary(self, arguments: dict[str, Any]) -> str:
        self._require_keys(arguments, set())
        names = self._git(["diff", "--staged", "--name-status"])
        stats = self._git(["diff", "--staged", "--numstat"])
        return f"Staged files:\n{names}\n\nLine statistics:\n{stats}".strip()

    def _get_staged_diff(self, arguments: dict[str, Any]) -> str:
        self._require_keys(arguments, {"paths", "context_lines"})
        paths = self._paths(arguments.get("paths", []), staged_only=True)
        context_lines = self._integer(arguments.get("context_lines", 3), 0, 20, "context_lines")
        args = [
            "diff",
            "--staged",
            "--no-ext-diff",
            "--no-textconv",
            f"--unified={context_lines}",
        ]
        if paths:
            args.extend(["--", *(f":(literal){path}" for path in paths)])
        return self._git(args)

    def _list_recent_commits(self, arguments: dict[str, Any]) -> str:
        self._require_keys(arguments, {"paths", "limit"})
        paths = self._paths(arguments.get("paths", []))
        limit = self._integer(arguments.get("limit", 10), 1, 20, "limit")
        args = ["log", f"-n{limit}", "--format=%H%x09%s%x09%b"]
        if paths:
            args.extend(["--", *(f":(literal){path}" for path in paths)])
        return self._git(args)

    def _get_commit(self, arguments: dict[str, Any]) -> str:
        self._require_keys(arguments, {"commit", "paths"})
        commit = arguments.get("commit")
        if not isinstance(commit, str) or not commit or commit.startswith("-"):
            raise RepositoryToolError("commit must be a non-option revision")
        resolved = self._git(["rev-parse", "--verify", f"{commit}^{{commit}}"])
        subprocess.run(
            ["git", "-C", str(self.root), "merge-base", "--is-ancestor", resolved, "HEAD"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
        )
        paths = self._paths(arguments.get("paths", []))
        args = [
            "show",
            "--no-ext-diff",
            "--no-textconv",
            "--format=fuller",
            resolved,
        ]
        if paths:
            args.extend(["--", *(f":(literal){path}" for path in paths)])
        return self._git(args)

    def _read_file(self, arguments: dict[str, Any]) -> str:
        self._require_keys(arguments, {"path", "offset", "limit"})
        raw_path = arguments.get("path")
        if not isinstance(raw_path, str):
            raise RepositoryToolError("path must be a string")
        relative = self._paths([raw_path])[0]
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise RepositoryToolError("path must resolve inside the repository")
        self._reject_sensitive(path)

        offset = self._integer(arguments.get("offset", 1), 1, 1_000_000_000, "offset")
        limit = self._integer(arguments.get("limit", 200), 1, 400, "limit")

        path_bytes = os.fsencode(relative)
        entries = self._git_bytes(["ls-files", "--stage", "-z", "--", f":(literal){relative}"])
        stages: list[int] = []
        object_id: str | None = None
        for entry in entries.split(b"\0"):
            metadata, _, entry_path = entry.partition(b"\t")
            if entry_path != path_bytes:
                continue
            _mode, oid, stage = metadata.decode("ascii").split()
            stages.append(int(stage))
            if stage == "0":
                object_id = oid

        if stages:
            if stages != [0] or object_id is None:
                raise RepositoryToolError("file has unresolved index conflicts and cannot be read")
        else:
            staged_status = subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.root),
                    "diff",
                    "--cached",
                    "--quiet",
                    "--",
                    f":(literal){relative}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                check=False,
            )
            if staged_status.returncode == 1:
                raise RepositoryToolError("file is staged for deletion and has no index content")
            if staged_status.returncode != 0:
                raise RepositoryToolError("unable to inspect the staged file status")
            try:
                object_id = self._git(["rev-parse", "--verify", f"HEAD:{relative}"])
            except subprocess.CalledProcessError as error:
                raise RepositoryToolError(
                    "file is not present in the staged index or current HEAD"
                ) from error

        try:
            size = int(self._git(["cat-file", "-s", object_id]))
        except (ValueError, subprocess.CalledProcessError) as error:
            raise RepositoryToolError("unable to inspect the repository file object") from error
        if size > self.max_file_bytes:
            raise RepositoryToolError(
                f"file exceeds the {self.max_file_bytes // (1024 * 1024)} MiB read limit"
            )

        selected = self._read_blob_lines(object_id, offset, limit)
        return "\n".join(f"{number}: {line}" for number, line in enumerate(selected, start=offset))

    def _read_blob_lines(self, object_id: str, offset: int, limit: int) -> list[str]:
        with subprocess.Popen(
            ["git", "-C", str(self.root), "--no-pager", "cat-file", "blob", object_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            output = process.stdout
            assert isinstance(output, BufferedReader)  # stdout is a buffered pipe
            try:
                if b"\0" in output.peek(8192):
                    raise RepositoryToolError("binary files cannot be read")

                with TextIOWrapper(output, encoding="utf-8", errors="replace") as stream:
                    lines = (line for chunk in stream for line in chunk.splitlines())
                    selected = list(islice(lines, offset - 1, offset - 1 + limit))
                    if len(selected) < limit and process.wait() != 0:
                        raise RepositoryToolError("unable to read the repository file object")
                    if any("\0" in line for line in selected):
                        raise RepositoryToolError("binary files cannot be read")
                    return selected
            finally:
                if process.poll() is None:
                    process.terminate()

    def _paths(self, values: Any, staged_only: bool = False) -> list[str]:
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise RepositoryToolError("paths must be an array of strings")
        paths = []
        for value in values:
            if not value or "\0" in value or value.startswith("-") or Path(value).is_absolute():
                raise RepositoryToolError("paths must be non-option repository-relative paths")
            candidate = self.root / value
            self._reject_sensitive(candidate)
            resolved = candidate.resolve()
            if not resolved.is_relative_to(self.root):
                raise RepositoryToolError("path escapes the repository")
            self._reject_sensitive(resolved)

            # Keep the Git path lexical: resolving a symlink here would read its target
            # instead of the symlink blob recorded in the Index/commit tree.
            normalized = Path(os.path.normpath(value))
            if normalized.is_absolute() or ".." in normalized.parts:
                raise RepositoryToolError("path escapes the repository")
            paths.append(normalized.as_posix())

        if staged_only and paths:
            staged = set(self._git(["diff", "--staged", "--name-only"]).splitlines())
            if any(path not in staged for path in paths):
                raise RepositoryToolError("get_staged_diff only accepts staged paths")
        return paths

    def _reject_sensitive(self, path: Path) -> None:
        relative = path.relative_to(self.root)
        parts = tuple(part.lower() for part in relative.parts)
        if ".git" in parts:
            raise RepositoryToolError(".git contents cannot be read")
        if any(part in self.sensitive_directories for part in parts):
            raise RepositoryToolError("files inside credential directories cannot be read")
        if ".config" in parts and ({"gcloud", "gh"} & set(parts)):
            raise RepositoryToolError("CLI credential files cannot be read")

        name = path.name.lower()
        if (
            name in self.sensitive_names
            or name.startswith((".env.", "service-account", "secrets."))
            or name.endswith(
                (
                    ".key",
                    ".pem",
                    ".p12",
                    ".pfx",
                    ".keystore",
                    ".jks",
                    ".tfstate",
                    ".tfstate.backup",
                )
            )
        ):
            raise RepositoryToolError("sensitive files cannot be read")

    @staticmethod
    def _require_keys(arguments: dict[str, Any], allowed: set[str]) -> None:
        if not isinstance(arguments, dict):
            raise RepositoryToolError("tool arguments must be an object")
        unknown = set(arguments) - allowed
        if unknown:
            raise RepositoryToolError(f"unsupported arguments: {', '.join(sorted(unknown))}")

    @staticmethod
    def _integer(value: Any, minimum: int, maximum: int, name: str) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
            raise RepositoryToolError(f"{name} must be between {minimum} and {maximum}")
        return value

    @staticmethod
    def _truncate(value: str, limit: int) -> str:
        if len(value) <= limit:
            return value
        return value[:limit] + "\n[tool output truncated]"

    @staticmethod
    def _error(message: str) -> str:
        return json.dumps({"error": message})
