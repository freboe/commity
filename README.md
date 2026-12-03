# 🤖 commity

[![PyPI version](https://img.shields.io/pypi/v/commity.svg)](https://pypi.org/project/commity)
[![Python versions](https://img.shields.io/pypi/pyversions/commity.svg)](https://pypi.org/project/commity)
[![License](https://img.shields.io/pypi/l/commity.svg?cacheSeconds=0)](https://github.com/freboe/commity/blob/main/LICENSE)

[![English](https://img.shields.io/badge/Language-English-blue.svg)](https://github.com/freboe/commity/blob/main/README.md) | [![简体中文](https://img.shields.io/badge/Language-简体中文-blue.svg)](https://github.com/freboe/commity/blob/main/README.zh.md)

Generate intelligent Git commit messages with AI. Supports Conventional Commits, emoji, and multiple LLM providers like OpenAI, Ollama, and Gemini.

## 🤔 What is Commity?

**Commity** is an open-source, AI-powered Git commit message generation tool. It analyzes your staged code changes and automatically generates commit messages that follow the [**Conventional Commits**](https://www.conventionalcommits.org/) specification, and can even add emojis for you!

With a simple `commity --emoji` command, you can get a professional and clear commit message like this:

```
feat(api): ✨ add user authentication endpoint
```

## 🔧 Installation

Install with `pip`:

```bash
pip install commity
```

Or install with `uv`:

```bash
uv tool install commity
```

## ⚙️ Configuration

`commity` supports three configuration methods, with the following priority: **Command-line Arguments > Environment
Variables > Configuration File**.

Supported providers include Gemini (default), Ollama, OpenAI, OpenRouter, NVIDIA, and the services below. All providers except Ollama require an API key.

Model repository tools are disabled by default. Set `ALLOW_TOOLS` to `true` to let a
tool-capable provider inspect staged changes, commit history, and tracked files. If
`ALLOWED_TOOLS` is omitted, every built-in read-only tool is available. Valid names are
`get_staged_summary`, `get_staged_diff`, `list_recent_commits`, `get_commit`, and `read_file`.
`read_file` streams the requested lines from the staged index or `HEAD` for other tracked
files. It skips unstaged working-tree content and blocks credential paths.

Generation uses the staged diff as evidence, comparing removed and added code and using changed
test assertions to clarify edge cases. Unchanged context is not treated as a new feature, and
changed tests do not imply a passing test run. Small diffs remain intact. Over-budget diffs
prioritize source code, before/after samples, function context, and distributed hunks with
explicit omission markers. Compressed content is partial evidence. If intent is unclear from
the diff, supply guidance when regenerating or enable repository tools for additional inspection.

Before committing, Commity verifies the repository root, branch, `HEAD`, and staged tree against
the snapshot used for generation. Commit hooks run against a temporary Git index. If a hook
changes the commit tree or message, Commity rolls the commit back when it can do so safely and
preserves the original index.
If generation, commit, or push fails, Commity exits with a nonzero status. After a failed
push, the local commit is retained and can be pushed again with `git push`.

| Provider | Aliases | Default model | Default base URL |
| --- | --- | --- | --- |
| `deepseek` | — | `deepseek-flash` | `https://api.deepseek.com` |
| `qwen` | `dashscope` | `qwen-plus` | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| `kimi` | `moonshot` | `kimi-k3.1-pro` | `https://api.moonshot.cn/v1` |
| `glm` | `bigmodel` | `glm-4.7` | `https://open.bigmodel.cn/api/paas/v4` |
| `anthropic` | `claude` | `claude-sonnet-4-5` | `https://api.anthropic.com/v1` |

These providers support repository tools via `--allow_tools`. Override presets with `--model` and `--base_url`; DashScope regions/workspaces may need a different URL, and Coding Plan keys require their dedicated endpoint.

Qwen uses non-thinking mode; DeepSeek Flash/V4 disable thinking. Kimi K3 uses low reasoning effort and omits the fixed temperature parameter. Kimi and GLM default to an 8192-token output budget (including reasoning), overridable with `--max_tokens`; other providers retain 512. GLM supports `--disable_thinking`. Claude uses the native Messages API (version 2023-06-01) without OpenRouter.

```bash
export COMMITY_API_KEY="<your-provider-api-key>"
commity --provider deepseek
commity --provider qwen
commity --provider kimi
commity --provider glm --disable_thinking
commity --provider anthropic
```

[DeepSeek](https://api-docs.deepseek.com/), [Qwen](https://help.aliyun.com/en/model-studio/compatibility-of-openai-with-dashscope), [Kimi](https://platform.kimi.com/docs/guide/kimi-k3-1-pro-quickstart), [Claude](https://platform.claude.com/docs/en/api/messages/create).

### ✨ Method 1: Specify Model Parameters via Command-line

#### OpenAI

```Bash
commity --provider openai --model gpt-3.5-turbo --api_key <your-api-key>
```

#### Ollama

```Bash
commity --provider ollama --model llama2 --base_url http://localhost:11434

# Optional: set Ollama's runtime context window (not set automatically)
commity --provider ollama --model llama3 --context_window_tokens 16384 --ollama-num-ctx 16384
```

`--context_window_tokens` controls Commity's input budget. `--ollama-num-ctx`, the
`COMMITY_OLLAMA_NUM_CTX` environment variable, or `OLLAMA_NUM_CTX` in the configuration file
separately sets Ollama's runtime `num_ctx`. The runtime setting is optional because larger context windows can increase memory
use.

#### Gemini

```Bash
commity --provider gemini --model gemini-2.5-flash --base_url https://generativelanguage.googleapis.com --api_key <your-api-key> --timeout 30
```

or

```Bash
commity \
--provider gemini \
--model gemini-2.5-flash \
--base_url https://generativelanguage.googleapis.com \
--api_key <your-api-key> \
--timeout 30 \
```

#### OpenRouter

```Bash
commity --provider openrouter --model openai/gpt-3.5-turbo --api_key <your-openrouter-api-key>
```

or

```Bash
commity \
--provider openrouter \
--model anthropic/claude-3.5-sonnet \
--api_key <your-openrouter-api-key> \
```

#### NVIDIA

```Bash
commity --provider nvidia --model nvidia/llama-3.1-70b-instruct --api_key <your-nvidia-api-key>
```

or

```Bash
commity \
--provider nvidia \
--model nvidia/llama-3.1-nemotron-70b-instruct \
--api_key <your-nvidia-api-key> \
```

### 🌱 Method 2: Set Environment Variables as Defaults

You can add the following to your `.bashrc`, `.zshrc`, or `.env` file:

```Bash
export COMMITY_ALLOW_TOOLS=true
export COMMITY_ALLOWED_TOOLS=get_staged_diff,read_file
```

For GLM-4.5+ models through BigModel's OpenAI-compatible API, thinking can be
disabled for short structured tasks:

```Bash
commity --disable-thinking
# Or set COMMITY_DISABLE_THINKING=true / "DISABLE_THINKING": true.
```

Commity rejects this option for other providers and models because thinking
controls are not portable across LLM APIs.

#### OpenAI

```Bash
export COMMITY_PROVIDER=openai
export COMMITY_MODEL=gpt-3.5-turbo
export COMMITY_API_KEY=your-api-key
```

#### Ollama

```Bash
export COMMITY_PROVIDER=ollama
export COMMITY_MODEL=llama2
export COMMITY_BASE_URL=http://localhost:11434
```

#### Gemini

```Bash
export COMMITY_PROVIDER=gemini
export COMMITY_MODEL=gemini-2.5-flash
export COMMITY_BASE_URL=https://generativelanguage.googleapis.com
export COMMITY_API_KEY=your-api-key
export COMMITY_TEMPERATURE=0.5
```

#### OpenRouter

```Bash
export COMMITY_PROVIDER=openrouter
export COMMITY_MODEL=openai/gpt-3.5-turbo
export COMMITY_API_KEY=your-openrouter-api-key
export COMMITY_TEMPERATURE=0.5
```

#### NVIDIA

```Bash
export COMMITY_PROVIDER=nvidia
export COMMITY_MODEL=nvidia/llama-3.1-70b-instruct
export COMMITY_API_KEY=your-nvidia-api-key
export COMMITY_TEMPERATURE=0.5
```

### 📝 Method 3: Use a Configuration File (Recommended)

For easier configuration management, create either `~/.commity/config.jsonc` or
`~/.commity/config.json` in your user's home directory. JSONC supports line comments,
block comments, and trailing commas. If both files exist, `config.jsonc` takes priority.

1. Create the directory:

   ```bash
   mkdir -p ~/.commity
   ```

2. Create and edit the `config.jsonc` file:

   ```bash
   touch ~/.commity/config.jsonc
   ```

3. Add your configuration to `config.jsonc`, for example:

   ```json
   {
     "PROVIDER": "ollama",
     "MODEL": "llama3",
     "BASE_URL": "http://localhost:11434",
     "MAX_ATTEMPTS": 3
   }
   ```

   Or using Gemini:

   ```json
   {
     "PROVIDER": "gemini",
     "MODEL": "gemini-1.5-flash",
     "BASE_URL": "https://generativelanguage.googleapis.com",
     "API_KEY": "your-gemini-api-key"
   }
   ```

   Or using OpenAI:

   ```json
   {
     "PROVIDER": "openai",
     "MODEL": "gpt-3.5-turbo",
     "API_KEY": "your-openai-api-key",
     "ALLOW_TOOLS": true,
     "ALLOWED_TOOLS": ["get_staged_diff", "read_file"]
   }
   ```

   Or using OpenRouter:

   ```json
   {
     "PROVIDER": "openrouter",
     "MODEL": "openai/gpt-3.5-turbo",
     "API_KEY": "your-openrouter-api-key"
   }
   ```

   Or using NVIDIA:

   ```json
   {
     "PROVIDER": "nvidia",
     "MODEL": "nvidia/llama-3.1-70b-instruct",
     "API_KEY": "your-nvidia-api-key"
   }
   ```

## 🚀 Usage

```Bash
# Run
commity

# View help
commity --help

# Use Chinese (--lang is kept as an alias)
commity --language zh

# Include emojis
commity --emoji

# Override the model context window for smaller local models
commity --context_window_tokens 8192

# Show token budgeting, compression, and change-group diagnostics
commity --debug

# Allow all read-only repository tools (OpenAI provider)
commity --provider openai --api_key <your-api-key> --allow_tools

# Allow only selected repository tools
commity --provider openai --api_key <your-api-key> \
  --allow_tools --allowed_tools get_staged_diff read_file

# Use OpenRouter with specific model
commity --provider openrouter --model anthropic/claude-3.5-sonnet --api_key <your-openrouter-api-key>

# Use OpenRouter with emoji support
commity --provider openrouter --model openai/gpt-4o --api_key <your-openrouter-api-key> --emoji

# Use NVIDIA with specific model
commity --provider nvidia --model nvidia/llama-3.1-70b-instruct --api_key <your-nvidia-api-key>

# Use NVIDIA with emoji support
commity --provider nvidia --model nvidia/llama-3.1-nemotron-70b-instruct --api_key <your-nvidia-api-key> --emoji

# Skip the commit-action confirmation (Commity still asks whether to push)
commity --confirm n

# Generate, commit, and push without interactive confirmation
commity -y

# Run via Python module entry point
python -m commity --language zh --emoji
```

In interactive mode, choose `c` to commit, `e` to edit the generated
message in your Git editor, `r` to regenerate it with optional guidance,
or `n` to cancel. The generated message is based on the staged diff. When
repository tools are enabled, file reads use the staged Index or `HEAD`, never
unstaged working-tree content.
When code, build, CI, and documentation changes appear independently,
Commity warns before generating one combined message.
