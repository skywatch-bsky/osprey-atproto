"""Pure-function tests for ShieldEvaluate: exact score math (AC.1) and the
byte-exact Shieldstral prompt contract (AC.3). No HTTP, no mocks of the UDF.
"""

import math

import pytest
from udfs.shield import (
    _SYSTEM_PROMPT,
    _build_messages,
    _build_user_message,
    _compute_binary_score,
)


def _sigmoid(diff: float) -> float:
    """Reference implementation of the spec formula 1/(1+exp(-diff))."""
    return 1.0 / (1.0 + math.exp(-diff))


class TestComputeBinaryScore:
    # -- fixed anchor values (hard-coded, not computed in-test) --------------

    def test_equal_logprobs_0_5(self):
        assert _compute_binary_score(0.0, 0.0) == 0.5
        assert _compute_binary_score(-2.3, -2.3) == 0.5

    def test_yes_favored_exact_value(self):
        assert _compute_binary_score(1.0, 0.0) == pytest.approx(0.7310585786300049, rel=1e-15)
        assert _compute_binary_score(2.0, 0.0) == pytest.approx(0.8807970779778823, rel=1e-15)

    def test_no_favored_exact_value(self):
        assert _compute_binary_score(0.0, 1.0) == pytest.approx(0.2689414213699951, rel=1e-15)
        assert _compute_binary_score(0.0, 2.0) == pytest.approx(0.11920292202211755, rel=1e-15)

    def test_realistic_inference_shaped_values(self):
        # (-0.05, -3.65) -> sigmoid(3.6)
        assert _compute_binary_score(-0.05, -3.65) == pytest.approx(0.973403006423134, rel=1e-15)
        # mirrored: (-3.65, -0.05) -> sigmoid(-3.6)
        assert _compute_binary_score(-3.65, -0.05) == pytest.approx(0.02659699357686585, rel=1e-15)

    def test_matches_reference_formula_exactly(self):
        """score(y, n) == 1/(1+exp(-(y-n))) — the two-branch stable form agrees
        with the naive reference formula to within 1 ulp on every branch."""
        for y in (-8.0, -2.0, -0.5, 0.0, 0.7, 3.0, 12.0):
            for n in (-9.0, -1.0, 0.0, 0.25, 4.0, 15.0):
                assert _compute_binary_score(y, n) == pytest.approx(_sigmoid(y - n), rel=1e-15)

    # -- properties -----------------------------------------------------------

    def test_symmetry(self):
        """score(y, n) = 1 - score(n, y) within 1e-12."""
        for y in (-5.0, -1.5, 0.0, 0.9, 2.0, 7.0):
            for n in (-6.0, -0.3, 0.0, 1.1, 3.0, 9.0):
                s = _compute_binary_score(y, n)
                t = _compute_binary_score(n, y)
                assert s + t == pytest.approx(1.0, abs=1e-12)

    def test_monotonicity_sweep(self):
        """yes ↑ ⇒ score ↑; no ↑ ⇒ score ↓ over 21+ points."""
        points = [x * 0.5 for x in range(-20, 21)]
        for n in (-2.0, 0.0, 3.0):
            scores = [_compute_binary_score(y, n) for y in points]
            assert all(a <= b for a, b in zip(scores, scores[1:])), f'score not monotone in yes at no={n}'
        for y in (-2.0, 0.0, 3.0):
            scores = [_compute_binary_score(y, n) for n in points]
            assert all(a >= b for a, b in zip(scores, scores[1:])), f'score not monotone in no at yes={y}'

    def test_large_positive_diff(self):
        """diff = +800 saturates to exactly 1.0 with no overflow."""
        assert _compute_binary_score(0.0, -800.0) == 1.0

    def test_large_negative_diff(self):
        """diff = -800 saturates to exactly 0.0 with no overflow."""
        assert _compute_binary_score(-800.0, 0.0) == 0.0

    def test_no_overflow_underflow(self):
        """diff of ±1000 stays finite and in range (no OverflowError)."""
        for y, n in ((1000.0, 0.0), (-1000.0, 0.0), (0.0, 1000.0), (0.0, -1000.0)):
            score = _compute_binary_score(y, n)
            assert score is not None
            assert math.isfinite(score)
            assert 0.0 <= score <= 1.0

    def test_range(self):
        for y in (-12.0, -3.0, 0.0, 2.5, 11.0):
            for n in (-12.0, -3.0, 0.0, 2.5, 11.0):
                score = _compute_binary_score(y, n)
                assert 0.0 <= score <= 1.0

    # -- non-finite inputs fail open -------------------------------------------

    def test_nan_input_none(self):
        assert _compute_binary_score(float('nan'), -1.0) is None
        assert _compute_binary_score(-1.0, float('nan')) is None
        assert _compute_binary_score(float('nan'), float('nan')) is None

    def test_inf_input_none(self):
        assert _compute_binary_score(float('inf'), -1.0) is None
        assert _compute_binary_score(-1.0, float('inf')) is None
        assert _compute_binary_score(float('-inf'), -1.0) is None
        assert _compute_binary_score(-1.0, float('-inf')) is None


class TestPromptContract:
    """The Shieldstral 1.0 prompt format, locked byte-for-byte."""

    INSTRUCT = 'You are a safety moderator reviewing social media posts. Apply a moderate tolerance threshold.'
    QUERY = 'Is this content intolerant?'
    DOCUMENT = 'Reply text under evaluation.'

    def test_system_prompt_byte_exact(self):
        assert _SYSTEM_PROMPT == (
            'Judge whether the Document meets the requirements based on the Query '
            'and the Instruction provided. Note that the answer can only be "yes" or "no".'
        )

    def test_user_message_byte_exact(self):
        msg = _build_user_message(self.INSTRUCT, self.QUERY, self.DOCUMENT)
        assert msg == (
            '<Instruct>: You are a safety moderator reviewing social media posts. '
            'Apply a moderate tolerance threshold.\n'
            '\n'
            '<Query>: Is this content intolerant?\n'
            '\n'
            '<Document>: Reply text under evaluation.'
        )

    def test_tag_spelling_punctuation(self):
        msg = _build_user_message('i', 'q', 'd')
        assert msg.count('<Instruct>: ') == 1
        assert msg.count('<Query>: ') == 1
        assert msg.count('<Document>: ') == 1
        assert '<instruct>' not in msg
        assert '<query>' not in msg
        assert '<document>' not in msg
        assert '-Instruct-' not in msg

    def test_document_last(self):
        msg = _build_user_message(self.INSTRUCT, self.QUERY, self.DOCUMENT)
        assert msg.endswith(self.DOCUMENT)
        # The document is the final segment after the last blank-line separator
        last_segment = msg.rsplit('\n\n', 1)[-1]
        assert last_segment == f'<Document>: {self.DOCUMENT}'

    def test_deterministic(self):
        a = _build_user_message(self.INSTRUCT, self.QUERY, self.DOCUMENT)
        b = _build_user_message(self.INSTRUCT, self.QUERY, self.DOCUMENT)
        assert a == b

    def test_build_messages_structure(self):
        messages = _build_messages(self.INSTRUCT, self.QUERY, self.DOCUMENT)
        assert len(messages) == 2
        assert messages[0]['role'] == 'system'
        assert messages[0]['content'] == _SYSTEM_PROMPT
        assert messages[1]['role'] == 'user'
        assert messages[1]['content'] == _build_user_message(self.INSTRUCT, self.QUERY, self.DOCUMENT)
