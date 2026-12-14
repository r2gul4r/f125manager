#define NOMINMAX
#include <windows.h>
#include "qwen.h"
#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <dxgi1_4.h>
#include <fstream>
#include <iterator>
#include <limits>
#include <memory>
#include <string>
#include <mmsystem.h>
#include <thread>
#include <vector>
double now() {
  LARGE_INTEGER t, f;
  QueryPerformanceCounter(&t);
  QueryPerformanceFrequency(&f);
  return double(t.QuadPart) / f.QuadPart;
}
struct Trial {
  std::vector<short> samples;
  double start{}, firstChunk{}, firstVoice{}, queued{};
  float gain = 1.f;

  static bool emit(const float *pcm, int n, void *user) {
    auto &t = *static_cast<Trial *>(user);
    if (n <= 0)
      return true;
    const double ts = now();
    if (!t.firstChunk)
      t.firstChunk = ts;
    for (int i = 0; i < n; ++i) {
      if (!t.firstVoice && std::fabs(pcm[i]) > 0.00316)
        t.firstVoice = ts;
      t.samples.push_back(short(std::clamp(pcm[i], -1.f, 1.f) * 32767 * t.gain));
    }
    return true;
  }

  bool playComplete(bool waitForRadio) {
    if (waitForRadio) {
      // The worker can play standby while synthesis is running. Once the
      // reply is ready it yields the output device after the clip ends.
      printf("AUDIO 0\n");
      fflush(stdout);
      char go[8]{};
      if (!fgets(go, sizeof(go), stdin) || strcmp(go, "go\n"))
        return false;
    }
    WAVEFORMATEX fmt{WAVE_FORMAT_PCM, 1, 24000, 48000, 2, 16, 0};
    HWAVEOUT output{};
    if (waveOutOpen(&output, WAVE_MAPPER, &fmt, 0, 0, CALLBACK_NULL) != MMSYSERR_NOERROR)
      return false;
    WAVEHDR header{};
    header.lpData = reinterpret_cast<LPSTR>(samples.data());
    header.dwBufferLength = static_cast<DWORD>(samples.size() * sizeof(short));
    bool ok = waveOutPrepareHeader(output, &header, sizeof(header)) == MMSYSERR_NOERROR;
    if (ok) {
      ok = waveOutWrite(output, &header, sizeof(header)) == MMSYSERR_NOERROR;
      if (ok) {
        queued = now();
        const double deadline = queued + samples.size() / 24000. + 3.;
        while (!(header.dwFlags & WHDR_DONE) && now() < deadline)
          Sleep(10);
        if (!(header.dwFlags & WHDR_DONE)) {
          waveOutReset(output);
          ok = false;
        }
      }
      if (waveOutUnprepareHeader(output, &header, sizeof(header)) != MMSYSERR_NOERROR)
        ok = false;
    }
    return waveOutClose(output) == MMSYSERR_NOERROR && ok;
  }
  bool save(const char *file) {
    std::ofstream w(file, std::ios::binary);
    auto put = [&](unsigned n, int bytes) { w.write((char *)&n, bytes); };
    w.write("RIFF", 4);
    put(36 + unsigned(samples.size() * 2), 4);
    w.write("WAVEfmt ", 8);
    put(16, 4);
    put(1, 2);
    put(1, 2);
    put(24000, 4);
    put(48000, 4);
    put(2, 2);
    put(16, 2);
    w.write("data", 4);
    put(unsigned(samples.size() * 2), 4);
    w.write((char *)samples.data(), samples.size() * 2);
    w.close();
    return w.good();
  }
};
int main(int argc, char **argv) {
  const bool customReference = argc == 6 && !strcmp(argv[2], "render-clips");
  if (argc != 3 && !customReference)
    return 2;
  const char *dev = argv[1];
  // The build renders these once, silently. Live turns only play cached audio.
  constexpr const char *standbyLines[] = {
      "I'll check.", "Stand by.", "One moment.", "Let me check.",
      "We're on it.", "Give me a second."};
  const bool renderStandby = !strcmp(argv[2], "standby");
  const bool renderQuick = !strcmp(argv[2], "render-clips");
  const int repeats = renderQuick ? std::numeric_limits<int>::max() :
                      renderStandby ? int(std::size(standbyLines)) : atoi(argv[2]);
  IDXGIFactory1 *factory{};
  IDXGIAdapter3 *nv{};
  if (SUCCEEDED(
          CreateDXGIFactory1(__uuidof(IDXGIFactory1), (void **)&factory))) {
    IDXGIAdapter1 *a{};
    for (UINT i = 0; factory->EnumAdapters1(i, &a) == S_OK; i++) {
      DXGI_ADAPTER_DESC1 desc;
      a->GetDesc1(&desc);
      if (desc.VendorId == 0x10de)
        a->QueryInterface(__uuidof(IDXGIAdapter3), (void **)&nv);
      a->Release();
      if (nv)
        break;
    }
    factory->Release();
  }
  auto mem = [&](DXGI_MEMORY_SEGMENT_GROUP group) {
    DXGI_QUERY_VIDEO_MEMORY_INFO m{};
    return nv && SUCCEEDED(nv->QueryVideoMemoryInfo(0, group, &m))
               ? m.CurrentUsage / 1048576.
               : 0.;
  };
  std::atomic<bool> done{false};
  double peak = 0, shared = 0;
  std::thread watch{[&]() {
    while (!done) {
      peak = std::max(peak, mem(DXGI_MEMORY_SEGMENT_GROUP_LOCAL));
      shared = std::max(shared, mem(DXGI_MEMORY_SEGMENT_GROUP_NON_LOCAL));
      Sleep(50);
    }
  }};
  qt_init_params init;
  qt_init_default_params(&init);
  init.device = dev;
  if (getenv("Q4_DIAGNOSTIC")) {
    init.use_fa = false;
    init.clamp_fp16 = true;
  }
  init.talker_path = "qwen-talker-0.6b-base-Q8_0.gguf";
  init.codec_path = "qwen-tokenizer-12hz-Q8_0.gguf";
  double opened = now();
  auto *ctx = qt_init(&init);
  double loaded = now();
  printf("LOAD %s %.6f %.6f residentMiB %.1f\n", dev, opened, loaded,
         mem(DXGI_MEMORY_SEGMENT_GROUP_LOCAL));
  fflush(stdout);
  int status = 0;
  qt_voice_ref ref{};
  if (ctx) {
    std::ifstream file(customReference ? argv[3] : "bono/reference-100.pcm", std::ios::binary);
    std::vector<char> bytes((std::istreambuf_iterator<char>(file)), {});
    std::vector<float> data(bytes.size() / 2);
    for (size_t i = 0; i < data.size(); i++) {
      short value;
      memcpy(&value, &bytes[2 * i], 2);
      data[i] = value / 32768.f;
    }
    if (data.empty() || qt_extract_voice_ref(ctx, data.data(), int(data.size()),
                                             &ref) != QT_STATUS_OK) {
      fprintf(stderr, "reference failed: %s\n", qt_last_error());
      status = 1;
    }
    printf("REF %s %.6f\n", dev, now());
    fflush(stdout);
  }
  if (!ctx) {
    fprintf(stderr, "%s\n", qt_last_error());
    status = 1;
  }
  // Clip zero is generated by the existing live speaker warm-up.
  for (int i = renderStandby ? 1 : 0; ctx && !status && i < repeats; i++) {
    Trial t;
    const bool liveReply = i > 0 && !renderStandby && !renderQuick;
    char line[256]{};
    if (renderQuick) {
      if (!fgets(line, sizeof(line), stdin))
        break;
    } else if (renderStandby)
      strcpy_s(line, standbyLines[i]);
    else if (!i)
      strcpy_s(line, repeats == 1 ? "Radio check." : standbyLines[0]);
    else {
      printf("READY standby\n");
      fflush(stdout);
      if (!fgets(line, sizeof(line), stdin))
        break;
    }
    line[strcspn(line, "\r\n")] = 0;
    char *text = line;
    std::string clipPath;
    if (renderQuick) {
      char *tab = strchr(text, '\t');
      if (!tab || tab - text != 64 || strspn(text, "0123456789abcdef") != 64) {
        status = 1;
        break;
      }
      clipPath = std::string(customReference ? argv[5] : "bono/quick") + "/" +
                 std::string(text, 64) + ".wav";
      text = tab + 1;
    }
    const bool waitForRadio = !strncmp(text, "radio\t", 6);
    if (waitForRadio)
      text += 6;
    if (char *tab = strchr(text, '\t')) {
      *tab = '\0';
      t.gain = std::clamp(atoi(text), 0, 100) / 100.f;
      text = tab + 1;
    }
    qt_tts_params p;
    qt_tts_default_params(&p);
    p.text = text;
    p.lang = "english";
    p.seed = 45;
    p.max_new_tokens = 240;
    p.on_chunk = Trial::emit;
    p.on_chunk_user_data = &t;
    p.ref_text = customReference ? argv[4] :
        "Just info, George retired with a suspected water system issue.";
    p.ref_spk_emb = ref.ref_spk_emb;
    p.ref_spk_dim = ref.ref_spk_dim;
    p.ref_codes = ref.ref_codes;
    p.ref_T = ref.ref_T;
    qt_audio out{};
    t.start = now();
    auto rc = qt_synthesize(ctx, &p, &out);
    double end = now();
    bool ok = rc == QT_STATUS_OK && t.firstVoice;
    if (ok && liveReply)
      ok = t.playComplete(waitForRadio) && t.save("bono/mic-reply.wav");
    const double queued = t.queued ? t.queued - t.start : -1.;
    printf("RUN %s %d %.6f %.6f chunk %.4f voice %.4f queued %.4f seconds %.4f "
           "samples %zu playback %.4f buffers %d rc %d\n",
           dev, i, t.start, end, t.firstChunk ? t.firstChunk - t.start : -1.,
           t.firstVoice ? t.firstVoice - t.start : -1., queued, end - t.start,
           t.samples.size(), queued, t.queued ? 1 : 0, ok ? 0 : -1);
    fflush(stdout);
    if (!ok) {
      fprintf(stderr, "%s\n", qt_last_error());
      status = 1;
      break;
    }
    if (renderQuick) {
      const std::string temp = clipPath + "." + std::to_string(GetCurrentProcessId()) + ".tmp";
      if (!t.save(temp.c_str()) || !MoveFileExA(temp.c_str(), clipPath.c_str(), MOVEFILE_REPLACE_EXISTING))
        status = 1;
    } else if (renderStandby) {
      char path[64];
      snprintf(path, sizeof(path), "bono/radio-standby-%d.wav", i);
      const std::string temp = std::string(path) + ".tmp";
      if (!t.save(temp.c_str()) || !MoveFileExA(temp.c_str(), path, MOVEFILE_REPLACE_EXISTING))
        status = 1;
    } else if (repeats == 1) {
      // The one-shot warm-up is silent and always synthesizes "Radio check." at full gain.
      const char *temp = "bono/radio-preview.tmp.wav";
      if (!t.save(temp) || !MoveFileExA(temp, "bono/radio-preview.wav", MOVEFILE_REPLACE_EXISTING))
        status = 1;
    } else if (!i && !status && !t.save("bono/radio-standby.wav")) {
      fprintf(stderr, "Cannot cache radio standby clip\n");
      status = 1;
    }
    qt_audio_free(&out);
    if (!renderQuick)
      Sleep(500);
  }
  done = true;
  watch.join();
  printf("MEM %s dedicatedPeakMiB %.1f sharedPeakMiB %.1f\n", dev, peak,
         shared);
  fflush(stdout);
  qt_voice_ref_free(&ref);
  if (ctx)
    qt_free(ctx);
  if (nv)
    nv->Release();
  return status;
}
