import pytest

from evaluation import _aggregate, _fuzzy_match, _recall, _salient_words, _word_found


def test_salient_words_normalizes_and_removes_filler() -> None:
    assert _salient_words("Roll back THE PostgreSQL deploy, then scale API!") == {
        "roll",
        "postgresql",
        "deploy",
        "scale",
        "api",
    }


def test_word_found_supports_exact_and_morphological_matches() -> None:
    assert _word_found("deploy", {"deployment"}) is True
    assert _word_found("postgres", {"postgresql"}) is True
    assert _word_found("api", {"api"}) is True
    assert _word_found("api", {"apis"}) is False


@pytest.mark.parametrize(
    ("expected", "produced"),
    [
        ("roll back deploy", "Immediately roll back deploy v2"),
        ("restart postgres database", "Restart the PostgreSQL service"),
    ],
)
def test_fuzzy_match_accepts_substrings_and_word_coverage(expected, produced) -> None:
    assert _fuzzy_match(expected, produced) is True


def test_fuzzy_match_rejects_empty_or_low_coverage_text() -> None:
    assert _fuzzy_match("", "restart database") is False
    assert _fuzzy_match("restart postgres database", "scale web workers") is False


def test_recall_matches_each_expected_item_at_most_once() -> None:
    assert _recall(
        ["restart postgres", "rollback deploy"],
        ["Restart PostgreSQL now"],
    ) == 0.5
    assert _recall([], ["anything"]) == 1.0


def test_aggregate_averages_and_rounds_scores() -> None:
    rows = [
        {
            "severity_correct": True,
            "evidence_recall": 0.333,
            "remediation_overlap": 1.0,
            "recovered": True,
        },
        {
            "severity_correct": False,
            "evidence_recall": 0.666,
            "remediation_overlap": 0.0,
            "recovered": False,
        },
    ]

    assert _aggregate(rows) == {
        "severity_accuracy": 0.5,
        "mean_evidence_recall": 0.5,
        "mean_remediation_overlap": 0.5,
        "recovery_rate": 0.5,
    }


def test_aggregate_empty_input_returns_zeroes() -> None:
    assert _aggregate([]) == {
        "severity_accuracy": 0.0,
        "mean_evidence_recall": 0.0,
        "mean_remediation_overlap": 0.0,
        "recovery_rate": 0.0,
    }
