#pragma once

#include "dsp_module_base.hpp"

namespace sin_fx {

/**
 * Lightweight Stereo Channel Utility (Routing / Mid-Side / Polarity / Attenuation Pad).
 *
 * Parameter layout (4 params):
 *   0: mode     (0=Stereo, 1=Mono, 2=L, 3=R, 4=Swap, 5=Mid, 6=Side)
 *   1: invert_l (0 or 1: flip Left polarity before routing/summing)
 *   2: invert_r (0 or 1: flip Right polarity before routing/summing)
 *   3: pad_db   (-36..0 dB output pad, smoothed)
 */
class UtilityModule final : public DspModule {
public:
    void prepare(uint32_t sample_rate, uint32_t /*max_block_size*/) noexcept override {
        sr_ = sample_rate > 0 ? sample_rate : 48000u;
    }

    void reset() noexcept override {
        pad_sm_.snap(pad_db_ == 0.0f ? 1.0f : db_to_lin(pad_db_));
    }

    void set_param(uint32_t param_index, float value, float ramp_ms) noexcept override {
        switch (param_index) {
            case 0:
                mode_ = std::clamp(static_cast<int>(std::lround(value)), 0, 6);
                break;
            case 1:
                invert_l_ = (value >= 0.5f);
                break;
            case 2:
                invert_r_ = (value >= 0.5f);
                break;
            case 3:
                pad_db_ = std::clamp(value, -36.0f, 0.0f);
                pad_sm_.set_target(pad_db_ == 0.0f ? 1.0f : db_to_lin(pad_db_), ramp_ms, sr_);
                break;
            default:
                break;
        }
    }

    void process(
        const float* in_l, const float* in_r,
        float* out_l, float* out_r,
        uint32_t num_frames
    ) noexcept override {
        if (!in_l || !in_r || !out_l || !out_r || num_frames == 0) {
            return;
        }

        const int mode = mode_;
        const float sign_l = invert_l_ ? -1.0f : 1.0f;
        const float sign_r = invert_r_ ? -1.0f : 1.0f;

        for (uint32_t i = 0; i < num_frames; ++i) {
            const float l = in_l[i] * sign_l;
            const float r = in_r[i] * sign_r;
            const float pad = pad_sm_.next();

            float yl = l;
            float yr = r;
            switch (mode) {
                case 0: // Stereo
                    break;
                case 1: // Mono
                case 5: // Mid: 0.5 * (L + R) on both channels
                {
                    const float m = 0.5f * (l + r);
                    yl = m;
                    yr = m;
                    break;
                }
                case 2: // L
                    yl = l;
                    yr = l;
                    break;
                case 3: // R
                    yl = r;
                    yr = r;
                    break;
                case 4: // Swap
                    yl = r;
                    yr = l;
                    break;
                case 6: // Side: +0.5*(L-R) on L, -0.5*(L-R) on R so Mid + Side == (L, R)
                {
                    const float s = 0.5f * (l - r);
                    yl = s;
                    yr = -s;
                    break;
                }
                default:
                    break;
            }

            out_l[i] = yl * pad;
            out_r[i] = yr * pad;
        }
    }

    float get_meter() const noexcept override { return 0.0f; }

private:
    uint32_t sr_ = 48000u;
    int mode_ = 0;
    bool invert_l_ = false;
    bool invert_r_ = false;
    float pad_db_ = 0.0f;

    LinearSmoother pad_sm_{1.0f, 1.0f, 0.0f, 0};
};

} // namespace sin_fx
