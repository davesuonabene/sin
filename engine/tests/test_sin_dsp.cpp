#include "../include/sin_dsp.h"
#include "../src/source_pool.hpp"

#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <new>
#include <string>
#include <vector>

/* Global allocation trap to mathematically prove ZERO heap allocations inside sin_engine_process(). */
static std::atomic<bool> g_trap_allocs{false};
static std::atomic<int>  g_trapped_count{0};

void* operator new(std::size_t sz) {
    if (g_trap_allocs.load(std::memory_order_acquire)) {
        g_trapped_count.fetch_add(1, std::memory_order_relaxed);
    }
    if (sz == 0) sz = 1;
    void* p = std::malloc(sz);
    if (!p) throw std::bad_alloc();
    return p;
}
void operator delete(void* p) noexcept { std::free(p); }
void operator delete(void* p, std::size_t) noexcept { std::free(p); }

#define CHECK(cond, msg) do { \
    if (!(cond)) { \
        std::fprintf(stderr, "FAIL [%s:%d]: %s\n", __FILE__, __LINE__, msg); \
        return 1; \
    } \
} while (0)

static bool write_wav_pcm16(const std::filesystem::path& path, const std::vector<float>& mono, uint32_t sr) {
    std::ofstream f(path, std::ios::binary);
    if (!f) return false;
    const uint32_t num_samples = static_cast<uint32_t>(mono.size());
    const uint32_t data_bytes = num_samples * 2;
    const uint32_t riff_size = 36 + data_bytes;
    const uint16_t audio_fmt = 1;
    const uint16_t channels = 1;
    const uint32_t byte_rate = sr * channels * 2;
    const uint16_t block_align = channels * 2;
    const uint16_t bits = 16;

    f.write("RIFF", 4);
    f.write(reinterpret_cast<const char*>(&riff_size), 4);
    f.write("WAVEfmt ", 8);
    const uint32_t fmt_size = 16;
    f.write(reinterpret_cast<const char*>(&fmt_size), 4);
    f.write(reinterpret_cast<const char*>(&audio_fmt), 2);
    f.write(reinterpret_cast<const char*>(&channels), 2);
    f.write(reinterpret_cast<const char*>(&sr), 4);
    f.write(reinterpret_cast<const char*>(&byte_rate), 4);
    f.write(reinterpret_cast<const char*>(&block_align), 2);
    f.write(reinterpret_cast<const char*>(&bits), 2);
    f.write("data", 4);
    f.write(reinterpret_cast<const char*>(&data_bytes), 4);

    std::vector<int16_t> pcm(num_samples);
    for (uint32_t i = 0; i < num_samples; ++i) {
        float s = mono[i];
        if (s > 1.0f) s = 1.0f;
        if (s < -1.0f) s = -1.0f;
        pcm[i] = static_cast<int16_t>(std::lrint(s * 32767.0f));
    }
    f.write(reinterpret_cast<const char*>(pcm.data()), data_bytes);
    return static_cast<bool>(f);
}

static int test_default_sr_and_unity_passthrough() {
    SinEngineConfig cfg{};
    cfg.sample_rate = 0; // should default to 48000
    cfg.max_block_size = 256;
    cfg.offline_mode = 1;
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "engine creation failed");
    CHECK(sin_engine_get_sample_rate(eng) == 48000u, "default sample rate must be 48000");

    constexpr uint32_t N = 4800;
    std::vector<float> src_l(N), src_r(N);
    for (uint32_t i = 0; i < N; ++i) {
        src_l[i] = 0.5f * std::sin(2.0f * 3.14159265f * 440.0f * i / 48000.0f);
        src_r[i] = -0.25f * std::cos(2.0f * 3.14159265f * 220.0f * i / 48000.0f);
    }
    CHECK(sin_engine_register_pcm_source(eng, 1, src_l.data(), src_r.data(), N, 48000, 12345) == 0, "register pcm failed");

    SinBusDesc buses[2] = {};
    buses[0] = {10, 1, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    buses[1] = {1,  0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};

    SinClipDesc clip{};
    clip.clip_id = 1;
    clip.source_id = 1;
    clip.target_bus_id = 10;
    clip.timeline_start_frame = 0;
    clip.timeline_length_frames = 0;
    clip.source_start_ratio = 0.0;
    clip.source_end_ratio = 1.0;
    clip.gain = 1.0f;
    clip.playback_rate = 1.0f;
    CHECK(sin_engine_load_plan(eng, buses, 2, &clip, 1, 0.0, 120.0) == 0, "load plan failed");

    std::vector<float> out_l(N, 0.0f), out_r(N, 0.0f);
    std::vector<float> tap_l(N, 0.0f), tap_r(N, 0.0f);
    CHECK(sin_engine_set_bus_tap(eng, 10, tap_l.data(), tap_r.data(), N) == 0, "set bus tap failed");

    // Zero-allocation trap around sin_engine_process()
    g_trapped_count.store(0, std::memory_order_relaxed);
    g_trap_allocs.store(true, std::memory_order_release);
    for (uint32_t off = 0; off < N; off += 256) {
        const uint32_t blk = (N - off) < 256 ? (N - off) : 256;
        sin_engine_process(eng, out_l.data() + off, out_r.data() + off, blk);
    }
    g_trap_allocs.store(false, std::memory_order_release);
    CHECK(g_trapped_count.load() == 0, "ZERO heap allocations allowed inside sin_engine_process()");

    float max_err = 0.0f;
    float max_tap_err = 0.0f;
    for (uint32_t i = 0; i < N; ++i) {
        max_err = std::max(max_err, std::abs(out_l[i] - src_l[i]));
        max_err = std::max(max_err, std::abs(out_r[i] - src_r[i]));
        max_tap_err = std::max(max_tap_err, std::abs(tap_l[i] - src_l[i]));
    }
    CHECK(max_err < 1e-6f, "unity pass-through must be bit-exact (<1e-6)");
    CHECK(max_tap_err < 1e-6f, "bus tap must match channel output");

    sin_engine_destroy(eng);
    return 0;
}

static int test_resampling_and_bus_solo_mute() {
    SinEngineConfig cfg{48000, 256, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "engine create failed");

    // Source 1 at 44100 Hz (0.5s sine 440Hz), Source 2 at 48000 Hz (constant 0.4)
    constexpr uint32_t N44 = 22050;
    std::vector<float> s1(N44);
    for (uint32_t i = 0; i < N44; ++i) {
        s1[i] = 0.5f * std::sin(2.0f * 3.14159265f * 440.0f * i / 44100.0f);
    }
    std::vector<float> s2(24000, 0.4f);

    CHECK(sin_engine_register_pcm_source(eng, 1, s1.data(), nullptr, N44, 44100, 1) == 0, "reg s1");
    CHECK(sin_engine_register_pcm_source(eng, 2, s2.data(), nullptr, 24000, 48000, 2) == 0, "reg s2");

    // Hierarchy: ch1 (10) & ch2 (11) -> grp (5) -> master (1)
    SinBusDesc buses[4] = {
        {10, 5, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
        {11, 5, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
        {5,  1, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
        {1,  0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
    };
    SinClipDesc clips[2] = {};
    clips[0] = {1, 1, 10, 0, 0, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, SIN_CLIP_LIVE_CROP_BOUND};
    clips[1] = {2, 2, 11, 0, 0, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

    CHECK(sin_engine_load_plan(eng, buses, 4, clips, 2, 0.0, 120.0) == 0, "load plan");

    // Solo ch1 (10) -> should hear resampled 440Hz sine through grp->master and ZERO DC from ch2 (11)
    sin_engine_set_param(eng, 10, SIN_PARAM_SOLO, 1.0f, 0.0f);
    std::vector<float> out_l(4800), out_r(4800);
    sin_engine_process(eng, out_l.data(), out_r.data(), 4800);

    // Check DC mean is ~0 (ch2 muted by solo!) and resampled sine matches analytical 440Hz at 48kHz
    double mean = 0.0;
    double max_sine_err = 0.0;
    for (uint32_t i = 10; i < 4790; ++i) {
        mean += out_l[i];
        double expected = 0.5 * std::sin(2.0 * 3.14159265358979 * 440.0 * i / 48000.0);
        max_sine_err = std::max(max_sine_err, std::abs(out_l[i] - expected));
    }
    mean /= 4780.0;
    CHECK(std::abs(mean) < 0.01, "ch2 must be muted when ch1 is soloed");
    CHECK(max_sine_err < 0.01, "44.1kHz -> 48kHz Hermite resampling must preserve 440Hz sine accurately");

    // Now test solo bypassing mute on ch2 (muted + soloed MUST be heard!)
    sin_engine_reset(eng);
    sin_engine_set_param(eng, 10, SIN_PARAM_SOLO, 0.0f, 0.0f);
    sin_engine_set_param(eng, 11, SIN_PARAM_MUTE, 1.0f, 0.0f);
    sin_engine_set_param(eng, 11, SIN_PARAM_SOLO, 1.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 256);
    CHECK(std::abs(out_l[100] - 0.4f) < 1e-5f, "soloing a muted bus must bypass mute and play ch2 DC=0.4");

    // Clearing solo must restore ch2's muted state (silence on ch2, ch1 sine plays)
    sin_engine_reset(eng);
    sin_engine_set_param(eng, 11, SIN_PARAM_SOLO, 0.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 256);
    double expected_s100 = 0.5 * std::sin(2.0 * 3.14159265358979 * 440.0 * 100 / 48000.0);
    CHECK(std::abs(out_l[100] - expected_s100) < 0.01, "clearing solo must restore muted ch2 silence and leave ch1 audible");

    // Now test live crop + audition on ch2
    sin_engine_reset(eng);
    sin_engine_set_audition(eng, 1, 11, 0.0, 0.05); // solo ch2
    sin_engine_process(eng, out_l.data(), out_r.data(), 256);
    CHECK(std::abs(out_l[100] - 0.4f) < 1e-5f, "audition solo must isolate ch2 DC=0.4");

    sin_engine_destroy(eng);
    return 0;
}

static int test_disk_streaming_and_windows_non_locking_vfs() {
    namespace fs = std::filesystem;
    fs::path tmp_dir = fs::temp_directory_path() / "sin_dsp_test_vfs";
    fs::create_directories(tmp_dir);
    fs::path wav_a = tmp_dir / "long_stream_test.wav";
    fs::path wav_b = tmp_dir / "long_stream_renamed.wav";
    fs::remove(wav_a);
    fs::remove(wav_b);

    // Create a 32-second 8kHz mono WAV (~512KB on disk, > 30s threshold so it triggers Disk Streaming!)
    const uint32_t sr = 8000;
    const uint32_t frames = sr * 32;
    std::vector<float> samples(frames);
    for (uint32_t i = 0; i < frames; ++i) {
        samples[i] = 0.5f * std::sin(2.0f * 3.14159265f * 200.0f * i / static_cast<float>(sr));
    }
    CHECK(write_wav_pcm16(wav_a, samples, sr), "write temp wav failed");

    SinEngineConfig cfg{sr, 512, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "engine create");
    CHECK(sin_engine_register_file_source(eng, 1, wav_a.string().c_str(), 0) == 0, "register streaming file failed");

    SinSourceInfo info{};
    CHECK(sin_engine_get_source_info(eng, 1, &info) == 0, "get source info");
    CHECK(info.is_streaming == 1, "32s file must open in disk-streaming mode");
    CHECK(info.num_frames == frames, "stream frame count mismatch");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{1, 1, 1, 0, 0, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};
    CHECK(sin_engine_load_plan(eng, &master, 1, &clip, 1, 0.0, 120.0) == 0, "load streaming plan");

    // CRITICAL WINDOWS SAFETY TEST: Rename the file ON DISK while actively held open by DiskStreamReader!
    std::error_code ec;
    fs::rename(wav_a, wav_b, ec);
    CHECK(!ec, "ShareSafeVfs MUST allow renaming open streaming files without Windows WinError 32!");

    // Render 20000 frames (> 16384 chunk boundary) from the open stream and verify accuracy
    std::vector<float> out_l(20000), out_r(20000);
    sin_engine_process(eng, out_l.data(), out_r.data(), 20000);
    float max_err = 0.0f;
    for (uint32_t i = 0; i < 20000; ++i) {
        max_err = std::max(max_err, std::abs(out_l[i] - samples[i]));
    }
    CHECK(max_err < 1e-3f, "disk streaming output must match WAV samples across chunk boundaries");

    sin_engine_release_all_sources(eng);
    sin_engine_destroy(eng);
    fs::remove(wav_b, ec);
    fs::remove(tmp_dir, ec);
    return 0;
}

static int test_fades_release_and_looping() {
    SinEngineConfig cfg{1000, 128, 1}; // 1kHz for exact integer frame verification
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "engine create");

    std::vector<float> ones(100, 1.0f);
    CHECK(sin_engine_register_pcm_source(eng, 1, ones.data(), nullptr, 100, 1000, 99) == 0, "reg ones");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{};
    clip.clip_id = 1;
    clip.source_id = 1;
    clip.target_bus_id = 1;
    clip.timeline_start_frame = 10;
    clip.timeline_length_frames = 250; // loops 100-frame source 2.5x
    clip.source_start_ratio = 0.0;
    clip.source_end_ratio = 1.0;
    clip.gain = 0.8f;
    clip.playback_rate = 1.0f;
    clip.fade_in_frames = 10;
    clip.fade_out_frames = 10;
    clip.release_frames = 0;
    clip.flags = SIN_CLIP_LOOP_SOURCE;

    CHECK(sin_engine_load_plan(eng, &master, 1, &clip, 1, 0.3, 120.0) == 0, "load loop plan");

    std::vector<float> out_l(300), out_r(300);
    sin_engine_process(eng, out_l.data(), out_r.data(), 300);

    CHECK(std::abs(out_l[5]) < 1e-6f, "before start must be silence");
    CHECK(std::abs(out_l[10]) < 1e-6f, "fade-in frame 0 must be 0");
    CHECK(std::abs(out_l[15] - 0.4f) < 1e-5f, "fade-in midpoint must be 0.5 * 0.8 = 0.4");
    CHECK(std::abs(out_l[150] - 0.8f) < 1e-5f, "looped middle must sustain at 0.8");
    CHECK(std::abs(out_l[259]) < 1e-6f, "fade-out last frame must be 0");
    CHECK(std::abs(out_l[265]) < 1e-6f, "after end must be silence");

    sin_engine_destroy(eng);
    return 0;
}

static int test_monotonic_seek_telemetry_and_declick_crossfade() {
    // RT mode (offline_mode = 0) driven manually without hardware device to test
    // click-free overlap crossfades on seek & pause and immediate monotonic telemetry.
    const uint32_t sr = 48000;
    SinEngineConfig cfg{sr, 512, 0};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "engine create");

    // 2s constant +0.6 on first half, -0.6 on second half (worst-case polarity flip on seek!)
    std::vector<float> buf(sr * 2);
    for (uint32_t i = 0; i < sr; ++i) buf[i] = 0.6f;
    for (uint32_t i = sr; i < sr * 2; ++i) buf[i] = -0.6f;
    CHECK(sin_engine_register_pcm_source(eng, 1, buf.data(), nullptr, sr * 2, sr, 777) == 0, "reg polarity buf");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{1, 1, 1, 0, 0, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};
    CHECK(sin_engine_load_plan(eng, &master, 1, &clip, 1, 0.0, 120.0) == 0, "load plan");

    std::vector<float> out_l(512), out_r(512);
    sin_engine_set_transport(eng, 1, 0.0, 120.0, 0.0, 0.0, 0);
    sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    // Settled at +0.6 after initial 4ms (~192 samples) fade-in
    CHECK(std::abs(out_l[511] - 0.6f) < 1e-4f, "settled at +0.6 before jump");

    // Jump straight into opposite polarity (-0.6 at 1.2s)
    sin_engine_set_transport(eng, 1, 1.2, 120.0, 0.0, 0.0, 0);
    SinTelemetry tel{};
    sin_engine_read_telemetry(eng, &tel, nullptr, 0, nullptr, 0);
    CHECK(std::abs(tel.playhead_seconds - 1.2) < 1e-4, "telemetry must immediately reflect seek_sec without stale revert");
    CHECK(tel.is_playing == 1, "telemetry must immediately reflect playing=1");

    // Process next block and verify there is NO 1.2-amplitude hard step click between samples!
    sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    float max_step = std::abs(out_l[0] - 0.6f);
    for (uint32_t i = 1; i < 512; ++i) {
        max_step = std::max(max_step, std::abs(out_l[i] - out_l[i - 1]));
    }
    CHECK(max_step < 0.05f, "overlap crossfade must prevent hard step click on worst-case polarity jump");
    CHECK(std::abs(out_l[511] - (-0.6f)) < 1e-4f, "must smoothly settle at -0.6 after 4ms crossfade");

    // Pause should ALSO decay cleanly without an abrupt -0.6 -> 0 step!
    sin_engine_set_transport(eng, 0, -1.0, 0.0, 0.0, 0.0, 0);
    sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    float pause_step = std::abs(out_l[0] - (-0.6f));
    for (uint32_t i = 1; i < 512; ++i) {
        pause_step = std::max(pause_step, std::abs(out_l[i] - out_l[i - 1]));
    }
    CHECK(pause_step < 0.05f, "pause must fade out smoothly without a hard step click");
    CHECK(std::abs(out_l[511]) < 1e-6f, "must reach exact silence after 4ms pause tail");

    sin_engine_destroy(eng);
    return 0;
}

#include <thread>

static int test_dsp_processor_gain_chain() {
    SinEngineConfig cfg{48000, 128, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "chain engine create");

    std::vector<float> ones(512, 1.0f);
    CHECK(sin_engine_register_pcm_source(eng, 1, ones.data(), nullptr, 512, 48000, 101) == 0, "reg ones for chain");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{1, 1, 1, 0, 512, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

    SinChainStageDesc stages[2]{};
    stages[0].bus_id = 1;
    stages[0].stage_index = 0;
    stages[0].processor_type = SIN_PROC_GAIN;
    stages[0].enabled = 1;
    stages[0].num_params = 1;
    stages[0].params[0] = 0.5f;

    stages[1].bus_id = 1;
    stages[1].stage_index = 1;
    stages[1].processor_type = SIN_PROC_GAIN;
    stages[1].enabled = 1;
    stages[1].num_params = 1;
    stages[1].params[0] = 0.25f;

    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, stages, 2, 0.0, 120.0) == 0, "load plan with chains");

    std::vector<float> out_l(128), out_r(128);
    g_trap_allocs = true;
    sin_engine_process(eng, out_l.data(), out_r.data(), 128);
    g_trap_allocs = false;
    CHECK(std::abs(out_l[64] - 0.125f) < 1e-5f, "0.5 * 0.25 = 0.125 stage cascade");

    // Disable stage 1 -> only stage 0 (0.5) applies
    sin_engine_set_stage_enabled(eng, 1, 1, 0);
    g_trap_allocs = true;
    sin_engine_process(eng, out_l.data(), out_r.data(), 128);
    g_trap_allocs = false;
    CHECK(std::abs(out_l[64] - 0.5f) < 1e-5f, "bypassed stage 1 leaves 0.5");

    // Update stage 0 gain & re-enable stage 1 -> 0.8 * 0.25 = 0.2
    sin_engine_set_stage_param(eng, 1, 0, 0, 0.8f, 0.0f);
    sin_engine_set_stage_enabled(eng, 1, 1, 1);
    g_trap_allocs = true;
    sin_engine_process(eng, out_l.data(), out_r.data(), 128);
    g_trap_allocs = false;
    CHECK(std::abs(out_l[64] - 0.2f) < 1e-5f, "0.8 * 0.25 = 0.2 live stage param update");

    sin_engine_destroy(eng);
    return 0;
}

static int test_multi_producer_cmd_and_live_crop_seek() {
    // 1. Multi-producer control-thread safety on cmd_ring/apply_command_audio
    {
        SinEngineConfig cfg{48000, 256, 1};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(eng != nullptr, "mt engine create");
        std::vector<float> ones(48000, 0.5f);
        CHECK(sin_engine_register_pcm_source(eng, 1, ones.data(), nullptr, 48000, 48000, 202) == 0, "reg mt");
        SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{};
        clip.clip_id = 1;
        clip.source_id = 1;
        clip.target_bus_id = 1;
        clip.source_end_ratio = 1.0;
        clip.gain = 1.0f;
        clip.playback_rate = 1.0f;
        clip.flags = SIN_CLIP_LIVE_CROP_BOUND | SIN_CLIP_LIVE_RATE_BOUND;

        SinChainStageDesc stage{1, 0, SIN_PROC_GAIN, 1, 1, 0, {1.0f}};
        CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &stage, 1, 0.0, 120.0) == 0, "load mt plan");

        std::vector<std::thread> workers;
        for (int t = 0; t < 4; ++t) {
            workers.emplace_back([eng, t]() {
                for (int i = 0; i < 100; ++i) {
                    sin_engine_set_param(eng, 1, SIN_PARAM_VOLUME, 0.25f + 0.005f * static_cast<float>((t + i) % 10), 2.0f);
                    sin_engine_set_stage_param(eng, 1, 0, 0, 0.5f + 0.01f * static_cast<float>(i % 5), 2.0f);
                }
            });
        }
        for (auto& th : workers) th.join();

        // Live crop + playback_rate updates should recompute duration cleanly
        sin_engine_set_param(eng, 1, SIN_PARAM_CROP_START, 0.5f, 0.0f);
        sin_engine_set_param(eng, 1, SIN_PARAM_PLAYBACK_RATE, 2.0f, 0.0f);
        SinTelemetry tel{};
        sin_engine_read_telemetry(eng, &tel, nullptr, 0, nullptr, 0);
        // 1.0s * (1.0 - 0.5) / 2.0 = 0.25s
        CHECK(std::abs(tel.duration_seconds - 0.25) < 1e-3, "live crop + playback rate must update duration cleanly");

        sin_engine_destroy(eng);
    }

    // 2. Streaming disk seek hint respects live crop & rate overrides without crashing or starving
    {
        namespace fs = std::filesystem;
        const fs::path tmp_dir = fs::temp_directory_path() / "sin_dsp_live_crop_seek_test";
        std::error_code ec;
        fs::create_directories(tmp_dir, ec);
        const fs::path wav_path = tmp_dir / "long_ramp.wav";
        const uint32_t sr = 8000;
        const uint32_t frames = sr * 32; // > 30s disk streaming threshold
        std::vector<float> samples(frames);
        for (uint32_t i = 0; i < frames; ++i) {
            samples[i] = 0.8f * static_cast<float>(i) / static_cast<float>(frames);
        }
        CHECK(write_wav_pcm16(wav_path, samples, sr), "write stream ramp wav failed");

        SinEngineConfig cfg{sr, 256, 0};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(eng != nullptr, "stream crop engine create");
        const std::string path_str = wav_path.string();
        CHECK(sin_engine_register_file_source(eng, 1, path_str.c_str(), 0) == 0, "reg stream file");
        SinSourceInfo sinfo{};
        CHECK(sin_engine_get_source_info(eng, 1, &sinfo) == 0 && sinfo.is_streaming == 1, "32s file must stream");

        SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{};
        clip.clip_id = 1;
        clip.source_id = 1;
        clip.target_bus_id = 1;
        clip.source_end_ratio = 1.0;
        clip.gain = 1.0f;
        clip.playback_rate = 1.0f;
        clip.flags = SIN_CLIP_LIVE_CROP_BOUND | SIN_CLIP_LIVE_RATE_BOUND;
        CHECK(sin_engine_load_plan(eng, &master, 1, &clip, 1, 0.0, 120.0) == 0, "load stream crop plan");

        sin_engine_set_param(eng, 1, SIN_PARAM_CROP_START, 0.5f, 0.0f);
        sin_engine_set_param(eng, 1, SIN_PARAM_PLAYBACK_RATE, 2.0f, 0.0f);
        sin_engine_set_transport(eng, 1, 2.0, 120.0, 0.0, 0.0, 0);

        std::this_thread::sleep_for(std::chrono::milliseconds(60));
        std::vector<float> out_l(256), out_r(256);
        sin_engine_process(eng, out_l.data(), out_r.data(), 256);
        // Expected source pos = 16s + 2s * 2.0 = 20s -> 0.8 * (20 / 32) = 0.50
        CHECK(out_l[128] > 0.40f && out_l[128] < 0.60f, "stream seek hint must land in cropped/repitched region");

        sin_engine_release_all_sources(eng);
        sin_engine_destroy(eng);
        fs::remove(wav_path, ec);
        fs::remove(tmp_dir, ec);
    }
    return 0;
}

static int test_per_bus_rms_and_rt_peak_hold() {
    // 1. Offline multi-bus RMS & peak telemetry (ch 10 -> sub 5 -> master 1) with zero allocs
    {
        SinEngineConfig cfg{48000, 256, 1};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(eng != nullptr, "rms engine create failed");

        constexpr uint32_t N = 2048;
        std::vector<float> src(N, 0.5f);
        CHECK(sin_engine_register_pcm_source(eng, 1, src.data(), src.data(), N, 48000, 777) == 0, "reg dc");

        SinBusDesc buses[3] = {
            {10, 5, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
            {5,  1, 0.0f, 0.5f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
            {1,  0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
        };
        SinClipDesc clip{};
        clip.clip_id = 1;
        clip.source_id = 1;
        clip.target_bus_id = 10;
        clip.source_end_ratio = 1.0;
        clip.gain = 1.0f;
        clip.playback_rate = 1.0f;
        CHECK(sin_engine_load_plan(eng, buses, 3, &clip, 1, 0.0, 120.0) == 0, "load multi-bus rms plan");

        std::vector<float> out_l(512), out_r(512);
        g_trapped_count.store(0, std::memory_order_relaxed);
        g_trap_allocs.store(true, std::memory_order_release);
        sin_engine_process(eng, out_l.data(), out_r.data(), 512);
        g_trap_allocs.store(false, std::memory_order_release);
        CHECK(g_trapped_count.load() == 0, "ZERO heap allocations allowed in multi-bus RMS process()");

        SinTelemetry tel{};
        SinBusPeak peaks[8]{};
        SinBusRms rms_arr[8]{};
        sin_engine_read_telemetry(eng, &tel, peaks, 8, nullptr, 0);
        const uint32_t rc = sin_engine_read_bus_rms(eng, rms_arr, 8);
        CHECK(rc == 3, "expected 3 buses in sin_engine_read_bus_rms");

        float rms10 = -1.0f, rms5 = -1.0f, rms1 = -1.0f;
        for (uint32_t i = 0; i < rc; ++i) {
            if (rms_arr[i].bus_id == 10) rms10 = rms_arr[i].rms;
            if (rms_arr[i].bus_id == 5)  rms5  = rms_arr[i].rms;
            if (rms_arr[i].bus_id == 1)  rms1  = rms_arr[i].rms;
        }
        CHECK(std::abs(rms10 - 0.5f) < 1e-4f, "ch10 rms must equal 0.5");
        CHECK(std::abs(rms5 - 0.25f) < 1e-4f, "sub-bus 5 rms must equal 0.25 after 0.5 volume");
        CHECK(std::abs(rms1 - 0.25f) < 1e-4f, "master 1 rms must equal 0.25");

        sin_engine_destroy(eng);
    }

    // 2. RT mode: brief clipping impulse holds peak >= 0.999 for >50ms and decays ballistic RMS smoothly
    {
        SinEngineConfig cfg{48000, 256, 0};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(eng != nullptr, "rt rms engine create failed");

        constexpr uint32_t N = 4800; // 100ms
        std::vector<float> src(N, 0.0f);
        for (uint32_t i = 200; i < 256; ++i) src[i] = 1.2f; // 1.1ms transient clip after 4ms start declick
        CHECK(sin_engine_register_pcm_source(eng, 1, src.data(), src.data(), N, 48000, 888) == 0, "reg impulse");

        SinBusDesc buses[2] = {
            {10, 1, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
            {1,  0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
        };
        SinClipDesc clip{};
        clip.clip_id = 1;
        clip.source_id = 1;
        clip.target_bus_id = 10;
        clip.source_end_ratio = 1.0;
        clip.gain = 1.0f;
        clip.playback_rate = 1.0f;
        CHECK(sin_engine_load_plan(eng, buses, 2, &clip, 1, 0.0, 120.0) == 0, "load rt impulse plan");
        sin_engine_set_transport(eng, 1, 0.0, 120.0, 0.0, 0.0, 0);

        std::vector<float> out_l(256), out_r(256);
        // Process 10 blocks = 2560 frames (~53ms)
        float first_rms = 0.0f;
        float tenth_rms = 0.0f;
        for (int blk = 0; blk < 10; ++blk) {
            sin_engine_process(eng, out_l.data(), out_r.data(), 256);
            SinBusRms rms_arr[4]{};
            const uint32_t rc = sin_engine_read_bus_rms(eng, rms_arr, 4);
            for (uint32_t i = 0; i < rc; ++i) {
                if (rms_arr[i].bus_id == 10) {
                    if (blk == 0) first_rms = rms_arr[i].rms;
                    if (blk == 9) tenth_rms = rms_arr[i].rms;
                }
            }
        }
        SinTelemetry tel{};
        SinBusPeak peaks[4]{};
        sin_engine_read_telemetry(eng, &tel, peaks, 4, nullptr, 0);
        float bus10_peak = 0.0f;
        for (int i = 0; i < 4; ++i) {
            if (peaks[i].bus_id == 10) bus10_peak = peaks[i].peak;
        }
        CHECK(bus10_peak >= 0.999f, "70ms RT peak-hold must preserve transient clip on bus 10 after 53ms");
        CHECK(tel.master_peak_l >= 0.999f, "70ms RT peak-hold must preserve transient clip on master after 53ms");
        CHECK(first_rms > 0.1f && tenth_rms > 0.05f && tenth_rms < first_rms,
              "RT ballistic RMS must follow impulse and decay smoothly");

        sin_engine_destroy(eng);
    }

    return 0;
}

static int test_fx_modules_serial_chain_and_meters() {
    const uint32_t sr = 48000;
    SinEngineConfig cfg{sr, 512, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "fx engine create failed");

    // 1. Param EQ: 1kHz sine with +6 dB boost at 1kHz (band 1 bell at 1000 Hz)
    {
        constexpr uint32_t N = 4096;
        std::vector<float> sine(N);
        for (uint32_t i = 0; i < N; ++i) {
            sine[i] = 0.25f * std::sin(2.0f * 3.14159265f * 1000.0f * static_cast<float>(i) / static_cast<float>(sr));
        }
        CHECK(sin_engine_register_pcm_source(eng, 1, sine.data(), sine.data(), N, sr, 901) == 0, "reg sine eq");

        SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{1, 1, 1, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

        SinChainStageDesc eq{};
        eq.bus_id = 1;
        eq.stage_index = 0;
        eq.processor_type = SIN_PROC_PARAM_EQ;
        eq.enabled = 1;
        eq.num_params = 20;
        // 5 params per band: enabled, type (0=LC,1=LS,2=Bell,3=Notch,4=HS,5=HC), freq, gain, q
        eq.params[0] = 1.0f; eq.params[1] = 1.0f; eq.params[2] = 100.0f;  eq.params[3] = 0.0f; eq.params[4] = 0.71f;
        eq.params[5] = 1.0f; eq.params[6] = 2.0f; eq.params[7] = 1000.0f; eq.params[8] = 6.0f; eq.params[9] = 1.5f;
        eq.params[10] = 1.0f; eq.params[11] = 2.0f; eq.params[12] = 2500.0f; eq.params[13] = 0.0f; eq.params[14] = 1.0f;
        eq.params[15] = 1.0f; eq.params[16] = 4.0f; eq.params[17] = 8000.0f; eq.params[18] = 0.0f; eq.params[19] = 0.71f;

        CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &eq, 1, 0.0, 120.0) == 0, "load eq plan");

        std::vector<float> out_l(512), out_r(512);
        g_trapped_count.store(0, std::memory_order_relaxed);
        g_trap_allocs.store(true, std::memory_order_release);
        for (int b = 0; b < 4; ++b) {
            sin_engine_process(eng, out_l.data(), out_r.data(), 512);
        }
        g_trap_allocs.store(false, std::memory_order_release);
        CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed in Param EQ process()");

        float peak = 0.0f;
        for (float v : out_l) peak = std::max(peak, std::abs(v));
        // 0.25 * 10^(6/20) ~= 0.4988
        CHECK(peak > 0.44f && peak < 0.56f, "Param EQ +6dB bell at 1kHz must boost 0.25 sine to ~0.50");

        // 1b. Low Cut cutoff slope controlled by Q (250Hz sine cut by 1000Hz Low Cut: 6dB/oct vs 48dB/oct)
        sin_engine_reset(eng);
        std::vector<float> low_sine(N);
        for (uint32_t i = 0; i < N; ++i) {
            low_sine[i] = 0.5f * std::sin(2.0f * 3.14159265f * 250.0f * static_cast<float>(i) / static_cast<float>(sr));
        }
        CHECK(sin_engine_register_pcm_source(eng, 3, low_sine.data(), low_sine.data(), N, sr, 903) == 0, "reg 250hz sine");
        SinClipDesc low_clip{1, 3, 1, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

        SinChainStageDesc lcut{};
        lcut.bus_id = 1; lcut.stage_index = 0; lcut.processor_type = SIN_PROC_PARAM_EQ;
        lcut.enabled = 1; lcut.num_params = 20;
        // Band 0 = Low Cut at 1000Hz, Q = 0.2 (order 1 -> 6 dB/oct)
        lcut.params[0] = 1.0f; lcut.params[1] = 0.0f; lcut.params[2] = 1000.0f; lcut.params[3] = 0.0f; lcut.params[4] = 0.2f;
        lcut.params[5] = 0.0f; lcut.params[10] = 0.0f; lcut.params[15] = 0.0f;
        CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &low_clip, 1, &lcut, 1, 0.0, 120.0) == 0, "load low-cut gentle");
        for (int b = 0; b < 4; ++b) sin_engine_process(eng, out_l.data(), out_r.data(), 512);
        float gentle_peak = 0.0f;
        for (float v : out_l) gentle_peak = std::max(gentle_peak, std::abs(v));

        // Now steepen Q -> 12.0 (order 8 -> 48 dB/oct): must attenuate 250Hz dramatically more than 6 dB/oct
        sin_engine_reset(eng);
        lcut.params[4] = 12.0f;
        CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &low_clip, 1, &lcut, 1, 0.0, 120.0) == 0, "load low-cut steep");
        g_trapped_count.store(0, std::memory_order_relaxed);
        g_trap_allocs.store(true, std::memory_order_release);
        for (int b = 0; b < 4; ++b) sin_engine_process(eng, out_l.data(), out_r.data(), 512);
        g_trap_allocs.store(false, std::memory_order_release);
        CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed in 48 dB/oct cascaded cutoff process()");
        float steep_peak = 0.0f;
        for (float v : out_l) steep_peak = std::max(steep_peak, std::abs(v));
        CHECK(gentle_peak > 0.08f && gentle_peak < 0.20f, "6 dB/oct Low Cut @ 1kHz attenuates 250Hz by ~12dB");
        CHECK(steep_peak < 0.005f && steep_peak < gentle_peak * 0.05f, "48 dB/oct Low Cut @ 1kHz attenuates 250Hz >> 6 dB/oct");

        // 1c. Notch filter at 1kHz attenuates 1kHz sine even with gain_db == 0
        sin_engine_reset(eng);
        SinChainStageDesc notch{};
        notch.bus_id = 1; notch.stage_index = 0; notch.processor_type = SIN_PROC_PARAM_EQ;
        notch.enabled = 1; notch.num_params = 20;
        notch.params[0] = 0.0f;
        notch.params[5] = 1.0f; notch.params[6] = 3.0f; notch.params[7] = 1000.0f; notch.params[8] = 0.0f; notch.params[9] = 2.0f;
        notch.params[10] = 0.0f; notch.params[15] = 0.0f;
        CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &notch, 1, 0.0, 120.0) == 0, "load notch");
        for (int b = 0; b < 4; ++b) sin_engine_process(eng, out_l.data(), out_r.data(), 512);
        float notch_peak = 0.0f;
        for (float v : out_l) notch_peak = std::max(notch_peak, std::abs(v));
        CHECK(notch_peak < 0.01f, "Notch at 1kHz must strongly attenuate 1kHz sine");
    }

    // 2. Serial PreGain -> Clipper -> Comp -> Limiter -> PostGain & live stage meters
    {
        sin_engine_reset(eng);
        constexpr uint32_t N = 2048;
        std::vector<float> hot_dc(N, 0.5f);
        CHECK(sin_engine_register_pcm_source(eng, 2, hot_dc.data(), hot_dc.data(), N, sr, 902) == 0, "reg dc fx");

        // PreGain = +12 dB (0.5 -> ~1.99), PostGain = -6 dB (post-FX trim ~0.5x)
        SinBusDesc master{1, 0, 12.0f, 1.0f, -6.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{1, 2, 1, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

        SinChainStageDesc stages[3]{};
        // Stage 0: Hard Clipper at -6 dB ceiling (0.501187)
        stages[0].bus_id = 1; stages[0].stage_index = 0; stages[0].processor_type = SIN_PROC_CLIPPER;
        stages[0].enabled = 1; stages[0].num_params = 5;
        stages[0].params[0] = 0.0f; // Hard
        stages[0].params[1] = 0.0f; // Drive
        stages[0].params[2] = -6.0f; // Ceiling -6dB (~0.501)
        stages[0].params[3] = 0.5f; // Softness
        stages[0].params[4] = 0.0f; // Output 0dB

        // Stage 1: Compressor (-20dB thresh, 4:1 ratio, fast attack 0.5ms, 50ms rel, 0 knee, 0 makeup, 100% mix)
        stages[1].bus_id = 1; stages[1].stage_index = 1; stages[1].processor_type = SIN_PROC_COMP;
        stages[1].enabled = 1; stages[1].num_params = 7;
        stages[1].params[0] = -20.0f; stages[1].params[1] = 4.0f; stages[1].params[2] = 0.5f;
        stages[1].params[3] = 50.0f; stages[1].params[4] = 0.0f; stages[1].params[5] = 0.0f; stages[1].params[6] = 100.0f;

        // Stage 2: Limiter (+6 dB input, -12 dB ceiling (~0.251), 50ms release, 2ms lookahead)
        stages[2].bus_id = 1; stages[2].stage_index = 2; stages[2].processor_type = SIN_PROC_LIMITER;
        stages[2].enabled = 1; stages[2].num_params = 4;
        stages[2].params[0] = 6.0f; stages[2].params[1] = -12.0f; stages[2].params[2] = 50.0f; stages[2].params[3] = 2.0f;

        CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, stages, 3, 0.0, 120.0) == 0, "load 3-stage fx plan");

        std::vector<float> out_l(512), out_r(512);
        g_trapped_count.store(0, std::memory_order_relaxed);
        g_trap_allocs.store(true, std::memory_order_release);
        sin_engine_process(eng, out_l.data(), out_r.data(), 512);
        g_trap_allocs.store(false, std::memory_order_release);
        CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed across Clipper+Comp+Limiter process()");

        // Limiter caps at -12dB (~0.2512) and PostGain applies -6dB (~0.5012) => ~0.1259
        CHECK(out_l[511] > 0.05f && out_l[511] <= 0.135f, "PreGain->Clipper->Comp->Limiter->PostGain serial cascade level");

        SinStageMeter meters[8]{};
        const uint32_t mc = sin_engine_read_stage_meters(eng, meters, 8);
        CHECK(mc == 3, "expected 3 stage meters");
        CHECK(meters[0].stage_index == 0 && meters[0].meter_value < -1.0f, "Clipper must report negative clip attenuation");
        CHECK(meters[1].stage_index == 1 && meters[1].meter_value < -1.0f, "Compressor must report negative GR dB");
        CHECK(meters[2].stage_index == 2 && meters[2].meter_value < -0.5f, "Limiter must report negative GR dB");

        // Bypass limiter (stage 2) & set Clipper ceiling back to 0dB -> meter drops to 0
        sin_engine_set_stage_enabled(eng, 1, 2, 0);
        sin_engine_set_stage_param(eng, 1, 0, 2, 0.0f, 0.0f);
        sin_engine_process(eng, out_l.data(), out_r.data(), 512);
        const uint32_t mc2 = sin_engine_read_stage_meters(eng, meters, 8);
        CHECK(mc2 == 3 && meters[2].meter_value == 0.0f, "Bypassed stage must publish 0.0f meter");
    }

    sin_engine_destroy(eng);
    return 0;
}

static int test_layered_tile_streamer_zero_alloc_and_fallback() {
    namespace fs = std::filesystem;
    const fs::path tmp_dir = fs::temp_directory_path() / "sin_dsp_layered_tile_test";
    std::error_code ec;
    fs::create_directories(tmp_dir, ec);
    const fs::path wav_path = tmp_dir / "layered_base.wav";

    const uint32_t sr = 8000;
    const uint32_t tile_frames = 2000; // 0.25s tiles
    const uint32_t num_tiles = 4;      // 1.0s total
    const uint32_t total_frames = tile_frames * num_tiles;
    std::vector<float> base_samples(total_frames, 0.25f);
    CHECK(write_wav_pcm16(wav_path, base_samples, sr), "write layered base wav failed");

    SinEngineConfig cfg{sr, 256, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "layered engine create failed");

    const std::string path_str = wav_path.string();
    CHECK(sin_engine_register_layered_source(eng, 50, path_str.c_str(), tile_frames, num_tiles, sr, total_frames) == 0,
          "register layered source failed");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{};
    clip.clip_id = 1;
    clip.source_id = 50;
    clip.target_bus_id = 1;
    clip.source_end_ratio = 1.0;
    clip.gain = 1.0f;
    clip.playback_rate = 1.0f;
    CHECK(sin_engine_load_plan(eng, &master, 1, &clip, 1, 0.0, 120.0) == 0, "load layered plan failed");

    // 1. Initially tile 0 is uncooked -> must serve raw disk stream (~0.25f) with ZERO heap allocs in process()
    std::vector<float> out_l(256), out_r(256);
    g_trapped_count.store(0, std::memory_order_relaxed);
    g_trap_allocs.store(true, std::memory_order_release);
    sin_engine_process(eng, out_l.data(), out_r.data(), 256);
    g_trap_allocs.store(false, std::memory_order_release);
    CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed during raw layered fallback");
    CHECK(std::abs(out_l[128] - 0.25f) < 0.01f, "uncooked tile must fall back cleanly to raw disk audio");

    // 2. Publish tile 0 atomically WITHOUT reloading plan -> next block serves cooked tile (~0.75f) with ZERO allocs!
    std::vector<float> tile0_l(tile_frames, 0.75f);
    std::vector<float> tile0_r(tile_frames, -0.50f);
    CHECK(sin_engine_set_layered_tile(eng, 50, 0, tile0_l.data(), tile0_r.data(), tile_frames, 1) == 0,
          "set layered tile 0 failed");

    g_trapped_count.store(0, std::memory_order_relaxed);
    g_trap_allocs.store(true, std::memory_order_release);
    sin_engine_process(eng, out_l.data(), out_r.data(), 256);
    g_trap_allocs.store(false, std::memory_order_release);
    CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed during cooked layered playback");
    CHECK(std::abs(out_l[128] - 0.75f) < 1e-4f, "published tile 0 L must override raw immediately");
    CHECK(std::abs(out_r[128] - (-0.50f)) < 1e-4f, "published tile 0 R must override raw immediately");

    // 3. Evict tile 0 back to nullptr -> seamlessly reverts to raw disk audio (~0.25f)
    CHECK(sin_engine_set_layered_tile(eng, 50, 0, nullptr, nullptr, 0, 0) == 0, "evict layered tile 0 failed");
    sin_engine_process(eng, out_l.data(), out_r.data(), 256);
    CHECK(std::abs(out_l[128] - 0.25f) < 0.01f, "evicted tile 0 must revert cleanly to raw disk audio");

    sin_engine_release_all_sources(eng);
    sin_engine_destroy(eng);
    fs::remove(wav_path, ec);
    fs::remove(tmp_dir, ec);
    return 0;
}

static int test_layered_tile_time_stretched_unity_tile_read() {
    namespace fs = std::filesystem;
    const fs::path tmp_dir = fs::temp_directory_path() / "sin_dsp_stretched_tile_test";
    std::error_code ec;
    fs::create_directories(tmp_dir, ec);
    const fs::path wav_path = tmp_dir / "stretched_base.wav";

    const uint32_t sr = 8000;
    const uint32_t raw_frames = 8000;   // 1.0s raw file
    const float tempo_rate = 2.0f;      // 2x faster => 0.5s (4000 frames) stretched output
    const uint32_t out_frames = 4000;
    const uint32_t tile_frames = 2000;  // 2 tiles covering 4000 stretched frames
    const uint32_t num_tiles = 2;

    std::vector<float> base_samples(raw_frames, 0.20f);
    CHECK(write_wav_pcm16(wav_path, base_samples, sr), "write stretched base wav failed");

    SinEngineConfig cfg{sr, 256, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "stretched layered engine create failed");

    const std::string path_str = wav_path.string();
    CHECK(sin_engine_register_layered_source(eng, 51, path_str.c_str(), tile_frames, num_tiles, sr, out_frames) == 0,
          "register stretched layered source failed");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, tempo_rate, 0, 0, {0, 0}};
    SinClipDesc clip{};
    clip.clip_id = 1;
    clip.source_id = 51;
    clip.target_bus_id = 1;
    clip.source_start_ratio = 0.0;
    clip.source_end_ratio = 1.0;
    clip.gain = 1.0f;
    clip.playback_rate = 1.0f;
    clip.flags = SIN_CLIP_LIVE_RATE_BOUND | SIN_CLIP_TILE_TIME_STRETCHED;
    CHECK(sin_engine_load_plan(eng, &master, 1, &clip, 1, 0.0, 120.0) == 0, "load stretched layered plan failed");

    // Stretched duration must equal raw_dur / tempo_rate = 0.5s
    SinTelemetry tel{};
    sin_engine_read_telemetry(eng, &tel, nullptr, 0, nullptr, 0);
    CHECK(std::abs(tel.duration_seconds - 0.5) < 1e-3, "stretched clip duration must be 0.5s");

    // Publish tile 0 with a linear ramp [0 .. 1) across 2000 stretched output frames.
    // With SIN_CLIP_TILE_TIME_STRETCHED, reading 256 engine frames at playback_rate=2.0
    // MUST advance tile_pos at unity speed (frame i -> ramp[i], NOT ramp[2*i])!
    std::vector<float> ramp_l(tile_frames), ramp_r(tile_frames);
    for (uint32_t i = 0; i < tile_frames; ++i) {
        ramp_l[i] = static_cast<float>(i) / static_cast<float>(tile_frames);
        ramp_r[i] = -ramp_l[i];
    }
    CHECK(sin_engine_set_layered_tile(eng, 51, 0, ramp_l.data(), ramp_r.data(), tile_frames, 1) == 0,
          "set stretched tile 0 failed");

    std::vector<float> out_l(256), out_r(256);
    g_trapped_count.store(0, std::memory_order_relaxed);
    g_trap_allocs.store(true, std::memory_order_release);
    sin_engine_process(eng, out_l.data(), out_r.data(), 256);
    g_trap_allocs.store(false, std::memory_order_release);
    CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed during stretched tile read");

    const float expected_at_100 = 100.0f / static_cast<float>(tile_frames);
    CHECK(std::abs(out_l[100] - expected_at_100) < 1e-4f,
          "stretched tile must read at unity output rate (frame 100 -> tile[100])");
    CHECK(std::abs(out_r[100] - (-expected_at_100)) < 1e-4f,
          "stretched tile R channel must match unity output rate");

    // Tile 1 is uncooked -> seeking into second half (0.25s = 2000 engine frames) must fall back to raw (0.20f)
    sin_engine_set_transport(eng, 1, 0.25, 120.0, 0.0, 0.0, 0);
    sin_engine_process(eng, out_l.data(), out_r.data(), 256);
    CHECK(std::abs(out_l[128] - 0.20f) < 0.01f, "uncooked stretched tile 1 must fall back to raw beat-locked varispeed");

    sin_engine_release_all_sources(eng);
    sin_engine_destroy(eng);
    fs::remove(wav_path, ec);
    fs::remove(tmp_dir, ec);
    return 0;
}

static int test_utility_channel_modes_polarity_and_pan() {
    const uint32_t sr = 48000;
    SinEngineConfig cfg{sr, 256, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "utility engine create failed");

    constexpr uint32_t N = 512;
    std::vector<float> src_l(N, 0.8f);
    std::vector<float> src_r(N, 0.2f);
    CHECK(sin_engine_register_pcm_source(eng, 10, src_l.data(), src_r.data(), N, sr, 910) == 0, "reg utility pcm");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{1, 10, 1, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

    SinChainStageDesc stage{};
    stage.bus_id = 1;
    stage.stage_index = 0;
    stage.processor_type = SIN_PROC_UTILITY;
    stage.enabled = 1;
    stage.num_params = 4;
    stage.params[0] = 0.0f; // Stereo
    stage.params[1] = 0.0f; // invert_l
    stage.params[2] = 0.0f; // invert_r
    stage.params[3] = 0.0f; // pan

    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &stage, 1, 0.0, 120.0) == 0, "load utility plan");

    std::vector<float> out_l(128), out_r(128);
    g_trapped_count.store(0, std::memory_order_relaxed);
    g_trap_allocs.store(true, std::memory_order_release);
    sin_engine_process(eng, out_l.data(), out_r.data(), 128);
    g_trap_allocs.store(false, std::memory_order_release);
    CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed in Utility process()");
    CHECK(std::abs(out_l[64] - 0.8f) < 1e-5f && std::abs(out_r[64] - 0.2f) < 1e-5f, "Utility Stereo passthrough");

    // 1: Mono -> 0.5*(0.8 + 0.2) = 0.5 on both L & R
    sin_engine_set_stage_param(eng, 1, 0, 0, 1.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16] - 0.5f) < 1e-5f && std::abs(out_r[16] - 0.5f) < 1e-5f, "Utility Mono sum");

    // 2: L -> (0.8, 0.8)
    sin_engine_set_stage_param(eng, 1, 0, 0, 2.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16] - 0.8f) < 1e-5f && std::abs(out_r[16] - 0.8f) < 1e-5f, "Utility L route");

    // 3: R -> (0.2, 0.2)
    sin_engine_set_stage_param(eng, 1, 0, 0, 3.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16] - 0.2f) < 1e-5f && std::abs(out_r[16] - 0.2f) < 1e-5f, "Utility R route");

    // 4: Swap -> (0.2, 0.8)
    sin_engine_set_stage_param(eng, 1, 0, 0, 4.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16] - 0.2f) < 1e-5f && std::abs(out_r[16] - 0.8f) < 1e-5f, "Utility Swap");

    // 5 & 6: Mid + Side reconstructs original (L=0.8, R=0.2)
    sin_engine_set_stage_param(eng, 1, 0, 0, 5.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    const float mid_l = out_l[16], mid_r = out_r[16];
    sin_engine_set_stage_param(eng, 1, 0, 0, 6.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    const float side_l = out_l[16], side_r = out_r[16];
    CHECK(std::abs(mid_l - 0.5f) < 1e-5f && std::abs(side_l - 0.3f) < 1e-5f, "Utility Mid/Side magnitudes");
    CHECK(std::abs((mid_l + side_l) - 0.8f) < 1e-5f && std::abs((mid_r + side_r) - 0.2f) < 1e-5f, "Utility Mid+Side == (L, R)");

    // Hard L pan (-1.0) & Hard R pan (+1.0) in Stereo mode
    sin_engine_set_stage_param(eng, 1, 0, 0, 0.0f, 0.0f);
    sin_engine_set_stage_param(eng, 1, 0, 3, -1.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16] - 0.8f) < 1e-5f && std::abs(out_r[16]) < 1e-5f, "Utility Pan -1.0 hard L");

    sin_engine_set_stage_param(eng, 1, 0, 3, 1.0f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16]) < 1e-5f && std::abs(out_r[16] - 0.2f) < 1e-5f, "Utility Pan +1.0 hard R");

    // Pan -0.5 & +0.5 constant-power unity-clamped check
    auto ref_pan_gains = [](float pan, float& gl, float& gr) {
        const float p = std::max(-1.0f, std::min(1.0f, pan));
        if (std::abs(p) < 1e-6f) { gl = 1.0f; gr = 1.0f; return; }
        const float angle = (p * 0.5f + 0.5f) * 1.5707963267948966f;
        const float kSqrt2 = 1.4142135623730951f;
        gl = std::min(1.0f, std::cos(angle) * kSqrt2);
        gr = std::min(1.0f, std::sin(angle) * kSqrt2);
    };
    float gl_m05 = 1.0f, gr_m05 = 1.0f;
    ref_pan_gains(-0.5f, gl_m05, gr_m05);
    sin_engine_set_stage_param(eng, 1, 0, 3, -0.5f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16] - 0.8f * gl_m05) < 1e-5f && std::abs(out_r[16] - 0.2f * gr_m05) < 1e-5f,
          "Utility Pan -0.5 constant-power");

    float gl_p05 = 1.0f, gr_p05 = 1.0f;
    ref_pan_gains(0.5f, gl_p05, gr_p05);
    sin_engine_set_stage_param(eng, 1, 0, 3, 0.5f, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16] - 0.8f * gl_p05) < 1e-5f && std::abs(out_r[16] - 0.2f * gr_p05) < 1e-5f,
          "Utility Pan +0.5 constant-power");

    // Polarity invert R before Mono sum: 0.5 * (0.8 - 0.2) = 0.3, then Pan -0.5
    sin_engine_set_stage_param(eng, 1, 0, 0, 1.0f, 0.0f);
    sin_engine_set_stage_param(eng, 1, 0, 2, 1.0f, 0.0f); // invert_r = 1
    sin_engine_set_stage_param(eng, 1, 0, 3, -0.5f, 0.0f); // pan = -0.5
    sin_engine_process(eng, out_l.data(), out_r.data(), 32);
    CHECK(std::abs(out_l[16] - (0.3f * gl_m05)) < 1e-5f && std::abs(out_r[16] - (0.3f * gr_m05)) < 1e-5f,
          "Utility Invert R before Mono sum + Pan -0.5");

    sin_engine_destroy(eng);
    return 0;
}

static int test_compressor_dc_immunity_and_param_eq_double_precision() {
    const uint32_t sr = 48000;
    SinEngineConfig cfg{sr, 512, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "dc immunity engine create failed");

    // 1. Steady DC offset (0.1f = -20 dBFS) into Compressor (-42 dB threshold) must settle to 0 dB GR and ~0 sidechain peak
    constexpr uint32_t N = 24000; // 0.5s
    std::vector<float> dc_buf(N, 0.1f);
    CHECK(sin_engine_register_pcm_source(eng, 1, dc_buf.data(), dc_buf.data(), N, sr, 950) == 0, "reg dc");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{1, 1, 1, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

    SinChainStageDesc comp{};
    comp.bus_id = 1; comp.stage_index = 0; comp.processor_type = SIN_PROC_COMP;
    comp.enabled = 1; comp.num_params = 7;
    comp.params[0] = -42.0f; comp.params[1] = 4.0f; comp.params[2] = 10.0f;
    comp.params[3] = 50.0f;  comp.params[4] = 3.0f; comp.params[5] = 0.0f; comp.params[6] = 100.0f;

    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &comp, 1, 0.0, 120.0) == 0, "load dc comp plan");

    std::vector<float> out_l(512), out_r(512);
    for (int b = 0; b < 40; ++b) {
        sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    }
    SinStageMeter gr_meters[4]{};
    SinStageMeter in_peaks[4]{};
    const uint32_t mc = sin_engine_read_stage_meters(eng, gr_meters, 4);
    const uint32_t ic = sin_engine_read_stage_input_peaks(eng, in_peaks, 4);
    CHECK(mc == 1 && ic == 1, "expected 1 stage meter and 1 stage input peak");
    CHECK(std::abs(gr_meters[0].meter_value) < 0.05f, "Steady DC offset must yield ~0 dB GR after settling");
    CHECK(in_peaks[0].meter_value < 0.005f, "Steady DC offset must report ~0 DC-blocked stage input peak");

    // 2. AC 200 Hz sine (0.5f) triggers real GR and reports ~0.5f pre-stage input peak with zero allocations
    sin_engine_reset(eng);
    std::vector<float> ac_buf(4096);
    for (uint32_t i = 0; i < 4096; ++i) {
        ac_buf[i] = 0.5f * std::sin(2.0f * 3.14159265f * 200.0f * static_cast<float>(i) / static_cast<float>(sr));
    }
    CHECK(sin_engine_register_pcm_source(eng, 2, ac_buf.data(), ac_buf.data(), 4096, sr, 951) == 0, "reg ac");
    SinClipDesc ac_clip{2, 2, 1, 0, 4096, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

    // Double-precision ParamEQ 20Hz 48dB/oct Low Cut + Low Shelf preceding Compressor
    SinChainStageDesc stages[2]{};
    stages[0].bus_id = 1; stages[0].stage_index = 0; stages[0].processor_type = SIN_PROC_PARAM_EQ;
    stages[0].enabled = 1; stages[0].num_params = 20;
    stages[0].params[0] = 1.0f; stages[0].params[1] = 0.0f; stages[0].params[2] = 20.0f; stages[0].params[3] = 0.0f; stages[0].params[4] = 12.0f;
    stages[0].params[5] = 1.0f; stages[0].params[6] = 1.0f; stages[0].params[7] = 80.0f; stages[0].params[8] = 6.0f; stages[0].params[9] = 0.71f;
    stages[1] = comp;
    stages[1].stage_index = 1;

    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &ac_clip, 1, stages, 2, 0.0, 120.0) == 0, "load eq+comp ac plan");
    g_trapped_count.store(0, std::memory_order_relaxed);
    g_trap_allocs.store(true, std::memory_order_release);
    for (int b = 0; b < 4; ++b) {
        sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    }
    g_trap_allocs.store(false, std::memory_order_release);
    CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed in double-precision EQ + DC-blocked Comp");

    CHECK(sin_engine_read_stage_meters(eng, gr_meters, 4) == 2, "expected 2 stage meters");
    CHECK(sin_engine_read_stage_input_peaks(eng, in_peaks, 4) == 2, "expected 2 stage input peaks");
    CHECK(gr_meters[1].meter_value < -5.0f, "AC 200Hz sine must produce strong negative GR");
    CHECK(in_peaks[1].meter_value > 0.4f && in_peaks[1].meter_value < 0.7f, "Compressor stage input peak must reflect pre-stage AC level");

    sin_engine_destroy(eng);
    return 0;
}

static int test_live_probes_and_render_bus_peaks() {
    const uint32_t sr = 48000;
    // 1. Live probes: isolated per-bus & post-stage capture with ZERO allocations in sin_engine_process()
    {
        SinEngineConfig cfg{sr, 512, 1};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(eng != nullptr, "probe engine create failed");

        constexpr uint32_t N = 4096;
        std::vector<float> s_bass(N), s_high(N);
        for (uint32_t i = 0; i < N; ++i) {
            s_bass[i] = 0.5f * std::sin(2.0f * 3.14159265f * 60.0f * static_cast<float>(i) / static_cast<float>(sr));
            s_high[i] = 0.4f * std::sin(2.0f * 3.14159265f * 4000.0f * static_cast<float>(i) / static_cast<float>(sr));
        }
        CHECK(sin_engine_register_pcm_source(eng, 1, s_bass.data(), s_bass.data(), N, sr, 971) == 0, "reg bass");
        CHECK(sin_engine_register_pcm_source(eng, 2, s_high.data(), s_high.data(), N, sr, 972) == 0, "reg high");

        // Bus 10 (bass) + Bus 11 (high) -> Master (1); Bus 10 has a Hard Clipper at -12 dB (~0.2512)
        SinBusDesc buses[3] = {
            {10, 1, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
            {11, 1, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
            {1,  0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
        };
        SinClipDesc clips[2] = {
            {1, 1, 10, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0},
            {2, 2, 11, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0},
        };
        SinChainStageDesc clip_stage{};
        clip_stage.bus_id = 10;
        clip_stage.stage_index = 0;
        clip_stage.processor_type = SIN_PROC_CLIPPER;
        clip_stage.enabled = 1;
        clip_stage.num_params = 5;
        clip_stage.params[0] = 0.0f;   // Hard
        clip_stage.params[1] = 0.0f;   // Drive
        clip_stage.params[2] = -12.0f; // Ceiling -12 dB (~0.251)
        clip_stage.params[3] = 0.5f;
        clip_stage.params[4] = 0.0f;

        CHECK(sin_engine_load_plan_with_chains(eng, buses, 3, clips, 2, &clip_stage, 1, 0.0, 120.0) == 0, "load probe plan");

        SinProbeDesc probes[2] = {
            {10, 0},  // post-clipper stage 0 on bus 10
            {11, -1}, // post-FX output on bus 11
        };
        sin_engine_set_probes(eng, probes, 2);

        std::vector<float> out_l(512), out_r(512);
        g_trapped_count.store(0, std::memory_order_relaxed);
        g_trap_allocs.store(true, std::memory_order_release);
        for (int b = 0; b < 8; ++b) {
            sin_engine_process(eng, out_l.data(), out_r.data(), 512);
        }
        g_trap_allocs.store(false, std::memory_order_release);
        CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed when active probes capture audio");

        std::vector<float> p10(4096, 0.0f), p11(4096, 0.0f), p_unprobed(4096, 0.0f);
        const uint32_t r10 = sin_engine_read_probe_samples(eng, 10, 0, p10.data(), 4096);
        const uint32_t r11 = sin_engine_read_probe_samples(eng, 11, -1, p11.data(), 4096);
        const uint32_t r1  = sin_engine_read_probe_samples(eng, 1, -1, p_unprobed.data(), 4096);
        CHECK(r10 == 4096 && r11 == 4096, "expected 4096 probe samples for active probes");
        CHECK(r1 == 0, "unprobed master bus must return 0 samples");

        float max10 = 0.0f, max11 = 0.0f;
        for (float v : p10) max10 = std::max(max10, std::abs(v));
        for (float v : p11) max11 = std::max(max11, std::abs(v));
        CHECK(max10 > 0.22f && max10 < 0.27f, "bus 10 post-clipper probe must reflect -12dB ceiling (~0.251) and not leak 4kHz");
        CHECK(max11 > 0.36f && max11 < 0.43f, "bus 11 probe must reflect isolated 0.4 amplitude 4kHz signal");

        // Verify clearing probes detaches cleanly
        sin_engine_set_probes(eng, nullptr, 0);
        CHECK(sin_engine_read_probe_samples(eng, 10, 0, p10.data(), 4096) == 0, "cleared probe must return 0");
        sin_engine_destroy(eng);
    }

    // 2. sin_engine_render_bus_peaks: post-FX per-bus & master peaks + col_warmup_frames
    {
        SinEngineConfig cfg{sr, 512, 1};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(eng != nullptr, "peak eval engine create failed");

        constexpr uint32_t N = 4800; // 100ms
        std::vector<float> src_a(N, 0.8f);
        std::vector<float> src_b(N, 0.2f);
        CHECK(sin_engine_register_pcm_source(eng, 1, src_a.data(), src_a.data(), N, sr, 981) == 0, "reg a");
        CHECK(sin_engine_register_pcm_source(eng, 2, src_b.data(), src_b.data(), N, sr, 982) == 0, "reg b");

        SinBusDesc buses[3] = {
            {10, 1, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
            {11, 1, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
            {1,  0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}},
        };
        SinClipDesc clips[2] = {
            {1, 1, 10, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0},
            {2, 2, 11, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0},
        };
        SinChainStageDesc st{};
        st.bus_id = 10; st.stage_index = 0; st.processor_type = SIN_PROC_CLIPPER;
        st.enabled = 1; st.num_params = 5;
        st.params[0] = 0.0f; st.params[1] = 0.0f; st.params[2] = -12.0f; st.params[3] = 0.5f; st.params[4] = 0.0f;
        CHECK(sin_engine_load_plan_with_chains(eng, buses, 3, clips, 2, &st, 1, 0.1, 120.0) == 0, "load peak plan");

        const SinBusId bids[2] = {10, 11};
        const uint32_t cols = 10;
        std::vector<float> m_peaks(cols * 2, 0.0f), b_peaks(2 * cols * 2, 0.0f);
        CHECK(sin_engine_render_bus_peaks(eng, 0.0, 0.1, cols, 0, 128, bids, 2, m_peaks.data(), b_peaks.data()) == 0,
              "render_bus_peaks failed");

        // Bus 10 clipped at -12dB (~0.251), Bus 11 untouched (0.2), Master = ~0.451
        CHECK(std::abs(b_peaks[1] - 0.2512f) < 0.02f, "bus 10 peak must reflect -12dB clipper");
        CHECK(std::abs(b_peaks[cols * 2 + 1] - 0.2f) < 0.01f, "bus 11 peak must stay 0.2");
        CHECK(std::abs(m_peaks[1] - 0.4512f) < 0.03f, "master peak must equal bus10 + bus11");

        // Raise clipper ceiling to 0dB -> bus 10 jumps back to 0.8 and master to 1.0
        sin_engine_set_stage_param(eng, 10, 0, 2, 0.0f, 0.0f);
        CHECK(sin_engine_render_bus_peaks(eng, 0.0, 0.1, cols, 0, 128, bids, 2, m_peaks.data(), b_peaks.data()) == 0,
              "render_bus_peaks 2nd call failed");
        CHECK(std::abs(b_peaks[1] - 0.8f) < 0.02f, "bus 10 peak must reflect updated 0dB ceiling (0.8)");
        CHECK(std::abs(b_peaks[cols * 2 + 1] - 0.2f) < 0.01f, "bus 11 peak must remain 0.2");
        CHECK(std::abs(m_peaks[1] - 1.0f) < 0.02f, "master peak must update to 1.0");

        sin_engine_destroy(eng);
    }

    return 0;
}

static int test_noise_gate() {
    const uint32_t sr = 48000;
    SinEngineConfig cfg{sr, 512, 1};
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "noise_gate engine create failed");

    // 1. Default floor_db = 0 -> bit-exact passthrough & zero allocations
    constexpr uint32_t N = 24000; // 0.5s
    std::vector<float> quiet_l(N), quiet_r(N);
    for (uint32_t i = 0; i < N; ++i) {
        const float s = 0.002f * std::sin(2.0f * 3.14159265f * 200.0f * static_cast<float>(i) / static_cast<float>(sr)); // ~ -54 dBFS
        quiet_l[i] = s;
        quiet_r[i] = s;
    }
    CHECK(sin_engine_register_pcm_source(eng, 1, quiet_l.data(), quiet_r.data(), N, sr, 991) == 0, "reg quiet");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{1, 1, 1, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

    SinChainStageDesc ng{};
    ng.bus_id = 1;
    ng.stage_index = 0;
    ng.processor_type = SIN_PROC_NOISE_GATE;
    ng.enabled = 1;
    ng.num_params = 9;
    ng.params[0] = -40.0f; // threshold_db
    ng.params[1] = 3.0f;   // hysteresis_db
    ng.params[2] = 3.0f;   // ratio
    ng.params[3] = 0.0f;   // floor_db (neutral)
    ng.params[4] = 6.0f;   // knee_db
    ng.params[5] = 1.0f;   // attack_ms
    ng.params[6] = 30.0f;  // hold_ms
    ng.params[7] = 120.0f; // release_ms
    ng.params[8] = 0.0f;   // delta

    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &ng, 1, 0.0, 120.0) == 0, "load default noise_gate");
    std::vector<float> out_l(512), out_r(512);
    g_trapped_count.store(0, std::memory_order_relaxed);
    g_trap_allocs.store(true, std::memory_order_release);
    sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    g_trap_allocs.store(false, std::memory_order_release);
    CHECK(g_trapped_count.load() == 0, "ZERO heap allocs allowed in NoiseGate process()");
    for (uint32_t i = 0; i < 512; ++i) {
        CHECK(std::abs(out_l[i] - quiet_l[i]) < 1e-6f && std::abs(out_r[i] - quiet_r[i]) < 1e-6f,
              "NoiseGate default floor=0 must be bit-exact passthrough");
    }

    // 2. Downward expansion below threshold (ratio 3:1, floor -24 dB, knee 0)
    sin_engine_reset(eng);
    sin_engine_set_stage_param(eng, 1, 0, 0, -30.0f, 0.0f); // threshold = -30 dB
    sin_engine_set_stage_param(eng, 1, 0, 1, 0.0f, 0.0f);   // hysteresis = 0
    sin_engine_set_stage_param(eng, 1, 0, 2, 3.0f, 0.0f);   // ratio = 3:1
    sin_engine_set_stage_param(eng, 1, 0, 3, -24.0f, 0.0f); // floor = -24 dB
    sin_engine_set_stage_param(eng, 1, 0, 4, 0.0f, 0.0f);   // knee = 0
    sin_engine_set_stage_param(eng, 1, 0, 6, 0.0f, 0.0f);   // hold = 0
    sin_engine_set_stage_param(eng, 1, 0, 7, 15.0f, 0.0f);  // fast release = 15ms

    for (int b = 0; b < 20; ++b) {
        sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    }
    float exp_peak = 0.0f;
    for (uint32_t i = 0; i < 512; ++i) {
        exp_peak = std::max(exp_peak, std::abs(out_l[i]));
    }
    // Input is ~ -54 dBFS (0.002). Floor -24 dB => ~0.002 * 10^(-24/20) = ~0.000126
    CHECK(exp_peak > 0.00005f && exp_peak < 0.0003f, "Expander floor -24dB must smoothly attenuate without full kill");

    SinStageMeter gr_meters[4]{};
    SinStageMeter in_peaks[4]{};
    CHECK(sin_engine_read_stage_meters(eng, gr_meters, 4) == 1, "expected 1 noise_gate stage meter");
    CHECK(sin_engine_read_stage_input_peaks(eng, in_peaks, 4) == 1, "expected 1 noise_gate input peak");
    CHECK(gr_meters[0].meter_value < -15.0f, "NoiseGate GR meter must report strong negative GR");
    CHECK(in_peaks[0].meter_value > 0.001f && in_peaks[0].meter_value < 0.003f, "NoiseGate input peak must reflect pre-stage level");

    // 3. Hard gate full kill (ratio = 20, floor = -96) decays to exact 0.0f silence
    sin_engine_set_stage_param(eng, 1, 0, 2, 20.0f, 0.0f);  // inf:1
    sin_engine_set_stage_param(eng, 1, 0, 3, -96.0f, 0.0f); // -inf kill
    sin_engine_set_stage_param(eng, 1, 0, 7, 5.0f, 0.0f);   // 5ms release
    for (int b = 0; b < 30; ++b) {
        sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    }
    float kill_peak = 0.0f;
    for (uint32_t i = 0; i < 512; ++i) {
        kill_peak = std::max(kill_peak, std::abs(out_l[i]));
    }
    CHECK(kill_peak == 0.0f, "Hard gate with floor=-96 must snap to exact 0.0f digital silence");

    // 4. Delta audition: wet + delta == dry, plus hysteresis+hold keeps gate open on tone -> bleed step
    sin_engine_reset(eng);
    std::vector<float> step_buf(N);
    for (uint32_t i = 0; i < N; ++i) {
        const float amp = (i < 4800) ? 0.5f : 0.1f; // -6 dBFS -> -20 dBFS
        step_buf[i] = amp * std::sin(2.0f * 3.14159265f * 250.0f * static_cast<float>(i) / static_cast<float>(sr));
    }
    CHECK(sin_engine_register_pcm_source(eng, 2, step_buf.data(), step_buf.data(), N, sr, 992) == 0, "reg step");
    SinClipDesc step_clip{2, 2, 1, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

    ng.params[0] = -15.0f; // open threshold = -15 dB
    ng.params[1] = 8.0f;   // hysteresis = 8 dB -> close threshold = -23 dB (0.1 amp = -20 dB stays open!)
    ng.params[2] = 20.0f;  // hard gate
    ng.params[3] = -96.0f; // -inf kill
    ng.params[4] = 0.0f;
    ng.params[5] = 0.5f;
    ng.params[6] = 20.0f;
    ng.params[7] = 20.0f;
    ng.params[8] = 0.0f;
    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &step_clip, 1, &ng, 1, 0.0, 120.0) == 0, "load hyst plan");

    for (int b = 0; b < 20; ++b) {
        sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    }
    float hyst_peak = 0.0f;
    for (uint32_t i = 0; i < 512; ++i) {
        hyst_peak = std::max(hyst_peak, std::abs(out_l[i]));
    }
    CHECK(hyst_peak > 0.09f, "Hysteresis must hold gate open at -20 dBFS between -23 dB close and -15 dB open");

    // Verify wet + delta == dry under partial attenuation
    SinChainStageDesc wet_stage = ng;
    wet_stage.params[0] = -10.0f;
    wet_stage.params[1] = 0.0f;
    wet_stage.params[2] = 3.0f;
    wet_stage.params[3] = -24.0f;
    wet_stage.params[6] = 0.0f;
    wet_stage.params[8] = 0.0f;
    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &wet_stage, 1, 0.0, 120.0) == 0, "load wet");
    sin_engine_reset(eng);
    std::vector<float> wet_l(1024), wet_r(1024);
    sin_engine_process(eng, wet_l.data(), wet_r.data(), 1024);

    wet_stage.params[8] = 1.0f;
    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &wet_stage, 1, 0.0, 120.0) == 0, "load delta");
    sin_engine_reset(eng);
    std::vector<float> del_l(1024), del_r(1024);
    sin_engine_process(eng, del_l.data(), del_r.data(), 1024);
    for (uint32_t i = 0; i < 1024; ++i) {
        CHECK(std::abs((wet_l[i] + del_l[i]) - quiet_l[i]) < 1e-5f, "NoiseGate wet + delta must equal dry");
    }

    sin_engine_destroy(eng);
    return 0;
}

static int test_convolver_zero_latency_and_zero_alloc() {
    SinEngineConfig cfg{};
    cfg.sample_rate = 48000;
    cfg.max_block_size = 256;
    cfg.offline_mode = 1;
    SinEngine* eng = sin_engine_create(&cfg);
    CHECK(eng != nullptr, "convolver engine create failed");

    // 1. Unit impulse input at frame 0 (and another at frame 200) -> verify 3-tier zero-latency alignment
    constexpr uint32_t N = 2048;
    std::vector<float> dry_l(N, 0.0f), dry_r(N, 0.0f);
    dry_l[0] = 1.0f; dry_r[0] = 1.0f;
    dry_l[200] = 0.5f; dry_r[200] = 0.5f;
    CHECK(sin_engine_register_pcm_source(eng, 1, dry_l.data(), dry_r.data(), N, 48000, 101) == 0, "reg dry");

    // Multi-tap IR hitting Head (tap 10), Mid (tap 100), and Tail (tap 700)
    constexpr uint32_t IR_LEN = 1200;
    std::vector<float> ir_l(IR_LEN, 0.0f), ir_r(IR_LEN, 0.0f);
    ir_l[10] = 0.8f;  ir_r[10] = 0.4f;
    ir_l[100] = 0.5f; ir_r[100] = 0.25f;
    ir_l[700] = 0.3f; ir_r[700] = 0.6f;
    CHECK(sin_engine_register_pcm_source(eng, 2, ir_l.data(), ir_r.data(), IR_LEN, 48000, 202) == 0, "reg ir");

    SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
    SinClipDesc clip{1, 1, 1, 0, N, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

    // 1a. Empty IR (resource_source_id == 0) must pass dry through untouched
    SinChainStageDesc empty_conv{};
    empty_conv.bus_id = 1;
    empty_conv.stage_index = 0;
    empty_conv.processor_type = SIN_PROC_CONVOLVER;
    empty_conv.enabled = 1;
    empty_conv.num_params = 7;
    empty_conv.resource_source_id = 0;
    empty_conv.params[0] = 100.0f; // mix 100%
    empty_conv.params[1] = 0.0f;   // predelay
    empty_conv.params[2] = 20.0f;  // low_cut
    empty_conv.params[3] = 20000.0f; // high_cut
    empty_conv.params[4] = 100.0f; // width
    empty_conv.params[5] = 0.0f;   // output_db
    empty_conv.params[6] = 0.0f;   // auto_gain off
    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &empty_conv, 1, 0.0, 120.0) == 0, "load empty conv");
    sin_engine_reset(eng);
    std::vector<float> out_l(N, 0.0f), out_r(N, 0.0f);
    sin_engine_process(eng, out_l.data(), out_r.data(), N);
    CHECK(std::abs(out_l[0] - 1.0f) < 1e-6f && std::abs(out_l[200] - 0.5f) < 1e-6f, "empty IR must pass dry");

    // 1b. Loaded IR: 100% wet, auto_gain OFF -> exact 0-latency linear convolution + zero heap allocations!
    SinChainStageDesc conv = empty_conv;
    conv.resource_source_id = 2;
    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &conv, 1, 0.0, 120.0) == 0, "load ir conv");
    sin_engine_reset(eng);

    std::fill(out_l.begin(), out_l.end(), 0.0f);
    std::fill(out_r.begin(), out_r.end(), 0.0f);
    g_trapped_count.store(0, std::memory_order_relaxed);
    g_trap_allocs.store(true, std::memory_order_release);
    for (uint32_t off = 0; off < N; off += 128) {
        sin_engine_process(eng, out_l.data() + off, out_r.data() + off, 128);
    }
    g_trap_allocs.store(false, std::memory_order_release);
    CHECK(g_trapped_count.load() == 0, "ZERO heap allocations allowed inside convolver sin_engine_process()");

    // Verify exact taps from impulse at 0 and impulse at 200 across Head, Mid, Tail!
    CHECK(std::abs(out_l[10] - 0.8f) < 1e-4f, "Head tap L mismatch");
    CHECK(std::abs(out_r[10] - 0.4f) < 1e-4f, "Head tap R mismatch");
    CHECK(std::abs(out_l[100] - 0.5f) < 1e-4f, "Mid tap L mismatch");
    CHECK(std::abs(out_r[100] - 0.25f) < 1e-4f, "Mid tap R mismatch");
    CHECK(std::abs(out_l[700] - 0.3f) < 1e-4f, "Tail tap L mismatch");
    CHECK(std::abs(out_r[700] - 0.6f) < 1e-4f, "Tail tap R mismatch");
    CHECK(std::abs(out_l[210] - 0.4f) < 1e-4f, "Impulse@200 Head tap L mismatch");
    CHECK(std::abs(out_l[300] - 0.25f) < 1e-4f, "Impulse@200 Mid tap L mismatch");
    CHECK(std::abs(out_l[900] - 0.15f) < 1e-4f, "Impulse@200 Tail tap L mismatch");
    CHECK(std::abs(out_r[900] - 0.30f) < 1e-4f, "Impulse@200 Tail tap R mismatch");

    // 2. Verify Width = 0% collapses stereo wet output to mono (L == R)
    SinChainStageDesc mono_conv = conv;
    mono_conv.params[4] = 0.0f; // width 0%
    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &mono_conv, 1, 0.0, 120.0) == 0, "load mono width");
    sin_engine_reset(eng);
    sin_engine_process(eng, out_l.data(), out_r.data(), N);
    CHECK(std::abs(out_l[10] - out_r[10]) < 1e-5f && std::abs(out_l[10] - 0.6f) < 1e-4f, "Width 0% must mono-sum wet");

    // 3. Verify Pre-delay = 10 ms (480 samples at 48 kHz) shifts tap 10 to sample 490
    SinChainStageDesc pd_conv = conv;
    pd_conv.params[1] = 10.0f;
    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &pd_conv, 1, 0.0, 120.0) == 0, "load predelay");
    sin_engine_reset(eng);
    sin_engine_process(eng, out_l.data(), out_r.data(), N);
    CHECK(std::abs(out_l[10]) < 1e-5f, "Predelay 10ms must silence unshifted tap 10");
    CHECK(std::abs(out_l[490] - 0.8f) < 1e-4f, "Predelay 10ms must shift tap 10 to 490");

    // 4. Verify Auto-Gain ON normalizes IR energy and >4.0s IR truncates safely without crash/alloc
    constexpr uint32_t LONG_IR = 48000 * 5; // 5.0s > 4.0s cap
    std::vector<float> long_ir(LONG_IR, 0.0f);
    long_ir[0] = 0.25f;
    long_ir[LONG_IR - 10] = 0.5f; // beyond 4.0s cap -> must be truncated away
    CHECK(sin_engine_register_pcm_source(eng, 3, long_ir.data(), long_ir.data(), LONG_IR, 48000, 303) == 0, "reg long ir");
    SinChainStageDesc ag_conv = conv;
    ag_conv.resource_source_id = 3;
    ag_conv.params[6] = 1.0f; // auto_gain ON -> 0.25 scales to 1.0
    CHECK(sin_engine_load_plan_with_chains(eng, &master, 1, &clip, 1, &ag_conv, 1, 0.0, 120.0) == 0, "load long ag");
    sin_engine_reset(eng);
    sin_engine_process(eng, out_l.data(), out_r.data(), 512);
    CHECK(std::abs(out_l[0] - 1.0f) < 1e-4f, "Auto-gain ON must normalize 0.25 impulse to 1.0");

    sin_engine_destroy(eng);
    return 0;
}

static int test_offline_stream_parity_and_sequential_reads() {
    namespace fs = std::filesystem;
    fs::path tmp_dir = fs::temp_directory_path() / "sin_dsp_test_offline_parity";
    fs::create_directories(tmp_dir);
    fs::path wav_path = tmp_dir / "parity_35s.wav";
    fs::remove(wav_path);

    // 35s @ 8kHz mono (280,000 frames > kRamResidentMaxSeconds=30s and > 262,144 ring cap!)
    const uint32_t sr = 8000;
    const uint32_t frames = sr * 35;
    std::vector<float> samples(frames);
    for (uint32_t i = 0; i < frames; ++i) {
        samples[i] = 0.4f * std::sin(2.0f * 3.14159265f * 137.0f * i / static_cast<float>(sr))
                   + 0.2f * std::cos(2.0f * 3.14159265f * 311.0f * i / static_cast<float>(sr));
    }
    CHECK(write_wav_pcm16(wav_path, samples, sr), "write parity wav failed");

    // 1. Direct DiskStreamReader check: full sequential read across ring wrap + EOF must do <= 1 seek
    {
        sin_dsp::ShareSafeVfs offline_vfs(true);
        sin_dsp::DiskStreamReader reader;
        CHECK(reader.open(wav_path.string(), &offline_vfs, true), "open offline reader failed");
        CHECK(static_cast<uint32_t>(reader.total_frames()) == frames, "reader frame count mismatch");

        std::vector<float> dl(4096), dr(4096);
        uint32_t off = 0;
        float max_err = 0.0f;
        while (off < frames) {
            const uint32_t n = std::min<uint32_t>(4096, frames - off);
            std::fill(dl.begin(), dl.begin() + n, 0.0f);
            std::fill(dr.begin(), dr.begin() + n, 0.0f);
            reader.read_block_offline(static_cast<int64_t>(off), static_cast<int64_t>(n), dl.data(), dr.data(), 1.0f);
            for (uint32_t i = 0; i < n; ++i) {
                max_err = std::max(max_err, std::abs(dl[i] - samples[off + i]));
            }
            off += n;
        }
        CHECK(max_err < 1e-3f, "read_block_offline PCM mismatch");
        CHECK(reader.seek_count() <= 1, "sequential offline streaming must perform at most 1 seek (no backward seek thrashing)");
    }

    // 2. Full engine RAM vs Streaming parity: full [0.0, 1.0] @ 1.0x and mid-crop [0.2, 0.7] @ 1.05x
    auto render_full = [&](int force_ram, double c0, double c1, float rate, std::vector<float>& out_l, std::vector<float>& out_r) -> int {
        SinEngineConfig cfg{sr, 4096, 1};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(eng != nullptr, "parity engine create");
        CHECK(sin_engine_register_file_source(eng, 1, wav_path.string().c_str(), force_ram) == 0, "reg wav");
        SinSourceInfo info{};
        CHECK(sin_engine_get_source_info(eng, 1, &info) == 0, "src info");
        CHECK(info.is_streaming == (force_ram ? 0u : 1u), "streaming flag mismatch");

        SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{1, 1, 1, 0, 0, c0, c1, 1.0f, rate, 0, 0, 0, 0};
        CHECK(sin_engine_load_plan(eng, &master, 1, &clip, 1, 0.0, 120.0) == 0, "load parity plan");

        const uint32_t total = static_cast<uint32_t>(
            std::ceil(((c1 - c0) * static_cast<double>(frames)) / static_cast<double>(rate))
        );
        out_l.assign(total, 0.0f);
        out_r.assign(total, 0.0f);
        uint32_t pos = 0;
        while (pos < total) {
            const uint32_t n = std::min<uint32_t>(4096, total - pos);
            sin_engine_process(eng, out_l.data() + pos, out_r.data() + pos, n);
            pos += n;
        }
        sin_engine_destroy(eng);
        return 0;
    };

    std::vector<float> ram_l, ram_r, str_l, str_r;
    if (render_full(1, 0.0, 1.0, 1.0f, ram_l, ram_r) != 0) return 1;
    if (render_full(0, 0.0, 1.0, 1.0f, str_l, str_r) != 0) return 1;
    CHECK(ram_l.size() == str_l.size() && !ram_l.empty(), "unity parity size mismatch");
    float max_unity_diff = 0.0f;
    for (size_t i = 0; i < ram_l.size(); ++i) {
        max_unity_diff = std::max(max_unity_diff, std::abs(ram_l[i] - str_l[i]));
        max_unity_diff = std::max(max_unity_diff, std::abs(ram_r[i] - str_r[i]));
    }
    CHECK(max_unity_diff < 1e-6f, "RAM vs offline streaming unity parity mismatch");

    if (render_full(1, 0.2, 0.7, 1.05f, ram_l, ram_r) != 0) return 1;
    if (render_full(0, 0.2, 0.7, 1.05f, str_l, str_r) != 0) return 1;
    CHECK(ram_l.size() == str_l.size() && !ram_l.empty(), "resampled parity size mismatch");
    float max_rs_diff = 0.0f;
    for (size_t i = 0; i < ram_l.size(); ++i) {
        max_rs_diff = std::max(max_rs_diff, std::abs(ram_l[i] - str_l[i]));
        max_rs_diff = std::max(max_rs_diff, std::abs(ram_r[i] - str_r[i]));
    }
    CHECK(max_rs_diff < 1e-5f, "RAM vs offline streaming resampled parity mismatch");

    std::error_code ec;
    fs::remove(wav_path, ec);
    fs::remove(tmp_dir, ec);
    return 0;
}

static int test_gain_region_breakpoints() {
    constexpr uint32_t sr = 10000;
    constexpr uint32_t N = 10000; // 1.0s DC = 1.0
    std::vector<float> dc(N, 1.0f);

    // 1. Offline ramp-in, flat -3 dB, ramp-out, after region + zero-alloc trap
    {
        SinEngineConfig cfg{sr, 256, 1};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(eng != nullptr, "region engine create failed");
        CHECK(sin_engine_register_pcm_source(eng, 1, dc.data(), dc.data(), N, sr, 9001) == 0, "reg dc");

        SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{1, 1, 1, 0, 0, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};

        const float dip = std::pow(10.0f, -3.0f / 20.0f); // ~0.70794578
        SinGainBreakpointDesc bps[4] = {
            {1, SIN_AUTO_POST_GAIN, 0.20, 1.0f, 0},
            {1, SIN_AUTO_POST_GAIN, 0.22, dip,  0},
            {1, SIN_AUTO_POST_GAIN, 0.38, dip,  0},
            {1, SIN_AUTO_POST_GAIN, 0.40, 1.0f, 0},
        };
        CHECK(sin_engine_load_plan_v2(eng, &master, 1, &clip, 1, nullptr, 0, bps, 4, 1.0, 120.0) == 0, "load_plan_v2");

        std::vector<float> out_l(N, 0.0f), out_r(N, 0.0f);
        g_trapped_count.store(0, std::memory_order_relaxed);
        g_trap_allocs.store(true, std::memory_order_release);
        for (uint32_t off = 0; off < N; off += 256) {
            const uint32_t blk = std::min<uint32_t>(256, N - off);
            sin_engine_process(eng, out_l.data() + off, out_r.data() + off, blk);
        }
        g_trap_allocs.store(false, std::memory_order_release);
        CHECK(g_trapped_count.load() == 0, "ZERO heap allocations allowed with gain breakpoints");

        CHECK(std::abs(out_l[1000] - 1.0f) < 1e-6f, "before region must be unity");
        CHECK(std::abs(out_l[2100] - 0.5f * (1.0f + dip)) < 1e-4f, "ramp-in midpoint must be linear");
        CHECK(std::abs(out_l[3000] - dip) < 1e-6f, "inside region must be -3 dB");
        CHECK(std::abs(out_l[3900] - 0.5f * (1.0f + dip)) < 1e-4f, "ramp-out midpoint must be linear");
        CHECK(std::abs(out_l[5000] - 1.0f) < 1e-6f, "after region must be unity");

        // 2. Zero-ramp instantaneous step [0.5, 0.6) at 0.5x
        SinGainBreakpointDesc step_bps[4] = {
            {1, SIN_AUTO_POST_GAIN, 0.50, 1.0f, 0},
            {1, SIN_AUTO_POST_GAIN, 0.50, 0.5f, 0},
            {1, SIN_AUTO_POST_GAIN, 0.60, 0.5f, 0},
            {1, SIN_AUTO_POST_GAIN, 0.60, 1.0f, 0},
        };
        CHECK(sin_engine_load_plan_v2(eng, &master, 1, &clip, 1, nullptr, 0, step_bps, 4, 1.0, 120.0) == 0, "load step");
        sin_engine_reset(eng);
        sin_engine_process(eng, out_l.data(), out_r.data(), N);
        CHECK(std::abs(out_l[4999] - 1.0f) < 1e-6f, "just before 0ms step must be 1.0");
        CHECK(std::abs(out_l[5000] - 0.5f) < 1e-6f, "at 0ms step start must be 0.5");
        CHECK(std::abs(out_l[5999] - 0.5f) < 1e-6f, "just before 0ms step end must be 0.5");
        CHECK(std::abs(out_l[6000] - 1.0f) < 1e-6f, "at 0ms step end must be 1.0");

        sin_engine_destroy(eng);
    }

    // 3. PreGain vs PostGain around a hard clipper (threshold -6 dB -> ~0.5)
    {
        SinEngineConfig cfg{sr, 256, 1};
        SinEngine* eng = sin_engine_create(&cfg);
        CHECK(sin_engine_register_pcm_source(eng, 1, dc.data(), dc.data(), N, sr, 9002) == 0, "reg dc2");
        SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{1, 1, 1, 0, 0, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};
        SinChainStageDesc stage{};
        stage.bus_id = 1;
        stage.stage_index = 0;
        stage.processor_type = SIN_PROC_CLIPPER;
        stage.enabled = 1;
        stage.num_params = 5;
        stage.params[0] = 0.0f;  // mode = Hard
        stage.params[1] = 0.0f;  // drive_db = 0
        stage.params[2] = -6.0f; // ceiling_db = -6 dB (~0.501)
        stage.params[3] = 0.0f;  // softness = 0
        stage.params[4] = 0.0f;  // output_db = 0

        SinGainBreakpointDesc pre_bps[4] = {
            {1, SIN_AUTO_PRE_GAIN, 0.20, 1.0f, 0},
            {1, SIN_AUTO_PRE_GAIN, 0.20, 0.25f, 0},
            {1, SIN_AUTO_PRE_GAIN, 0.40, 0.25f, 0},
            {1, SIN_AUTO_PRE_GAIN, 0.40, 1.0f, 0},
        };
        CHECK(sin_engine_load_plan_v2(eng, &master, 1, &clip, 1, &stage, 1, pre_bps, 4, 1.0, 120.0) == 0, "load pre");
        std::vector<float> pre_l(N), pre_r(N);
        sin_engine_process(eng, pre_l.data(), pre_r.data(), N);

        SinGainBreakpointDesc post_bps[4] = {
            {1, SIN_AUTO_POST_GAIN, 0.20, 1.0f, 0},
            {1, SIN_AUTO_POST_GAIN, 0.20, 0.25f, 0},
            {1, SIN_AUTO_POST_GAIN, 0.40, 0.25f, 0},
            {1, SIN_AUTO_POST_GAIN, 0.40, 1.0f, 0},
        };
        CHECK(sin_engine_load_plan_v2(eng, &master, 1, &clip, 1, &stage, 1, post_bps, 4, 1.0, 120.0) == 0, "load post");
        std::vector<float> post_l(N), post_r(N);
        sin_engine_reset(eng);
        sin_engine_process(eng, post_l.data(), post_r.data(), N);

        // Pre-gain dips 1.0 -> 0.25 BEFORE clipper, so output stays 0.25 (below ceiling ~0.5)
        // Post-gain dips AFTER clipper, so clipped signal (~0.5) is scaled by 0.25 -> ~0.125
        CHECK(std::abs(pre_l[3000] - 0.25f) < 0.02f, "pre_gain dip must occur before clipper stage");
        CHECK(post_l[3000] < pre_l[3000] * 0.7f, "post_gain dip must occur after clipper stage");
        sin_engine_destroy(eng);
    }

    // 4. RT seek into region, loop wrap across region, pause/resume & RT-vs-offline parity
    {
        SinEngineConfig rt_cfg{sr, 256, 0};
        SinEngine* rt = sin_engine_create(&rt_cfg);
        CHECK(sin_engine_register_pcm_source(rt, 1, dc.data(), dc.data(), N, sr, 9003) == 0, "reg rt");
        SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{1, 1, 1, 0, 0, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};
        const float dip = 0.5f;
        SinGainBreakpointDesc bps[4] = {
            {1, SIN_AUTO_POST_GAIN, 0.20, 1.0f, 0},
            {1, SIN_AUTO_POST_GAIN, 0.20, dip,  0},
            {1, SIN_AUTO_POST_GAIN, 0.40, dip,  0},
            {1, SIN_AUTO_POST_GAIN, 0.40, 1.0f, 0},
        };
        CHECK(sin_engine_load_plan_v2(rt, &master, 1, &clip, 1, nullptr, 0, bps, 4, 1.0, 120.0) == 0, "load rt");

        // Seek directly into the middle of the region (0.30s) and skip declick tail
        sin_engine_set_transport(rt, 1, 0.30, 120.0, 0.15, 0.45, 1);
        std::vector<float> rt_l(2500, 0.0f), rt_r(2500, 0.0f);
        sin_engine_process(rt, rt_l.data(), rt_r.data(), 2500);
        // After 5ms declick (50 frames), playhead 0.305s -> 0.399s is inside region (0.5)
        CHECK(std::abs(rt_l[200] - dip) < 1e-4f, "seek into region must evaluate dip gain");
        // At frame 1000 -> playhead 0.40s..0.449s is outside region (1.0)
        CHECK(std::abs(rt_l[1200] - 1.0f) < 1e-4f, "after region in RT must restore 1.0");
        // Loop wrapped at 0.45s -> 0.15s (frame 1500), so at frame 2100 -> 0.21s (inside region again = 0.5!)
        CHECK(std::abs(rt_l[2100] - dip) < 1e-4f, "loop wrap must re-enter region cleanly");

        // Pause inside region, then resume -> still produces exact dip gain
        sin_engine_set_transport(rt, 0, 0.30, 120.0, 0.0, 0.0, 0);
        std::vector<float> paused_l(512, 0.0f), paused_r(512, 0.0f);
        sin_engine_process(rt, paused_l.data(), paused_r.data(), 512);
        sin_engine_set_transport(rt, 1, -1.0, 120.0, 0.0, 0.0, 0);
        sin_engine_process(rt, paused_l.data(), paused_r.data(), 512);
        CHECK(std::abs(paused_l[400] - dip) < 1e-4f, "resume inside region must restore dip gain");

        sin_engine_destroy(rt);
    }

    // 5. Byte-identical output with num_gain_breakpoints == 0 vs load_plan
    {
        SinEngineConfig cfg{sr, 256, 1};
        SinEngine* eng_a = sin_engine_create(&cfg);
        SinEngine* eng_b = sin_engine_create(&cfg);
        CHECK(sin_engine_register_pcm_source(eng_a, 1, dc.data(), dc.data(), 2048, sr, 9004) == 0, "reg a");
        CHECK(sin_engine_register_pcm_source(eng_b, 1, dc.data(), dc.data(), 2048, sr, 9004) == 0, "reg b");
        SinBusDesc master{1, 0, 0.0f, 1.0f, 0.0f, 0.0f, 0.0f, 1.0f, 1.0f, 0, 0, {0, 0}};
        SinClipDesc clip{1, 1, 1, 0, 0, 0.0, 1.0, 1.0f, 1.0f, 0, 0, 0, 0};
        CHECK(sin_engine_load_plan(eng_a, &master, 1, &clip, 1, 0.0, 120.0) == 0, "load a");
        CHECK(sin_engine_load_plan_v2(eng_b, &master, 1, &clip, 1, nullptr, 0, nullptr, 0, 0.0, 120.0) == 0, "load b");
        std::vector<float> al(2048), ar(2048), bl(2048), br(2048);
        sin_engine_process(eng_a, al.data(), ar.data(), 2048);
        sin_engine_process(eng_b, bl.data(), br.data(), 2048);
        CHECK(std::memcmp(al.data(), bl.data(), sizeof(float) * 2048) == 0, "byte-identical L");
        CHECK(std::memcmp(ar.data(), br.data(), sizeof(float) * 2048) == 0, "byte-identical R");
        sin_engine_destroy(eng_a);
        sin_engine_destroy(eng_b);
    }

    return 0;
}

int main() {
    if (test_default_sr_and_unity_passthrough() != 0) return 1;
    if (test_resampling_and_bus_solo_mute() != 0) return 1;
    if (test_disk_streaming_and_windows_non_locking_vfs() != 0) return 1;
    if (test_fades_release_and_looping() != 0) return 1;
    if (test_monotonic_seek_telemetry_and_declick_crossfade() != 0) return 1;
    if (test_dsp_processor_gain_chain() != 0) return 1;
    if (test_multi_producer_cmd_and_live_crop_seek() != 0) return 1;
    if (test_per_bus_rms_and_rt_peak_hold() != 0) return 1;
    if (test_fx_modules_serial_chain_and_meters() != 0) return 1;
    if (test_layered_tile_streamer_zero_alloc_and_fallback() != 0) return 1;
    if (test_layered_tile_time_stretched_unity_tile_read() != 0) return 1;
    if (test_utility_channel_modes_polarity_and_pan() != 0) return 1;
    if (test_compressor_dc_immunity_and_param_eq_double_precision() != 0) return 1;
    if (test_live_probes_and_render_bus_peaks() != 0) return 1;
    if (test_noise_gate() != 0) return 1;
    if (test_convolver_zero_latency_and_zero_alloc() != 0) return 1;
    if (test_offline_stream_parity_and_sequential_reads() != 0) return 1;
    if (test_gain_region_breakpoints() != 0) return 1;
    std::printf("ALL sin_dsp C++ TESTS PASSED!\n");
    return 0;
}
