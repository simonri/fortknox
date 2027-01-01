"""Port of src/lib/agent/categorize/__tests__/calibration.test.ts."""

import math

import pytest
from api.agent.categorize.calibration import Calibrator, Sample, band_for, calibrate, expected_calibration_error, fit_isotonic, reliability_by_bucket


def samples_at(confidence: float, accuracy: float, n: int) -> list[Sample]:
  correct = math.floor(accuracy * n + 0.5)
  return [Sample(confidence=confidence, correct=i < correct) for i in range(n)]


def fitted(samples: list[Sample]) -> Calibrator:
  calibrator = fit_isotonic(samples, 200)
  assert calibrator is not None
  return calibrator


class TestReliabilityByBucket:
  def test_reports_empirical_accuracy_per_confidence_bucket(self) -> None:
    buckets = {b.lo: b for b in reliability_by_bucket([*samples_at(0.95, 0.7, 100), *samples_at(0.55, 0.5, 100)], 10)}
    assert buckets[0.9].n == 100
    assert buckets[0.9].accuracy == pytest.approx(0.7, abs=0.005)
    assert buckets[0.5].accuracy == pytest.approx(0.5, abs=0.005)


class TestExpectedCalibrationError:
  def test_is_about_zero_for_a_well_calibrated_corpus(self) -> None:
    assert expected_calibration_error([*samples_at(0.9, 0.9, 100), *samples_at(0.5, 0.5, 100)]) < 0.02

  def test_is_large_for_an_overconfident_corpus(self) -> None:
    assert expected_calibration_error(samples_at(0.95, 0.6, 200)) > 0.3


class TestFitIsotonic:
  def test_returns_none_below_the_minimum_sample_count(self) -> None:
    assert fit_isotonic(samples_at(0.9, 0.9, 50), 200) is None

  def test_learns_to_pull_an_overconfident_score_down(self) -> None:
    calibrator = fitted([*samples_at(0.95, 0.6, 300), *samples_at(0.5, 0.5, 300)])
    assert calibrator.fitted_on == 600
    assert 0.5 < calibrate(0.95, calibrator) < 0.7

  def test_is_monotonic_non_decreasing(self) -> None:
    # Deliberately non-monotonic: the 0.4 samples are right more often than the 0.7 ones.
    calibrator = fitted([*samples_at(0.4, 0.8, 200), *samples_at(0.7, 0.5, 200), *samples_at(0.9, 0.9, 200)])
    values = [calibrate(raw, calibrator) for raw in (0.3, 0.5, 0.7, 0.9)]
    assert values == sorted(values)

  def test_lifts_an_underconfident_score_up(self) -> None:
    assert calibrate(0.55, fitted([*samples_at(0.55, 0.9, 300), *samples_at(0.2, 0.2, 300)])) > 0.8


class TestBandFor:
  def test_never_auto_books_without_a_calibrator(self) -> None:
    assert band_for(0.99, None, amount=100) == "suggest"
    assert band_for(0.6, None) == "review"

  def test_auto_books_a_small_amount_at_high_calibrated_probability(self) -> None:
    assert band_for(0.96, fitted(samples_at(0.96, 0.99, 400)), amount=499) == "auto"

  def test_never_auto_books_a_large_amount_however_confident(self) -> None:
    calibrator = fitted(samples_at(0.96, 0.99, 400))
    assert band_for(0.96, calibrator, amount=50000) == "suggest"
    # A bank row's purchase is negative: the cap is on its size.
    assert band_for(0.96, calibrator, amount=-50000) == "suggest"

  def test_drops_to_review_when_the_calibrated_probability_is_low_even_if_raw_was_high(self) -> None:
    assert band_for(0.95, fitted([*samples_at(0.95, 0.6, 300), *samples_at(0.5, 0.5, 300)]), amount=100) == "review"

  def test_honours_custom_thresholds(self) -> None:
    assert band_for(0.8, fitted(samples_at(0.8, 0.85, 400)), amount=100, auto_threshold=0.8) == "auto"
