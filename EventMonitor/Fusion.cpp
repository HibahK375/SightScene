
#include "Fusion.h"
#include "config.h"

// Remembers the latest result from each modality so fusion can be
// re-evaluated whenever either side updates.
static bool haveAudio = false;
static bool haveIMU = false;
static AudioAnomalyResult lastAudio;
static IMUAnomalyResult lastIMU;

void fusionInit() {
  haveAudio = false;
  haveIMU = false;
}

const char *eventLevelName(EventLevel level) {
  switch (level) {
    case EVENT_STRONG:   return "STRONG";
    case EVENT_MODERATE: return "MODERATE";
    case EVENT_WEAK:     return "WEAK";
    default:             return "none";
  }
}

FusedEvent fusionUpdate(const AudioAnomalyResult *audioResult,
                        const IMUAnomalyResult *imuResult) {
  if (audioResult) {
    lastAudio = *audioResult;
    haveAudio = true;
  }

  if (imuResult) {
    lastIMU = *imuResult;
    haveIMU = true;
  }

  uint32_t now = millis();
  FusedEvent out{};

  out.audioContributed =
      haveAudio &&
      (uint32_t)(now - lastAudio.timestampMs) <= FUSION_STALE_MS;

  out.imuContributed =
      haveIMU &&
      (uint32_t)(now - lastIMU.timestampMs) <= FUSION_STALE_MS;

  bool audioAnomaly =
      out.audioContributed && lastAudio.isAnomaly;

  bool imuAnomaly =
      out.imuContributed && lastIMU.isAnomaly;

  out.audioZ = out.audioContributed ? lastAudio.maxAbsZ : 0.0f;
  out.imuZ = out.imuContributed ? lastIMU.maxAbsZ : 0.0f;

  // Use the timestamp of the latest contributing anomaly.
  uint32_t eventTs = now;

  if (audioAnomaly && imuAnomaly) {
    eventTs =
        (int32_t)(lastAudio.timestampMs -
                  lastIMU.timestampMs) > 0
            ? lastAudio.timestampMs
            : lastIMU.timestampMs;
  } else if (audioAnomaly) {
    eventTs = lastAudio.timestampMs;
  } else if (imuAnomaly) {
    eventTs = lastIMU.timestampMs;
  }

  out.timestampMs = eventTs;

  const float audioModerateZ =
      Z_SCORE_THRESHOLD * FUSION_STRONG_Z_MULTIPLIER;

  // Check whether both anomalies occurred close together.
  uint32_t deltaMs = 0;

  if (audioAnomaly && imuAnomaly) {
    deltaMs = (uint32_t)(lastAudio.timestampMs -
                         lastIMU.timestampMs);

    if ((int32_t)(lastAudio.timestampMs -
                  lastIMU.timestampMs) < 0) {
      deltaMs = (uint32_t)(lastIMU.timestampMs -
                           lastAudio.timestampMs);
    }
  }

  bool coincident =
      audioAnomaly &&
      imuAnomaly &&
      deltaMs <= FUSION_COINCIDENCE_MS;

  // STRONG: both sensors detect sufficiently large,
  // coincident anomalies.
  const float strongAudioZ =
      Z_SCORE_THRESHOLD * 2.5f;

  const float strongIMUZ =
      Z_SCORE_THRESHOLD * 3.0f;

  if (coincident &&
      out.audioZ > strongAudioZ &&
      out.imuZ > strongIMUZ) {
    out.level = EVENT_STRONG;
  }
  // MODERATE: high-confidence audio-only anomaly.
  else if (audioAnomaly &&
           out.audioZ > audioModerateZ) {
    out.level = EVENT_MODERATE;
  }
  // WEAK: any remaining single-sensor anomaly,
  // including IMU-only taps.
  else if (audioAnomaly || imuAnomaly) {
    out.level = EVENT_WEAK;
  }
  else {
    out.level = EVENT_NONE;
  }

  return out;
}
