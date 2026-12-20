"""Lightweight adaptive noise-floor amplitude VAD (zero ML preload).

Tracks the ambient noise floor with an exponential moving average and requires
either sustained energy or a strong spike before declaring speech so brief
keyboard clicks or steady fan hum do not keep resetting the silence timer.
"""

from __future__ import annotations

# (noise-floor multiplier, minimum int16 mean-abs threshold) per sensitivity 1..5
_SENSITIVITY_PROFILES: dict[int, tuple[float, float]] = {
    1: (4.5, 420.0),
    2: (3.6, 320.0),
    3: (2.8, 220.0),
    4: (2.2, 160.0),
    5: (1.7, 110.0),
}
# Cap tracked ambient noise so speaking immediately on hotkey press never
# poisons the floor estimate.
_MAX_NOISE_FLOOR = 1200.0


class AdaptiveAmplitudeVAD:
    """Zero-dependency adaptive noise-floor VAD with click-spike rejection."""

    def __init__(self, calibration_chunks: int = 5) -> None:
        self._calibration_chunks = max(1, int(calibration_chunks))
        self.reset()

    def reset(self) -> None:
        """Reset noise floor and speech hangover state for a new recording."""
        self._chunks_seen = 0
        self._noise_floor = 0.0
        self._active_streak = 0

    @property
    def noise_floor(self) -> float:
        """Current estimated ambient noise floor in int16 mean-absolute units."""
        return self._noise_floor

    def threshold_for(self, sensitivity: int) -> float:
        """Compute current speech threshold from the tracked noise floor."""
        try:
            sens = max(1, min(5, int(sensitivity)))
        except (TypeError, ValueError):
            sens = 3
        multiplier, min_floor = _SENSITIVITY_PROFILES[sens]
        return max(min_floor, self._noise_floor * multiplier)

    def process_volume(self, volume: float, sensitivity: int = 3) -> tuple[bool, float]:
        """Classify one chunk's mean-absolute int16 amplitude as speech or silence.

        Returns ``(is_speech, current_threshold)``.
        """
        level = max(0.0, float(volume))
        self._chunks_seen += 1

        if self._chunks_seen <= self._calibration_chunks:
            sample = min(level, _MAX_NOISE_FLOOR)
            if self._chunks_seen == 1:
                self._noise_floor = sample
            else:
                self._noise_floor = 0.6 * self._noise_floor + 0.4 * sample
            # Still allow clearly loud speech during calibration.
            threshold = self.threshold_for(sensitivity)
            if level >= threshold * 1.35:
                self._active_streak += 1
                return True, threshold
            self._active_streak = 0
            return False, threshold

        threshold = self.threshold_for(sensitivity)

        if level >= threshold:
            self._active_streak += 1
            # Strong speech triggers immediately; borderline noise needs 2 consecutive chunks.
            if self._active_streak >= 2 or level >= threshold * 1.8:
                return True, threshold
            return False, threshold

        self._active_streak = 0
        # Adapt floor downward quickly and upward slowly while quiet.
        sample = min(level, _MAX_NOISE_FLOOR)
        if sample < self._noise_floor:
            self._noise_floor = 0.80 * self._noise_floor + 0.20 * sample
        else:
            self._noise_floor = 0.96 * self._noise_floor + 0.04 * sample
        return False, threshold
