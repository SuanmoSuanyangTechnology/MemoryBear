"""Unit tests for the name similarity helpers used by entity deduplication."""
import math

import pytest

from app.core.memory.utils.name_similarity_utils import (
    _jaccard,
    _normalize_text,
    _tokenize,
    cosine_similarity,
)


class TestNormalizeText:
    def test_lowercases_text(self):
        assert _normalize_text("MemoryBear") == "memorybear"

    def test_strips_punctuation(self):
        assert _normalize_text("Hello, World!") == "hello world"

    def test_collapses_whitespace(self):
        assert _normalize_text("  a \t b\n\nc  ") == "a b c"

    def test_keeps_chinese_characters(self):
        assert _normalize_text("记忆熊，你好！") == "记忆熊 你好"

    def test_none_returns_empty_string(self):
        assert _normalize_text(None) == ""

    def test_empty_string_returns_empty_string(self):
        assert _normalize_text("") == ""

    def test_only_punctuation_returns_empty_string(self):
        assert _normalize_text("!!! ???") == ""


class TestTokenize:
    def test_english_words(self):
        assert _tokenize("Memory Bear") == ["memory", "bear"]

    def test_numbers_are_tokens(self):
        assert _tokenize("version 42") == ["version", "42"]

    def test_chinese_run_is_one_token(self):
        assert _tokenize("记忆熊") == ["记忆熊"]

    def test_mixed_chinese_and_english(self):
        assert _tokenize("MemoryBear 记忆熊 v0.5") == ["memorybear", "记忆熊", "v0", "5"]

    def test_chinese_split_by_space(self):
        assert _tokenize("记忆 熊") == ["记忆", "熊"]

    def test_empty_and_none(self):
        assert _tokenize("") == []
        assert _tokenize(None) == []


class TestJaccard:
    def test_identical_tokens(self):
        assert _jaccard(["a", "b"], ["a", "b"]) == 1.0

    def test_order_and_duplicates_are_ignored(self):
        assert _jaccard(["a", "b", "a"], ["b", "a"]) == 1.0

    def test_disjoint_tokens(self):
        assert _jaccard(["a", "b"], ["c", "d"]) == 0.0

    def test_partial_overlap(self):
        assert _jaccard(["a", "b", "c"], ["b", "c", "d"]) == pytest.approx(0.5)

    def test_both_empty(self):
        assert _jaccard([], []) == 0.0

    def test_one_empty(self):
        assert _jaccard(["a"], []) == 0.0
        assert _jaccard([], ["a"]) == 0.0


class TestCosineSimilarity:
    def test_identical_vectors(self):
        assert cosine_similarity([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)

    def test_scaled_vector_is_still_one(self):
        assert cosine_similarity([1.0, 2.0], [2.0, 4.0]) == pytest.approx(1.0)

    def test_orthogonal_vectors(self):
        assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)

    def test_opposite_vectors(self):
        assert cosine_similarity([1.0, 1.0], [-1.0, -1.0]) == pytest.approx(-1.0)

    def test_known_angle(self):
        assert cosine_similarity([1.0, 0.0], [1.0, 1.0]) == pytest.approx(math.sqrt(2) / 2)

    def test_mismatched_lengths(self):
        assert cosine_similarity([1.0, 2.0], [1.0, 2.0, 3.0]) == 0.0

    def test_empty_vectors(self):
        assert cosine_similarity([], []) == 0.0
        assert cosine_similarity([1.0], []) == 0.0
        assert cosine_similarity([], [1.0]) == 0.0

    def test_zero_norm_vector(self):
        assert cosine_similarity([0.0, 0.0], [1.0, 2.0]) == 0.0
        assert cosine_similarity([1.0, 2.0], [0.0, 0.0]) == 0.0
