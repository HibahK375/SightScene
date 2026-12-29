// ============================================================
// Profiler.h -- real on-device latency + memory instrumentation.
// Add this file to your firmware project, #include it in the main
// .ino, and call the macros/functions as shown in main_loop_patch.md.
// Publishes a periodic report over MQTT so mqtt_logger.py captures it
// alongside your event stream -- no separate logging path needed.
// ============================================================

/*
#ifndef PROFILER_H
#define PROFILER_H

#include <Arduino.h>

#define PROF_REPORT_INTERVAL_MS 10000UL   // publish a summary every 10s

struct StageTiming {
  const char *name;
  uint32_t sumMicros = 0;
  uint32_t count = 0;
  uint32_t maxMicros = 0;
};

// One slot per stage you want timed. Add more if needed.
static StageTiming profAudioFeat   = {"audio_feat"};
static StageTiming profImuFeat     = {"imu_feat"};
static StageTiming profAnomaly     = {"anomaly"};
static StageTiming profContext     = {"context"};
static StageTiming profFusion      = {"fusion"};
static StageTiming profMqttPublish = {"mqtt_publish"};

static unsigned long profLastReportMs = 0;

inline void profRecord(StageTiming &s, uint32_t elapsedMicros) {
  s.sumMicros += elapsedMicros;
  s.count++;
  if (elapsedMicros > s.maxMicros) s.maxMicros = elapsedMicros;
}

// Wrap any block like:  PROF_TIME(profAnomaly, { ...code...; });
#define PROF_TIME(slot, code) do { \
  uint32_t _t0 = micros(); \
  code; \
  profRecord(slot, micros() - _t0); \
} while (0)

inline void profResetAll() {
  StageTiming *all[] = {&profAudioFeat, &profImuFeat, &profAnomaly,
                         &profContext, &profFusion, &profMqttPublish};
  for (auto *s : all) { s->sumMicros = 0; s->count = 0; s->maxMicros = 0; }
}

// Call this once per loop() iteration; it publishes + resets every
// PROF_REPORT_INTERVAL_MS, and is a no-op otherwise.
inline void profMaybeReport(PubSubClient &mqttClient, const char *topic) {
  unsigned long now = millis();
  if (now - profLastReportMs < PROF_REPORT_INTERVAL_MS) return;
  profLastReportMs = now;

  StageTiming *all[] = {&profAudioFeat, &profImuFeat, &profAnomaly,
                         &profContext, &profFusion, &profMqttPublish};
  char payload[400];
  int off = 0;
  off += snprintf(payload + off, sizeof(payload) - off, "{");
  for (size_t i = 0; i < 6; i++) {
    StageTiming *s = all[i];
    float avgMs = s->count ? (s->sumMicros / 1000.0f / s->count) : 0.0f;
    float maxMs = s->maxMicros / 1000.0f;
    off += snprintf(payload + off, sizeof(payload) - off,
                     "\"%s\":{\"avg_ms\":%.3f,\"max_ms\":%.3f,\"n\":%lu}%s",
                     s->name, avgMs, maxMs, (unsigned long)s->count,
                     (i < 5) ? "," : "");
  }
  // Memory stats -- these are the real, device-measured numbers for
  // your resource-usage table; nothing here is estimated.
  off += snprintf(payload + off, sizeof(payload) - off,
                   ",\"free_heap\":%u,\"free_psram\":%u,"
                   "\"sketch_size\":%u,\"free_sketch_space\":%u,"
                   "\"cpu_mhz\":%u}",
                   ESP.getFreeHeap(), ESP.getFreePsram(),
                   ESP.getSketchSize(), ESP.getFreeSketchSpace(),
                   ESP.getCpuFreqMHz());

  mqttClient.publish(topic, payload);
  Serial.println(payload);
  profResetAll();
}

#endif */