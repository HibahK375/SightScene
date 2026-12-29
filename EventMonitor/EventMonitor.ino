
#include <string.h>
#include "config.h"
#include "AudioCapture.h"
#include "IMUCapture.h"
#include "feature_extraction.h"
#include "AnomalyDetector.h"
#include "Fusion.h"
#include "MQTTClient.h"
#include "ContextModifier.h"
#include "EventHistory.h"
#include "Alert.h"

// ---------------- Debug switches (set to 0 to silence) ----------------
#define DEBUG_FEATURES               1    // raw feature + z lines for every window
#define DEBUG_FEATURES_ONLY_ELEVATED 0    // 1 = only print when max |z| > FUSION_ELEVATED_Z
#define DEBUG_BASELINES              1    // baseline dump + IMU liveness every 5 s
#define DEBUG_SLOW_LOOP_MS           150  // only print loop timing if a pass takes longer
#define DEBUG_PERIOD_MS              5000

// LED/buzzer shows the strongest level seen in the last ALERT_HOLD_MS, so one
// movement gives one steady colour instead of flickering between levels.
#define ALERT_HOLD_MS                3000

static int16_t audioBuf[AUDIO_CHUNK_SAMPLES];
static uint32_t lastIMUReadMs = 0;

// Only a new STRONG (dual-sensor-confirmed) event counts toward recurrence.
// A sustained STRONG event is recorded only once.
static EventLevel lastRecordedLevel = EVENT_NONE;

static void maybeRecordEvent(const FusedEvent &fe) {
  if (fe.level == EVENT_STRONG && lastRecordedLevel != EVENT_STRONG) {
    eventHistoryRecord(fe.timestampMs);
  }
  lastRecordedLevel = fe.level;
}

// ---------------- Alert hold ----------------
static EventLevel heldLevel = EVENT_NONE;
static uint32_t heldUntil = 0;

static int levelRank(EventLevel l) {
  const char *n = eventLevelName(l);
  if (strcasecmp(n, "STRONG") == 0)   return 3;
  if (strcasecmp(n, "MODERATE") == 0) return 2;
  if (strcasecmp(n, "WEAK") == 0)     return 1;
  return 0;
}

static void alertHeld(EventLevel lvl) {
  uint32_t now = millis();
  int r = levelRank(lvl);
  if (r > 0 && (r >= levelRank(heldLevel) || now >= heldUntil)) {
    heldLevel = lvl;
    heldUntil = now + ALERT_HOLD_MS;
  }
  if (now >= heldUntil) heldLevel = EVENT_NONE;
  alertOnEvent(heldLevel);
}

// ---------------- Debug state ----------------
static uint32_t audioWindows = 0;
static uint32_t imuWindows = 0;
static uint32_t lastDebugMs = 0;
static uint32_t imuSamplesSinceDebug = 0;
static float imuMagMin = 1e9f, imuMagMax = -1e9f;

static bool audioCal() { return !anomalyDetectorAudioArmed(); }
static bool imuCal()   { return !anomalyDetectorIMUArmed(); }

static void debugPeriodic() {
#if DEBUG_BASELINES
  uint32_t now = millis();
  if (now - lastDebugMs < DEBUG_PERIOD_MS) return;
  float secs = (now - lastDebugMs) / 1000.0f;
  lastDebugMs = now;

  Serial.println("------------------------------------------------");
  Serial.printf("STATE audio=%s imu=%s  audioWin=%lu imuWin=%lu%s\n",
                audioCal() ? "CALIBRATING" : "ARMED",
                imuCal()   ? "CALIBRATING" : "ARMED",
                (unsigned long)audioWindows, (unsigned long)imuWindows,
                (audioCal() || imuCal()) ? "  (keep still & quiet)" : "");
  Serial.printf("IMU   rate=%.1f Hz (target %d)  accelMag min=%.4f max=%.4f%s\n",
                imuSamplesSinceDebug / secs, IMU_SAMPLE_HZ, imuMagMin, imuMagMax,
                (imuSamplesSinceDebug > 0 && imuMagMax - imuMagMin < 1e-4f)
                    ? "  <-- FLAT: IMU looks stuck" : "");
  anomalyDetectorDebugPrint();
  Serial.println("------------------------------------------------");

  imuSamplesSinceDebug = 0;
  imuMagMin = 1e9f;
  imuMagMax = -1e9f;
#endif
}

void setup() {
  Serial.begin(SERIAL_BAUD);
  delay(500);
  Serial.println("FW: baseline-v4 (clamped baseline + alert hold + non-blocking MQTT retry)");

  alertInit();                     // LED/buzzer self-test at boot

  audioCaptureInit();
  imuCaptureInit();
  featureExtractionInit();
  anomalyDetectorInit();
  fusionInit();
  mqttInit();
  contextModifierInit(); // needs WiFi, which mqttInit() just connected

  lastDebugMs = millis();
  Serial.println("EnvironmentalEventMonitor running - publishing to MQTT");
}

void loop() {
  alertUpdate();

  uint32_t loopStart = millis();
  mqttLoop();
  uint32_t mqttLoopDone = millis();

  // ---- IMU ----
  uint32_t now = millis();
  if (now - lastIMUReadMs >= IMU_PERIOD_MS) {
    lastIMUReadMs = now;

    IMUSample imuSample;
    if (imuCaptureRead(imuSample)) {
      float accelMag = sqrt(
        imuSample.accelX * imuSample.accelX +
        imuSample.accelY * imuSample.accelY +
        imuSample.accelZ * imuSample.accelZ
      );

      // liveness tracking for the 5 s debug print
      imuSamplesSinceDebug++;
      if (accelMag < imuMagMin) imuMagMin = accelMag;
      if (accelMag > imuMagMax) imuMagMax = accelMag;

      featureExtractionPushIMU(accelMag, imuSample.timestampMs);

      IMUFeatures imf;
      if (featureExtractionGetIMUFeatures(imf)) {
        IMUAnomalyResult ir = anomalyDetectorUpdateIMU(imf);
        imuWindows++;

        FusedEvent fe = fusionUpdate(nullptr, &ir);
        maybeRecordEvent(fe);
        alertHeld(fe.level);

        mqttPublishIMU(imf, ir);
        mqttPublishEvent(fe);

#if DEBUG_FEATURES
        if (!DEBUG_FEATURES_ONLY_ELEVATED || ir.maxAbsZ > FUSION_ELEVATED_Z) {
          Serial.printf("I#%lu RAW mean=%.4f std=%.4f peak=%.4f rms=%.4f\n",
                        (unsigned long)imuWindows, imf.mean, imf.std,
                        imf.peak, imf.rms);
          Serial.printf("I#%lu Z   mean=%.2f std=%.2f peak=%.2f rms=%.2f | max=%.2f thr=%.2f %s -> %s%s\n",
                        (unsigned long)imuWindows, ir.zMean, ir.zStd, ir.zPeak,
                        ir.zRMS, ir.maxAbsZ,
                        getEffectiveThreshold(Z_SCORE_THRESHOLD),
                        ir.isAnomaly ? "ANOMALY" : "normal",
                        eventLevelName(fe.level),
                        imuCal() ? " [calibrating]" : "");
        }
#endif
      }
    }
  }

  // ---- Audio capture ----
  uint32_t audioTimestamp = 0;
  size_t samplesRead =
      audioCaptureRead(audioBuf, AUDIO_CHUNK_SAMPLES, &audioTimestamp);
  uint32_t audioReadDone = millis();

  featureExtractionPushAudio(audioBuf, samplesRead);

  AudioFeatures af;
  if (featureExtractionGetAudioFeatures(af)) {
    uint32_t featuresDone = millis();

    AudioAnomalyResult ar = anomalyDetectorUpdateAudio(af);
    uint32_t detectorDone = millis();
    audioWindows++;

    FusedEvent fe = fusionUpdate(&ar, nullptr);
    maybeRecordEvent(fe);
    alertHeld(fe.level);
    uint32_t fusionDone = millis();

    mqttPublishAudio(af, ar);
    mqttPublishEvent(fe);
    uint32_t publishDone = millis();

#if DEBUG_FEATURES
    if (!DEBUG_FEATURES_ONLY_ELEVATED || ar.maxAbsZ > FUSION_ELEVATED_Z) {
      Serial.printf("A#%lu RAW rms=%.1f zcr=%.3f cen=%.0f ent=%.3f logFlux=%.2f\n",
                    (unsigned long)audioWindows, af.rms, af.zcr,
                    af.spectralCentroid, af.spectralEntropy,
                    log10f(af.spectralFlux + 1.0f));
      Serial.printf("A#%lu Z   rms=%.2f zcr=%.2f cen=%.2f ent=%.2f flux=%.2f | max=%.2f thr=%.2f %s -> %s%s\n",
                    (unsigned long)audioWindows, ar.zRMS, ar.zZCR, ar.zCentroid,
                    ar.zEntropy, ar.zFlux, ar.maxAbsZ,
                    getEffectiveThreshold(Z_SCORE_THRESHOLD),
                    ar.isAnomaly ? "ANOMALY" : "normal",
                    eventLevelName(fe.level),
                    audioCal() ? " [calibrating]" : "");
    }
#endif

    if (publishDone - loopStart > DEBUG_SLOW_LOOP_MS) {
      Serial.printf(
        "[SLOW AUDIO PASS] read=%lu features=%lu detector=%lu fusion+alert=%lu publish=%lu ms\n",
        (unsigned long)(audioReadDone - loopStart),
        (unsigned long)(featuresDone - audioReadDone),
        (unsigned long)(detectorDone - featuresDone),
        (unsigned long)(fusionDone - detectorDone),
        (unsigned long)(publishDone - fusionDone));
    }
  }

  debugPeriodic();

  uint32_t loopEnd = millis();
  if (loopEnd - loopStart > DEBUG_SLOW_LOOP_MS) {
    Serial.printf("[SLOW LOOP] mqttLoop=%lu ms total=%lu ms\n",
                  (unsigned long)(mqttLoopDone - loopStart),
                  (unsigned long)(loopEnd - loopStart));
  }
}
