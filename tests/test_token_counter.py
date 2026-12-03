"""Tests for provider-aware token budgeting."""

from commity.utils.token_counter import _estimate_tokens, count_tokens


def test_ollama_estimator_uses_model_name_not_provider_name():
    text = "x" * 280

    llama_estimate = _estimate_tokens(text, "ollama", "llama3")
    generic_estimate = _estimate_tokens(text, "ollama", "qwen3")

    assert llama_estimate == 70
    assert generic_estimate == 80


def test_ollama_count_tokens_passes_model_name_to_estimator():
    text = "x" * 280

    assert count_tokens(text, "llama3", "ollama") < count_tokens(text, "qwen3", "ollama")


def test_ollama_estimator_handles_chinese_and_empty_text():
    assert _estimate_tokens("", "ollama", "llama3") == 0
    assert _estimate_tokens("中文测试" * 10, "ollama", "llama3") > 0
