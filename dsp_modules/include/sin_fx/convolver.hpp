#pragma once

#include "dsp_module_base.hpp"
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <vector>

namespace sin_fx {

/**
 * Lightweight zero-latency 3-tier partitioned FFT stereo convolver.
 *
 * Designed for real-time audio-thread safety:
 *   - Zero external FFT dependencies (built-in Radix-2 Cooley-Tukey FFT).
 *   - Zero heap allocations inside `process()` and `reset()`.
 *   - Ultra-lean 4.0s IR cap (graceful 20 ms raised-cosine fade-out on truncation).
 *   - 3-tier zero-latency architecture (per channel L/R):
 *       Head: 0..63     direct time-domain FIR (0-sample latency)
 *       Mid:  64..511   uniformly partitioned overlap-add FFT (B=64, N=128)
 *       Tail: 512..max  uniformly partitioned overlap-add FFT (B=512, N=1024)
 *
 * Parameter layout (`dsp_modules/manifest.json`, type="convolver", engineId=8):
 *   0: mix         (0..100 %, default 35)
 *   1: predelay_ms (0..250 ms, default 0)
 *   2: low_cut_hz  (20..2000 Hz, default 20, bypassed <= 20.5 Hz)
 *   3: high_cut_hz (500..20000 Hz, default 20000, bypassed >= 19950 Hz)
 *   4: width       (0..200 %, default 100)
 *   5: output_db   (-24..12 dB, default 0)
 *   6: auto_gain   (0..1 bool, default 1)
 */
class ConvolverModule final : public DspModule {
public:
    static constexpr float kMaxIrSeconds = 4.0f;
    static constexpr uint32_t kHeadSize = 64u;
    static constexpr uint32_t kMidBlock = 64u;
    static constexpr uint32_t kMidFft = 128u;
    static constexpr uint32_t kMidBins = (kMidFft / 2u) + 1u; // 65
    static constexpr uint32_t kMaxMidParts = 7u;              // 7 * 64 = 448 (64..511)
    static constexpr uint32_t kTailStart = 512u;
    static constexpr uint32_t kTailBlock = 512u;
    static constexpr uint32_t kTailFft = 1024u;
    static constexpr uint32_t kTailBins = (kTailFft / 2u) + 1u; // 513

    ConvolverModule() noexcept {
        fft_mid_.init(kMidFft);
        fft_tail_.init(kTailFft);
        prepare(48000u, 1024u);
        snap_default_params();
    }

    void prepare(uint32_t sample_rate, uint32_t /*max_block_size*/) noexcept override {
        const uint32_t next_sr = sample_rate > 0 ? sample_rate : 48000u;
        sr_ = next_sr;
        max_predelay_samples_ = static_cast<uint32_t>(std::ceil(0.25f * static_cast<float>(sr_))) + 8u;
        predelay_buf_l_.assign(max_predelay_samples_, 0.0f);
        predelay_buf_r_.assign(max_predelay_samples_, 0.0f);
        predelay_write_ = 0u;
        update_filter_coeffs(true);
    }

    void reset() noexcept override {
        mix_sm_.snap(mix_sm_.target);
        predelay_sm_.snap(predelay_sm_.target);
        low_cut_sm_.snap(low_cut_sm_.target);
        high_cut_sm_.snap(high_cut_sm_.target);
        width_sm_.snap(width_sm_.target);
        out_gain_sm_.snap(out_gain_sm_.target);
        auto_gain_target_sm_.snap(auto_gain_enabled_ ? auto_gain_lin_ : 1.0f);

        std::fill(predelay_buf_l_.begin(), predelay_buf_l_.end(), 0.0f);
        std::fill(predelay_buf_r_.begin(), predelay_buf_r_.end(), 0.0f);
        predelay_write_ = 0u;

        ch_l_.reset_state();
        ch_r_.reset_state();
        hpf_l_.reset();
        hpf_r_.reset();
        lpf_l_.reset();
        lpf_r_.reset();
        update_filter_coeffs(true);
        meter_peak_ = 0.0f;
    }

    /**
     * Load an already-resampled impulse response into the 3-tier partition buffers.
     * Must be called off the audio thread (or before playback starts); performs heap allocation
     * here so `process()` remains strictly zero-allocation.
     */
    void load_ir(const float* ir_l, const float* ir_r, uint32_t num_frames) noexcept {
        if (!ir_l || num_frames == 0u) {
            clear_ir();
            return;
        }

        const uint32_t max_frames = std::max<uint32_t>(
            1u,
            static_cast<uint32_t>(std::lround(static_cast<double>(kMaxIrSeconds) * static_cast<double>(sr_)))
        );
        const bool truncated = num_frames > max_frames;
        const uint32_t len = std::min(num_frames, max_frames);
        const float* src_r = ir_r ? ir_r : ir_l;

        std::vector<float> buf_l(ir_l, ir_l + len);
        std::vector<float> buf_r(src_r, src_r + len);

        if (truncated && len > 8u) {
            const uint32_t fade_n = std::min<uint32_t>(
                len,
                std::max<uint32_t>(16u, static_cast<uint32_t>(std::lround(0.020 * static_cast<double>(sr_))))
            );
            const uint32_t start = len - fade_n;
            for (uint32_t i = 0; i < fade_n; ++i) {
                const float t = static_cast<float>(i) / static_cast<float>(std::max<uint32_t>(1u, fade_n - 1u));
                const float w = 0.5f * (1.0f + std::cos(kPi * t));
                buf_l[start + i] *= w;
                buf_r[start + i] *= w;
            }
        }

        double e_l = 0.0;
        double e_r = 0.0;
        for (uint32_t i = 0; i < len; ++i) {
            const double lv = static_cast<double>(buf_l[i]);
            const double rv = static_cast<double>(buf_r[i]);
            e_l += lv * lv;
            e_r += rv * rv;
        }
        const double avg_e = std::max(1e-8, 0.5 * (e_l + e_r));
        auto_gain_lin_ = std::clamp(static_cast<float>(1.0 / std::sqrt(avg_e)), 0.05f, 20.0f);

        ch_l_.build_partitions(buf_l.data(), len, fft_mid_, fft_tail_);
        ch_r_.build_partitions(buf_r.data(), len, fft_mid_, fft_tail_);
        has_ir_ = true;
        auto_gain_target_sm_.snap(auto_gain_enabled_ ? auto_gain_lin_ : 1.0f);
    }

    void clear_ir() noexcept {
        has_ir_ = false;
        auto_gain_lin_ = 1.0f;
        ch_l_.clear_partitions();
        ch_r_.clear_partitions();
        auto_gain_target_sm_.snap(1.0f);
    }

    bool has_ir() const noexcept { return has_ir_; }
    float auto_gain_linear() const noexcept { return auto_gain_lin_; }

    void set_param(uint32_t param_index, float value, float ramp_ms) noexcept override {
        const float eff_ramp = std::max(0.0f, ramp_ms);
        switch (param_index) {
            case 0: { // mix (0..100 %)
                const float m = std::clamp(value, 0.0f, 100.0f) * 0.01f;
                mix_sm_.set_target(m, eff_ramp, sr_);
                break;
            }
            case 1: { // predelay_ms (0..250 ms)
                const float ms = std::clamp(value, 0.0f, 250.0f);
                const float samp = (ms * 0.001f) * static_cast<float>(sr_);
                predelay_sm_.set_target(std::min(samp, static_cast<float>(max_predelay_samples_ - 2u)), eff_ramp, sr_);
                break;
            }
            case 2: { // low_cut_hz (20..2000 Hz)
                const float f = std::clamp(value, 20.0f, 2000.0f);
                low_cut_sm_.set_target(f, eff_ramp, sr_);
                break;
            }
            case 3: { // high_cut_hz (500..20000 Hz)
                const float f = std::clamp(value, 500.0f, 20000.0f);
                high_cut_sm_.set_target(f, eff_ramp, sr_);
                break;
            }
            case 4: { // width (0..200 %)
                const float w = std::clamp(value, 0.0f, 200.0f) * 0.01f;
                width_sm_.set_target(w, eff_ramp, sr_);
                break;
            }
            case 5: { // output_db (-24..12 dB)
                const float db = std::clamp(value, -24.0f, 12.0f);
                out_gain_sm_.set_target(db_to_lin(db), eff_ramp, sr_);
                break;
            }
            case 6: { // auto_gain (bool)
                auto_gain_enabled_ = (value >= 0.5f);
                auto_gain_target_sm_.set_target(auto_gain_enabled_ ? auto_gain_lin_ : 1.0f, eff_ramp, sr_);
                break;
            }
            default:
                break;
        }
    }

    void process(
        const float* in_l, const float* in_r,
        float* out_l, float* out_r,
        uint32_t num_frames
    ) noexcept override {
        if (!in_l || !in_r || !out_l || !out_r || num_frames == 0u) {
            return;
        }

        if (!has_ir_ || predelay_buf_l_.empty()) {
            float in_pk = 0.0f;
            for (uint32_t i = 0; i < num_frames; ++i) {
                const float dl = in_l[i];
                const float dr = in_r[i];
                in_pk = std::max(in_pk, std::max(std::abs(dl), std::abs(dr)));
                // Advance non-IR smoothers so switching IR later starts settled
                (void)mix_sm_.next();
                (void)predelay_sm_.next();
                (void)low_cut_sm_.next();
                (void)high_cut_sm_.next();
                (void)width_sm_.next();
                (void)auto_gain_target_sm_.next();
                const float g = out_gain_sm_.next();
                out_l[i] = dl * g;
                out_r[i] = dr * g;
            }
            input_peak_ = in_pk;
            meter_peak_ *= 0.85f;
            if (meter_peak_ < 1e-6f) meter_peak_ = 0.0f;
            return;
        }

        const uint32_t pd_cap = static_cast<uint32_t>(predelay_buf_l_.size());
        float in_pk = 0.0f;
        float wet_pk = 0.0f;

        for (uint32_t i = 0; i < num_frames; ++i) {
            const float dl = in_l[i];
            const float dr = in_r[i];
            in_pk = std::max(in_pk, std::max(std::abs(dl), std::abs(dr)));

            // 1. Pre-delay ring write & fractional read
            predelay_buf_l_[predelay_write_] = dl;
            predelay_buf_r_[predelay_write_] = dr;

            const float pd_samp = std::max(0.0f, predelay_sm_.next());
            float pd_l = dl;
            float pd_r = dr;
            if (pd_samp > 1e-4f) {
                const uint32_t d0 = static_cast<uint32_t>(pd_samp);
                const float frac = pd_samp - static_cast<float>(d0);
                const uint32_t idx0 = (predelay_write_ + pd_cap - (d0 % pd_cap)) % pd_cap;
                const uint32_t idx1 = (idx0 + pd_cap - 1u) % pd_cap;
                pd_l = predelay_buf_l_[idx0] + frac * (predelay_buf_l_[idx1] - predelay_buf_l_[idx0]);
                pd_r = predelay_buf_r_[idx0] + frac * (predelay_buf_r_[idx1] - predelay_buf_r_[idx0]);
            }
            predelay_write_ = (predelay_write_ + 1u) % pd_cap;

            // 2. Zero-latency 3-tier partitioned convolution
            float wl = ch_l_.process_sample(pd_l, fft_mid_, fft_tail_);
            float wr = ch_r_.process_sample(pd_r, fft_mid_, fft_tail_);

            // 3. Auto-gain scaling
            const float ag = auto_gain_target_sm_.next();
            wl *= ag;
            wr *= ag;

            // 4. Wet-path 2nd-order Butterworth HPF & LPF
            const float lc = low_cut_sm_.next();
            const float hc = high_cut_sm_.next();
            if (std::abs(lc - cached_low_cut_hz_) > 0.05f || std::abs(hc - cached_high_cut_hz_) > 0.05f) {
                update_filter_coeffs(false, lc, hc);
            }
            if (hpf_active_) {
                wl = hpf_l_.process(wl, hpf_coeffs_);
                wr = hpf_r_.process(wr, hpf_coeffs_);
            }
            if (lpf_active_) {
                wl = lpf_l_.process(wl, lpf_coeffs_);
                wr = lpf_r_.process(wr, lpf_coeffs_);
            }

            // 5. Stereo Width on wet signal
            const float width = width_sm_.next();
            if (std::abs(width - 1.0f) > 1e-5f) {
                const float mid = 0.5f * (wl + wr);
                const float side = 0.5f * (wl - wr) * width;
                wl = mid + side;
                wr = mid - side;
            }

            // 6. Linear Dry/Wet blend + Output Gain
            const float mix = mix_sm_.next();
            const float out_gain = out_gain_sm_.next();
            wet_pk = std::max(wet_pk, std::max(std::abs(wl), std::abs(wr)) * mix);

            out_l[i] = ((1.0f - mix) * dl + mix * wl) * out_gain;
            out_r[i] = ((1.0f - mix) * dr + mix * wr) * out_gain;
        }

        input_peak_ = in_pk;
        meter_peak_ = std::max(wet_pk, meter_peak_ * 0.85f);
        if (meter_peak_ < 1e-6f) meter_peak_ = 0.0f;
    }

    float get_meter() const noexcept override { return meter_peak_; }
    float get_input_peak() const noexcept override { return input_peak_; }

private:
    struct Radix2Fft {
        uint32_t n = 0u;
        uint32_t log2_n = 0u;
        std::vector<uint32_t> bitrev;
        std::vector<float> tw_re; // size n/2
        std::vector<float> tw_im; // size n/2

        void init(uint32_t fft_size) noexcept {
            n = fft_size;
            log2_n = 0u;
            for (uint32_t v = n; v > 1u; v >>= 1u) {
                ++log2_n;
            }
            bitrev.resize(n);
            for (uint32_t i = 0; i < n; ++i) {
                uint32_t r = 0u;
                uint32_t x = i;
                for (uint32_t b = 0; b < log2_n; ++b) {
                    r = (r << 1u) | (x & 1u);
                    x >>= 1u;
                }
                bitrev[i] = r;
            }
            const uint32_t half = n / 2u;
            tw_re.resize(half);
            tw_im.resize(half);
            for (uint32_t k = 0; k < half; ++k) {
                const double ang = -2.0 * 3.14159265358979323846 * static_cast<double>(k) / static_cast<double>(n);
                tw_re[k] = static_cast<float>(std::cos(ang));
                tw_im[k] = static_cast<float>(std::sin(ang));
            }
        }

        void transform(float* re, float* im, bool inverse) const noexcept {
            for (uint32_t i = 0; i < n; ++i) {
                const uint32_t j = bitrev[i];
                if (i < j) {
                    std::swap(re[i], re[j]);
                    std::swap(im[i], im[j]);
                }
            }
            const float im_sign = inverse ? -1.0f : 1.0f;
            for (uint32_t len = 2u; len <= n; len <<= 1u) {
                const uint32_t half = len >> 1u;
                const uint32_t step = n / len;
                for (uint32_t start = 0; start < n; start += len) {
                    for (uint32_t k = 0; k < half; ++k) {
                        const uint32_t tw_idx = k * step;
                        const float wr = tw_re[tw_idx];
                        const float wi = tw_im[tw_idx] * im_sign;
                        const uint32_t i0 = start + k;
                        const uint32_t i1 = i0 + half;
                        const float tr = re[i1] * wr - im[i1] * wi;
                        const float ti = re[i1] * wi + im[i1] * wr;
                        re[i1] = re[i0] - tr;
                        im[i1] = im[i0] - ti;
                        re[i0] += tr;
                        im[i0] += ti;
                    }
                }
            }
            if (inverse) {
                const float inv_n = 1.0f / static_cast<float>(n);
                for (uint32_t i = 0; i < n; ++i) {
                    re[i] *= inv_n;
                    im[i] *= inv_n;
                }
            }
        }
    };

    template <uint32_t BlockSize, uint32_t FftSize>
    struct PartitionTier {
        static constexpr uint32_t kBins = (FftSize / 2u) + 1u;

        uint32_t num_parts = 0u;
        uint32_t in_pos = 0u;
        uint32_t fdl_head = 0u;

        // Precomputed IR spectra: num_parts * kBins
        std::vector<float> ir_re;
        std::vector<float> ir_im;

        // Preallocated circular Frequency Delay Line: num_parts * kBins
        std::vector<float> fdl_re;
        std::vector<float> fdl_im;

        // Preallocated time-domain & scratch buffers (zero alloc in process)
        std::array<float, BlockSize> in_buf{};
        std::array<float, BlockSize> out_buf{};
        std::array<float, BlockSize> overlap_buf{};
        std::array<float, FftSize> scratch_re{};
        std::array<float, FftSize> scratch_im{};
        std::array<float, kBins> acc_re{};
        std::array<float, kBins> acc_im{};

        void clear() noexcept {
            num_parts = 0u;
            ir_re.clear();
            ir_im.clear();
            fdl_re.clear();
            fdl_im.clear();
            reset();
        }

        void reset() noexcept {
            in_pos = 0u;
            fdl_head = 0u;
            in_buf.fill(0.0f);
            out_buf.fill(0.0f);
            overlap_buf.fill(0.0f);
            if (!fdl_re.empty()) std::fill(fdl_re.begin(), fdl_re.end(), 0.0f);
            if (!fdl_im.empty()) std::fill(fdl_im.begin(), fdl_im.end(), 0.0f);
        }

        void build(const float* h_seg, uint32_t seg_len, const Radix2Fft& fft) noexcept {
            if (!h_seg || seg_len == 0u) {
                clear();
                return;
            }
            num_parts = (seg_len + BlockSize - 1u) / BlockSize;
            ir_re.assign(static_cast<size_t>(num_parts) * kBins, 0.0f);
            ir_im.assign(static_cast<size_t>(num_parts) * kBins, 0.0f);
            fdl_re.assign(static_cast<size_t>(num_parts) * kBins, 0.0f);
            fdl_im.assign(static_cast<size_t>(num_parts) * kBins, 0.0f);

            for (uint32_t p = 0; p < num_parts; ++p) {
                scratch_re.fill(0.0f);
                scratch_im.fill(0.0f);
                const uint32_t off = p * BlockSize;
                const uint32_t copy_n = std::min(BlockSize, seg_len - off);
                std::memcpy(scratch_re.data(), h_seg + off, sizeof(float) * copy_n);
                fft.transform(scratch_re.data(), scratch_im.data(), false);
                float* dst_re = ir_re.data() + static_cast<size_t>(p) * kBins;
                float* dst_im = ir_im.data() + static_cast<size_t>(p) * kBins;
                std::memcpy(dst_re, scratch_re.data(), sizeof(float) * kBins);
                std::memcpy(dst_im, scratch_im.data(), sizeof(float) * kBins);
            }
            reset();
        }

        float process_sample(float x, const Radix2Fft& fft) noexcept {
            if (num_parts == 0u) return 0.0f;
            const float y = out_buf[in_pos];
            in_buf[in_pos] = x;
            ++in_pos;

            if (in_pos == BlockSize) {
                in_pos = 0u;
                // 1. FFT current input block into FDL head slot
                std::memcpy(scratch_re.data(), in_buf.data(), sizeof(float) * BlockSize);
                std::fill(scratch_re.begin() + BlockSize, scratch_re.end(), 0.0f);
                scratch_im.fill(0.0f);
                fft.transform(scratch_re.data(), scratch_im.data(), false);

                float* slot_re = fdl_re.data() + static_cast<size_t>(fdl_head) * kBins;
                float* slot_im = fdl_im.data() + static_cast<size_t>(fdl_head) * kBins;
                std::memcpy(slot_re, scratch_re.data(), sizeof(float) * kBins);
                std::memcpy(slot_im, scratch_im.data(), sizeof(float) * kBins);

                // 2. Complex multiply-accumulate across partitions (Hermitian half-spectrum)
                acc_re.fill(0.0f);
                acc_im.fill(0.0f);
                for (uint32_t p = 0; p < num_parts; ++p) {
                    const uint32_t f_idx = (fdl_head + num_parts - p) % num_parts;
                    const float* xr = fdl_re.data() + static_cast<size_t>(f_idx) * kBins;
                    const float* xi = fdl_im.data() + static_cast<size_t>(f_idx) * kBins;
                    const float* hr = ir_re.data() + static_cast<size_t>(p) * kBins;
                    const float* hi = ir_im.data() + static_cast<size_t>(p) * kBins;
                    for (uint32_t k = 0; k < kBins; ++k) {
                        acc_re[k] += xr[k] * hr[k] - xi[k] * hi[k];
                        acc_im[k] += xr[k] * hi[k] + xi[k] * hr[k];
                    }
                }

                // 3. Reconstruct Hermitian symmetry & IFFT
                for (uint32_t k = 0; k < kBins; ++k) {
                    scratch_re[k] = acc_re[k];
                    scratch_im[k] = acc_im[k];
                }
                for (uint32_t k = 1u; k < (FftSize / 2u); ++k) {
                    scratch_re[FftSize - k] = acc_re[k];
                    scratch_im[FftSize - k] = -acc_im[k];
                }
                fft.transform(scratch_re.data(), scratch_im.data(), true);

                // 4. Overlap-Add for upcoming block & save tail overlap
                for (uint32_t i = 0; i < BlockSize; ++i) {
                    out_buf[i] = flush_denormal(scratch_re[i] + overlap_buf[i]);
                    overlap_buf[i] = flush_denormal(scratch_re[BlockSize + i]);
                }

                fdl_head = (fdl_head + 1u) % num_parts;
            }
            return y;
        }
    };

    struct ChannelConvolver {
        std::array<float, kHeadSize> head_ir{};
        uint32_t head_len = 0u;
        std::array<float, kHeadSize> head_ring{};
        uint32_t head_pos = 0u;

        PartitionTier<kMidBlock, kMidFft> mid;
        PartitionTier<kTailBlock, kTailFft> tail;

        void clear_partitions() noexcept {
            head_ir.fill(0.0f);
            head_len = 0u;
            mid.clear();
            tail.clear();
            reset_state();
        }

        void reset_state() noexcept {
            head_ring.fill(0.0f);
            head_pos = 0u;
            mid.reset();
            tail.reset();
        }

        void build_partitions(
            const float* ir,
            uint32_t len,
            const Radix2Fft& fft_mid,
            const Radix2Fft& fft_tail
        ) noexcept {
            head_ir.fill(0.0f);
            head_len = std::min(len, kHeadSize);
            if (head_len > 0u) {
                std::memcpy(head_ir.data(), ir, sizeof(float) * head_len);
            }

            if (len > kHeadSize) {
                const uint32_t mid_len = std::min(len - kHeadSize, kTailStart - kHeadSize);
                mid.build(ir + kHeadSize, mid_len, fft_mid);
            } else {
                mid.clear();
            }

            if (len > kTailStart) {
                tail.build(ir + kTailStart, len - kTailStart, fft_tail);
            } else {
                tail.clear();
            }
            reset_state();
        }

        float process_sample(float x, const Radix2Fft& fft_mid, const Radix2Fft& fft_tail) noexcept {
            head_ring[head_pos] = x;
            float y_head = 0.0f;
            for (uint32_t k = 0; k < head_len; ++k) {
                const uint32_t idx = (head_pos + kHeadSize - k) & (kHeadSize - 1u);
                y_head += head_ir[k] * head_ring[idx];
            }
            head_pos = (head_pos + 1u) & (kHeadSize - 1u);

            const float y_mid = mid.process_sample(x, fft_mid);
            const float y_tail = tail.process_sample(x, fft_tail);
            return flush_denormal(y_head + y_mid + y_tail);
        }
    };

    struct BiquadCoeffs {
        float b0 = 1.0f, b1 = 0.0f, b2 = 0.0f, a1 = 0.0f, a2 = 0.0f;
    };

    struct BiquadState {
        double z1 = 0.0, z2 = 0.0;
        void reset() noexcept { z1 = 0.0; z2 = 0.0; }
        float process(float x, const BiquadCoeffs& c) noexcept {
            const double dx = static_cast<double>(x);
            const double y = static_cast<double>(c.b0) * dx + z1;
            z1 = flush_denormal(static_cast<double>(c.b1) * dx - static_cast<double>(c.a1) * y + z2);
            z2 = flush_denormal(static_cast<double>(c.b2) * dx - static_cast<double>(c.a2) * y);
            return static_cast<float>(y);
        }
    };

    void snap_default_params() noexcept {
        mix_sm_.snap(0.35f);
        predelay_sm_.snap(0.0f);
        low_cut_sm_.snap(20.0f);
        high_cut_sm_.snap(20000.0f);
        width_sm_.snap(1.0f);
        out_gain_sm_.snap(1.0f);
        auto_gain_enabled_ = true;
        auto_gain_target_sm_.snap(1.0f);
    }

    void update_filter_coeffs(bool force, float lc_hz = -1.0f, float hc_hz = -1.0f) noexcept {
        const float lc = (lc_hz > 0.0f) ? lc_hz : low_cut_sm_.current;
        const float hc = (hc_hz > 0.0f) ? hc_hz : high_cut_sm_.current;
        if (!force && std::abs(lc - cached_low_cut_hz_) <= 0.05f && std::abs(hc - cached_high_cut_hz_) <= 0.05f) {
            return;
        }
        cached_low_cut_hz_ = lc;
        cached_high_cut_hz_ = hc;

        constexpr float kButterQ = 0.7071067811865476f;
        const float sr_f = static_cast<float>(std::max<uint32_t>(1000u, sr_));

        hpf_active_ = (lc > 20.5f);
        if (hpf_active_) {
            const float f0 = std::clamp(lc, 20.0f, 0.45f * sr_f);
            const float w0 = 2.0f * kPi * (f0 / sr_f);
            const float cw = std::cos(w0);
            const float sw = std::sin(w0);
            const float alpha = sw / (2.0f * kButterQ);
            const float inv_a0 = 1.0f / std::max(1e-12f, 1.0f + alpha);
            const float c = 0.5f * (1.0f + cw);
            hpf_coeffs_ = {
                c * inv_a0,
                -(1.0f + cw) * inv_a0,
                c * inv_a0,
                (-2.0f * cw) * inv_a0,
                (1.0f - alpha) * inv_a0
            };
        } else {
            hpf_l_.reset();
            hpf_r_.reset();
        }

        lpf_active_ = (hc < 19950.0f);
        if (lpf_active_) {
            const float f0 = std::clamp(hc, 20.0f, 0.45f * sr_f);
            const float w0 = 2.0f * kPi * (f0 / sr_f);
            const float cw = std::cos(w0);
            const float sw = std::sin(w0);
            const float alpha = sw / (2.0f * kButterQ);
            const float inv_a0 = 1.0f / std::max(1e-12f, 1.0f + alpha);
            const float c = 0.5f * (1.0f - cw);
            lpf_coeffs_ = {
                c * inv_a0,
                (1.0f - cw) * inv_a0,
                c * inv_a0,
                (-2.0f * cw) * inv_a0,
                (1.0f - alpha) * inv_a0
            };
        } else {
            lpf_l_.reset();
            lpf_r_.reset();
        }
    }

    uint32_t sr_ = 48000u;
    uint32_t max_predelay_samples_ = 12008u;
    std::vector<float> predelay_buf_l_;
    std::vector<float> predelay_buf_r_;
    uint32_t predelay_write_ = 0u;

    Radix2Fft fft_mid_;
    Radix2Fft fft_tail_;
    ChannelConvolver ch_l_;
    ChannelConvolver ch_r_;

    bool has_ir_ = false;
    bool auto_gain_enabled_ = true;
    float auto_gain_lin_ = 1.0f;

    LinearSmoother mix_sm_{};
    LinearSmoother predelay_sm_{};
    LinearSmoother low_cut_sm_{};
    LinearSmoother high_cut_sm_{};
    LinearSmoother width_sm_{};
    LinearSmoother out_gain_sm_{};
    LinearSmoother auto_gain_target_sm_{};

    float cached_low_cut_hz_ = -1.0f;
    float cached_high_cut_hz_ = -1.0f;
    bool hpf_active_ = false;
    bool lpf_active_ = false;
    BiquadCoeffs hpf_coeffs_{};
    BiquadCoeffs lpf_coeffs_{};
    BiquadState hpf_l_{};
    BiquadState hpf_r_{};
    BiquadState lpf_l_{};
    BiquadState lpf_r_{};

    float meter_peak_ = 0.0f;
    float input_peak_ = -1.0f;
};

} // namespace sin_fx
