#include "feature_extraction.h"
#include "config.h"
#include <arduinoFFT.h>

// CHANGE SUMMARY
// Features are now computed over the NEWEST HOP only (HOP_MS = 250 ms), not the
// whole 1 s window. An event therefore shows up at full strength in the first
// hop that contains it, instead of ramping in over ~1 s.
// Spectral features now analyse every FFT frame inside the hop (7 frames) instead
// of a single 32 ms frame, and flux compares ADJACENT frames.
// The 1 s ring buffer is kept (it just serves as storage for the newest hop).

// ---------------- Audio ring buffer (plain array, manual index math) ----------------
static int16_t *audioRing = nullptr;
static size_t audioWriteIdx = 0;
static size_t audioTotalPushed = 0;
static size_t audioHopCounter = 0;
static bool audioWindowReady = false;
static AudioFeatures audioFeaturesOut;

// Previous FFT frame's magnitude spectrum, for spectral flux (adjacent frames).
static float prevMag[AUDIO_FFT_FRAME_SIZE / 2];
static bool havePrevMag = false;

// ---------------- IMU ring buffer (plain array) ----------------
static float imuRing[IMU_WINDOW_SAMPLES];
static size_t imuWriteIdx = 0;
static size_t imuTotalPushed = 0;
static size_t imuHopCounter = 0;
static bool imuWindowReady = false;
static IMUFeatures imuFeaturesOut;

// ---------------- FFT scratch buffers ----------------
static float vReal[AUDIO_FFT_FRAME_SIZE];
static float vImag[AUDIO_FFT_FRAME_SIZE];
static ArduinoFFT<float> fft(vReal, vImag, AUDIO_FFT_FRAME_SIZE, (float)AUDIO_SAMPLE_RATE);

void featureExtractionInit() {
  audioRing = (int16_t *)ps_malloc(AUDIO_WINDOW_SAMPLES * sizeof(int16_t));
  if (!audioRing) {
    Serial.println("PSRAM alloc for audio ring buffer failed - check PSRAM is enabled");
    while (true) delay(1000);
  }
  memset(audioRing, 0, AUDIO_WINDOW_SAMPLES * sizeof(int16_t));
  memset(imuRing, 0, sizeof(imuRing));
}

// ---------------- Audio ----------------

// Runs the FFT on one frame starting at ring index frameStart and returns that
// frame's centroid, entropy and flux (flux is vs. the previous frame analysed,
// which is the adjacent frame because frames are analysed back to back).
static void analyzeFrame(size_t frameStart, float &centroidOut, float &entropyOut, float &fluxOut) {
  for (size_t i = 0; i < AUDIO_FFT_FRAME_SIZE; i++) {
    vReal[i] = (float)audioRing[(frameStart + i) % AUDIO_WINDOW_SAMPLES];
    vImag[i] = 0.0f;
  }
  fft.windowing(FFTWindow::Hamming, FFTDirection::Forward);
  fft.compute(FFTDirection::Forward);
  fft.complexToMagnitude();

  size_t nBins = AUDIO_FFT_FRAME_SIZE / 2;
  double magSum = 0;
  double weightedFreqSum = 0;
  for (size_t k = 0; k < nBins; k++) {
    float freq = (float)k * AUDIO_SAMPLE_RATE / AUDIO_FFT_FRAME_SIZE;
    magSum += vReal[k];
    weightedFreqSum += freq * vReal[k];
  }
  centroidOut = magSum > 0 ? (float)(weightedFreqSum / magSum) : 0.0f;

  double entropy = 0;
  if (magSum > 0) {
    for (size_t k = 0; k < nBins; k++) {
      double p = vReal[k] / magSum;
      if (p > 1e-9) {
        entropy -= p * log2(p);
      }
    }
  }
  entropyOut = (float)entropy;

  double flux = 0;
  if (havePrevMag) {
    for (size_t k = 0; k < nBins; k++) {
      double diff = vReal[k] - prevMag[k];
      flux += diff * diff;
    }
  }
  fluxOut = (float)flux;

  for (size_t k = 0; k < nBins; k++) {
    prevMag[k] = vReal[k];
  }
  havePrevMag = true;
}

void featureExtractionPushAudio(const int16_t *samples, size_t count) {
  for (size_t i = 0; i < count; i++) {
    audioRing[audioWriteIdx] = samples[i];
    audioWriteIdx = (audioWriteIdx + 1) % AUDIO_WINDOW_SAMPLES;
  }
  audioTotalPushed += count;
  audioHopCounter += count;

  if (audioTotalPushed >= AUDIO_HOP_SAMPLES && audioHopCounter >= AUDIO_HOP_SAMPLES) {
    audioHopCounter -= AUDIO_HOP_SAMPLES;

    // Index of the oldest sample of the newest hop.
    size_t hopStart = (audioWriteIdx + AUDIO_WINDOW_SAMPLES - AUDIO_HOP_SAMPLES) % AUDIO_WINDOW_SAMPLES;

    // ---- RMS + ZCR over the newest hop only ----
    double sumSq = 0;
    size_t zeroCrossings = 0;
    int16_t prevSample = audioRing[hopStart];
    for (size_t i = 0; i < AUDIO_HOP_SAMPLES; i++) {
      int16_t s = audioRing[(hopStart + i) % AUDIO_WINDOW_SAMPLES];
      sumSq += (double)s * s;
      if (i > 0 && ((s >= 0) != (prevSample >= 0))) {
        zeroCrossings++;
      }
      prevSample = s;
    }
    audioFeaturesOut.rms = sqrt(sumSq / AUDIO_HOP_SAMPLES);
    audioFeaturesOut.zcr = (float)zeroCrossings / AUDIO_HOP_SAMPLES;

    // ---- Spectral features: every FFT frame inside the hop ----
    // centroid/entropy = mean over frames; flux = MAX over frames, so a short
    // transient in any one frame is not diluted by the quiet frames around it.
    const size_t nFrames = AUDIO_HOP_SAMPLES / AUDIO_FFT_FRAME_SIZE;  // 7 at 250 ms hop
    float centroidSum = 0, entropySum = 0, fluxMax = 0;
    for (size_t f = 0; f < nFrames; f++) {
      size_t frameStart = (hopStart + f * AUDIO_FFT_FRAME_SIZE) % AUDIO_WINDOW_SAMPLES;
      float c, e, fl;
      analyzeFrame(frameStart, c, e, fl);
      centroidSum += c;
      entropySum += e;
      if (fl > fluxMax) fluxMax = fl;
    }
    audioFeaturesOut.spectralCentroid = centroidSum / nFrames;
    audioFeaturesOut.spectralEntropy = entropySum / nFrames;
    audioFeaturesOut.spectralFlux = fluxMax;

    audioFeaturesOut.timestampMs = millis();
    audioWindowReady = true;
  }
}

bool featureExtractionGetAudioFeatures(AudioFeatures &out) {
  if (!audioWindowReady) return false;
  out = audioFeaturesOut;
  audioWindowReady = false;
  return true;
}

// ---------------- IMU ----------------
void featureExtractionPushIMU(float accelMag, uint32_t timestampMs) {
  imuRing[imuWriteIdx] = accelMag;
  imuWriteIdx = (imuWriteIdx + 1) % IMU_WINDOW_SAMPLES;
  imuTotalPushed++;
  imuHopCounter++;

  if (imuTotalPushed >= IMU_HOP_SAMPLES && imuHopCounter >= IMU_HOP_SAMPLES) {
    imuHopCounter -= IMU_HOP_SAMPLES;

    // Newest hop only (25 samples = 250 ms).
    size_t hopStart = (imuWriteIdx + IMU_WINDOW_SAMPLES - IMU_HOP_SAMPLES) % IMU_WINDOW_SAMPLES;

    double sum = 0, sumSq = 0;
    float peak = 0;
    for (size_t i = 0; i < IMU_HOP_SAMPLES; i++) {
      float v = imuRing[(hopStart + i) % IMU_WINDOW_SAMPLES];
      sum += v;
      sumSq += (double)v * v;
      if (fabs(v) > peak) peak = fabs(v);
    }
    float mean = sum / IMU_HOP_SAMPLES;
    float variance = (sumSq / IMU_HOP_SAMPLES) - (mean * mean);
    if (variance < 0) variance = 0;  // guard against float rounding

    imuFeaturesOut.mean = mean;
    imuFeaturesOut.std = sqrt(variance);
    imuFeaturesOut.peak = peak;
    imuFeaturesOut.rms = sqrt(sumSq / IMU_HOP_SAMPLES);
    imuFeaturesOut.timestampMs = timestampMs;
    imuWindowReady = true;
  }
}

bool featureExtractionGetIMUFeatures(IMUFeatures &out) {
  if (!imuWindowReady) return false;
  out = imuFeaturesOut;
  imuWindowReady = false;
  return true;
}