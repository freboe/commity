from unittest.mock import patch

import pytest

from commity.config import LLMConfig
from commity.llm import LLMGenerationError, OllamaClient
from commity.sensitive_data import (
    SensitiveDataMatch,
    find_sensitive_data,
    find_sensitive_data_matches,
    redact_sensitive_text,
)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz", "OpenAI API key"),
        ("GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz123456", "GitHub token"),
        ("-----BEGIN PRIVATE KEY-----", "private key"),
        ("DATABASE_PASSWORD=correct-horse-battery-staple", "credential assignment"),
    ],
)
def test_detects_credential_like_values(content, expected):
    assert expected in find_sensitive_data(content)


def test_ignores_environment_variable_reference():
    assert find_sensitive_data("OPENAI_API_KEY=${OPENAI_API_KEY}") == ()


def test_reports_redacted_match_with_diff_location():
    diff = """diff --git a/tests/secrets.py b/tests/secrets.py
index 0000000..1111111 100644
--- a/tests/secrets.py
+++ b/tests/secrets.py
@@ -0,0 +1,2 @@
+OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz
+safe = True
"""

    assert find_sensitive_data_matches(diff) == (
        SensitiveDataMatch("OpenAI API key", "sk-pro…wxyz", "tests/secrets.py", 1),
    )


@patch("commity.llm.base.requests.post")
def test_blocks_request_before_network_call(mock_post):
    client = OllamaClient(
        LLMConfig(provider="ollama", base_url="http://localhost:11434", model="llama3")
    )

    with pytest.raises(
        LLMGenerationError,
        match=r"(?s)Sensitive data detected.*OpenAI API key: sk-pro…wxyz \(tests/secrets.py:1\)",
    ):
        client._make_request(  # noqa: SLF001
            "http://localhost:11434/api/generate",
            {
                "prompt": """Git Diff:
diff --git a/tests/secrets.py b/tests/secrets.py
@@ -0,0 +1 @@
+OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz
"""
            },
            {},
        )

    mock_post.assert_not_called()


@patch("commity.llm.base.requests.post")
def test_allows_only_one_explicitly_confirmed_sensitive_request(mock_post):
    client = OllamaClient(
        LLMConfig(provider="ollama", base_url="http://localhost:11434", model="llama3")
    )
    payload = {"prompt": "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz"}
    mock_post.return_value.status_code = 200

    client.allow_sensitive_request_once()
    client._make_request("http://localhost:11434/api/generate", payload, {})  # noqa: SLF001

    with pytest.raises(LLMGenerationError, match="Sensitive data detected"):
        client._make_request("http://localhost:11434/api/generate", payload, {})  # noqa: SLF001

    mock_post.assert_called_once()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("//registry.npmjs.org/:_authToken=npm_012345678901234567890123456789012345", "npm token"),
        ('{"api_key": "custom-provider-secret-123456789"}', "credential assignment"),
        ('{"client_secret": "oauth-client-secret-value-123456"}', "credential assignment"),
        ("STRIPE_SECRET_KEY=sk_live_1234567890abcdefghijkl", "Stripe secret key"),
        ("GITLAB_TOKEN=glpat-123456789012345678901234567890", "GitLab token"),
        ("HF_TOKEN=hf_123456789012345678901234567890", "Hugging Face token"),
        ("DATABASE_URL=postgres://user:password@db.example:5432/app", "URL credentials"),
    ],
)
def test_detects_json_npm_and_provider_credentials(content, expected):
    assert expected in find_sensitive_data(content)


def test_redacts_api_keys_from_urls_proxy_credentials_and_json():
    api_key = "gemini-secret-key-123456789"
    error = (
        f"request failed https://example.test/generate?key={api_key}; "
        "proxy http://user:password@proxy.test; "
        '{"api_key": "custom-provider-secret-123456789"}'
    )

    redacted = redact_sensitive_text(error, [api_key, "http://user:password@proxy.test"])

    assert api_key not in redacted
    assert "user:password" not in redacted
    assert "custom-provider-secret-123456789" not in redacted
    assert "[REDACTED]" in redacted


def test_detects_short_but_non_placeholder_credential_assignments():
    assert "credential assignment" in find_sensitive_data("API_KEY=abcdef")
