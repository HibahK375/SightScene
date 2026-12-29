#include "AnomalyDetector.h"
#include "config.h"
#include "ContextModifier.h"

// ============================================================
// Per-feature baseline
//  - Warm-up: exact running mean/variance (Welford), skipping outlier windows
//    (a shake or clap during calibration extends it instead of poisoning it).
//  - On warm-up completion: the sd floor is raised to SD_FLOOR_FRAC * warm-up sd
//    if that is larger than the fixed floor (raise-only, never lowers it).
//  - After warm-up: EMA. Unusual windows are clamped and learned slowly, with an
//    escape hatch so a genuine new "normal" is eventually absorbed.
// ============================================================
struct EMAStat {
  float mean, variance, m2;
  float minSd;         // fixed absolute floor (set in init)
  float floorSd;       // effective floor = max(minSd, learned floor)
  uint32_t count;      // windows learned from
  uint32_t warmup;     // windows needed before z is trusted
  uint32_t frozenRun;  // consecutive "unusual" windows after warm-up
  uint32_t rejected;   // outlier windows skipped during warm-up
};

static void emaStatInit(EMAStat &s, float minSd, uint32_t warmup) {
  s.mean = 0; s.variance = 0; s.m2 = 0;
  s.minSd = minSd;
  s.floorSd = minSd;
  s.count = 0; s.warmup = warmup;
  s.frozenRun = 0; s.rejected = 0;
}

static bool statReady(const EMAStat &s) { return s.count >= s.warmup; }

static float statSd(const EMAStat &s) {
  return fmaxf(sqrtf(s.variance), s.floorSd);
}

// Returns z of x against the PRE-update baseline, then updates the baseline.
// Returns 0 during warm-up (z-scores aren't trusted yet).
static float emaStatUpdateAndZScore(EMAStat &s, float x) {
  // ---- Warm-up: exact mean/variance, skipping outliers ----
  if (s.count < s.warmup) {
    if (s.count >= WARMUP_MIN_BEFORE_REJECT && s.rejected < WARMUP_MAX_REJECTS) {
      if (fabsf(x - s.mean) / statSd(s) > WARMUP_REJECT_Z) {
        s.rejected++;
        return 0.0f;                 // don't learn from it
      }
    }
    s.count++;
    float d = x - s.mean;
    s.mean += d / (float)s.count;
    s.m2 += d * (x - s.mean);
    s.variance = (s.count > 1) ? s.m2 / (float)(s.count - 1) : 0.0f;

    if (s.count == s.warmup) {       // warm-up just finished: learn the floor
      float learned = SD_FLOOR_FRAC * sqrtf(s.variance);
      s.floorSd = fmaxf(s.minSd, learned);   // raise-only
    }
    return 0.0f;
  }

  // ---- Normal operation ----
  float sd = statSd(s);
  float z = (x - s.mean) / sd;

  float alpha = EMA_ALPHA;
  float xl = x;                      // value the baseline learns from
  if (fabsf(z) > FREEZE_Z) {
    if (s.frozenRun < FREEZE_ESCAPE_WINDOWS) {
      alpha = EMA_ALPHA_ANOMALY;     // unusual: barely learn from it...
      xl = s.mean + copysignf(FREEZE_Z * sd, z);   // ...and clamp the outlier so a
                                                   // clap can't blow up the variance
      s.frozenRun++;
    }
    // else: unusual for too long -> treat as the new normal, learn at full rate
  } else {
    s.frozenRun = 0;
  }

  float diff = xl - s.mean;
  s.mean += alpha * diff;
  s.variance = (1.0f - alpha) * (s.variance + alpha * diff * diff);
  s.count++;
  return z;
}

// ============================================================
// Event decision: persistence + hysteresis, one state per modality.
// triggerZ is the z that is ALLOWED to trigger an event:
//   - audio: max(|zRMS|, |zFlux|)   (energy features only, if AUDIO_TRIGGER_ENERGY_ONLY)
//   - IMU:   max over all four IMU features
// thr is the effective threshold, computed ONCE per window by the caller
// (getEffectiveThreshold() prints a [CONTEXT] line every time it is called).
// ============================================================
struct DetState {
  uint8_t  streak;       // consecutive candidate windows so far
  bool     active;       // currently inside a confirmed anomaly
  uint32_t suppressed;   // single-window blips that never repeated (for debugging)
};

static DetState audioDet = {0, false, 0};
static DetState imuDet   = {0, false, 0};
static uint32_t audioShapeIgnored = 0;   // windows where only spectral-shape features were high

static bool confirmAnomaly(DetState &d, float triggerZ, float thr) {
  float exitZ = thr * ANOMALY_EXIT_RATIO;

  // Hysteresis: once active, stay active until z falls clearly below the threshold.
  if (d.active) {
    if (triggerZ > exitZ) return true;
    d.active = false;
    d.streak = 0;
    return false;
  }

  if (triggerZ <= thr) {
    if (d.streak > 0) d.suppressed++;   // a candidate appeared but did not repeat: it was a blip
    d.streak = 0;
    return false;
  }

  // Very large events are confirmed at once (no extra latency for real shakes/claps).
  if (triggerZ > thr * ANOMALY_IMMEDIATE_MULT) {
    d.active = true;
    d.streak = ANOMALY_CONFIRM_WINDOWS;
    return true;
  }

  // Normal-strength events must repeat in consecutive windows.
  d.streak++;
  if (d.streak >= ANOMALY_CONFIRM_WINDOWS) {
    d.active = true;
    return true;
  }
  return false;
}

static float maxAbsArr(const float *z, int n) {
  float m = 0;
  for (int i = 0; i < n; i++) m = fmaxf(m, fabsf(z[i]));
  return m;
}

// ---------------- Audio: 5 stats, one per feature ----------------
static EMAStat statRMS, statZCR, statCentroid, statEntropy, statFlux;
static uint32_t audioWindowCount = 0;

// ---------------- IMU: 4 stats, one per feature ----------------
static EMAStat statIMUMean, statIMUStd, statIMUPeak, statIMURMS;
static uint32_t imuWindowCount = 0;

bool anomalyDetectorAudioArmed() { return statReady(statRMS); }
bool anomalyDetectorIMUArmed()   { return statReady(statIMUStd); }

void anomalyDetectorInit() {
  const uint32_t wa = WARMUP_WINDOWS_AUDIO, wi = WARMUP_WINDOWS_IMU;

  // Fixed floors (STARTING VALUES). After warm-up each may be raised, never lowered.
  emaStatInit(statRMS,      3.0f,  wa);
  emaStatInit(statZCR,      0.01f, wa);
  emaStatInit(statCentroid, 60.0f, wa);
  emaStatInit(statEntropy,  0.10f, wa);
  emaStatInit(statFlux,     0.15f, wa);   // flux is log10-scaled, see below

  emaStatInit(statIMUMean,  0.01f, wi);
  emaStatInit(statIMUStd,   0.01f, wi);
  emaStatInit(statIMUPeak,  0.02f, wi);
  emaStatInit(statIMURMS,   0.02f, wi);

  audioWindowCount = 0;
  imuWindowCount = 0;
  audioDet = {0, false, 0};
  imuDet   = {0, false, 0};
  audioShapeIgnored = 0;

  Serial.printf("DETECTOR v6: base thr=%.1f, audio energy-only trigger=%d, confirm=%d windows\n",
                (double)Z_SCORE_THRESHOLD, (int)AUDIO_TRIGGER_ENERGY_ONLY,
                (int)ANOMALY_CONFIRM_WINDOWS);
}

AudioAnomalyResult anomalyDetectorUpdateAudio(const AudioFeatures &af) {
  AudioAnomalyResult r{};
  r.timestampMs = af.timestampMs;

  audioWindowCount++;
  if (audioWindowCount <= DISCARD_WINDOWS) return r;   // startup transient: ignore

  static bool wasArmed = false;

  r.zRMS      = emaStatUpdateAndZScore(statRMS, af.rms);
  r.zZCR      = emaStatUpdateAndZScore(statZCR, af.zcr);
  r.zCentroid = emaStatUpdateAndZScore(statCentroid, af.spectralCentroid);
  r.zEntropy  = emaStatUpdateAndZScore(statEntropy, af.spectralEntropy);
  r.zFlux     = emaStatUpdateAndZScore(statFlux, log10f(af.spectralFlux + 1.0f));

  float z[5] = { r.zRMS, r.zZCR, r.zCentroid, r.zEntropy, r.zFlux };
  r.maxAbsZ = maxAbsArr(z, 5);   // reported to MQTT/dashboard: max over ALL features

  bool armed = statReady(statRMS);
  if (armed && !wasArmed) Serial.println(">>> AUDIO ARMED <<<");
  wasArmed = armed;
  if (!armed) { r.isAnomaly = false; return r; }

  float energyZ = fmaxf(fabsf(r.zRMS), fabsf(r.zFlux));
  float shapeZ  = fmaxf(fabsf(r.zZCR), fmaxf(fabsf(r.zCentroid), fabsf(r.zEntropy)));
  float triggerZ = AUDIO_TRIGGER_ENERGY_ONLY ? energyZ : r.maxAbsZ;

  float thr = getEffectiveThreshold(Z_SCORE_THRESHOLD);   // once per window
  if (AUDIO_TRIGGER_ENERGY_ONLY && !audioDet.active && shapeZ > thr && energyZ <= thr)
    audioShapeIgnored++;

  r.isAnomaly = confirmAnomaly(audioDet, triggerZ, thr);
  return r;
}

IMUAnomalyResult anomalyDetectorUpdateIMU(const IMUFeatures &imf) {
  IMUAnomalyResult r{};
  r.timestampMs = imf.timestampMs;

  imuWindowCount++;
  if (imuWindowCount <= DISCARD_WINDOWS) return r;

  static bool wasArmed = false;

  r.zMean = emaStatUpdateAndZScore(statIMUMean, imf.mean);
  r.zStd  = emaStatUpdateAndZScore(statIMUStd, imf.std);
  r.zPeak = emaStatUpdateAndZScore(statIMUPeak, imf.peak);
  r.zRMS  = emaStatUpdateAndZScore(statIMURMS, imf.rms);

  float z[4] = { r.zMean, r.zStd, r.zPeak, r.zRMS };
  r.maxAbsZ = maxAbsArr(z, 4);

  bool armed = statReady(statIMUStd);
  if (armed && !wasArmed) Serial.println(">>> IMU ARMED <<<");
  wasArmed = armed;
  if (!armed) { r.isAnomaly = false; return r; }

  float thr = getEffectiveThreshold(Z_SCORE_THRESHOLD);   // once per window
  r.isAnomaly = confirmAnomaly(imuDet, r.maxAbsZ, thr);
  return r;
}

// Called every ~5 s from main.cpp.
static void printStat(const char *name, const EMAStat &s) {
  Serial.printf("  %-9s n=%-4lu/%-3lu rej=%-2lu mean=%.4f sd=%.4f floor=%.4f (fixed %.4f)\n",
                name, (unsigned long)s.count, (unsigned long)s.warmup,
                (unsigned long)s.rejected, s.mean, statSd(s), s.floorSd, s.minSd);
}

void anomalyDetectorDebugPrint() {
  Serial.println("BASELINES (audio / IMU)");
  printStat("rms", statRMS);           printStat("zcr", statZCR);
  printStat("centroid", statCentroid); printStat("entropy", statEntropy);
  printStat("logflux", statFlux);
  printStat("imuMean", statIMUMean);   printStat("imuStd", statIMUStd);
  printStat("imuPeak", statIMUPeak);   printStat("imuRMS", statIMURMS);
  Serial.printf("  single-window blips suppressed: audio=%lu imu=%lu\n",
                (unsigned long)audioDet.suppressed, (unsigned long)imuDet.suppressed);
  Serial.printf("  shape-only windows ignored (audio): %lu\n",
                (unsigned long)audioShapeIgnored);
}