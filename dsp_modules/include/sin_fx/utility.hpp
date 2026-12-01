#pragma once

#include "dsp_module_base.hpp"

namespace sin_fx {

/**
 * Lightweight Stereo Channel Utility (Routing / Mid-Side / Polarity / Constant-Power Pan).
 *
 * Parameter layout (4 params):
 *   0: mode     (0=Stereo, 1=Mono, 2=L, 3=R, 4=Swap, 5=Mid, 6=Side)
 *   1: invert_l (0 or 1: flip Left polarity before routing/summing)
 *   2: invert_r (0 or 1: flip Right polarity before routing/summing)
 *   3: pan      (-1..+1 constant-power L-to-R stereo pan, smoothed)
 */
class UtilityModule final : public DspModule {
public:
    static void compute_pan_gains(float pan, float& out_l, float& out_r) noexcept {
        const float p = std::clamp(pan, -1.0f, 1.0f);
        if (std::abs(p) < 1e-6f) {
            out_l = 1.0f;
            out_r = 1.0f;
            return;
        }
        constexpr float kHalfPi = 1.5707963267948966f;
        constexpr float kSqrt2  = 1.4142135623730951f;
        const float angle = (p * 0.5f + 0.5f) * kHalfPi;
        out_l = std::min(1.0f, std::cos(angle) * kSqrt2);
        out_r = std::min(1.0f, std::sin(angle) * kSqrt2);
    }

    void prepare(uint32_t sample_rate, uint32_t /*max_block_size*/) noexcept override {
        sr_ = sample_rate > 0 ? sample_rate : 48000u;
    }

    void reset() noexcept override {
        float gl = 1.0f;
        float gr = 1.0f;
        compute_pan_gains(pan_, gl, gr);
        pan_l_sm_.snap(gl);
        pan_r_sm_.snap(gr);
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
            {
                pan_ = std::clamp(value, -1.0f, 1.0f);
                float gl = 1.0f;
                float gr = 1.0f;
                compute_pan_gains(pan_, gl, gr);
                pan_l_sm_.set_target(gl, ramp_ms, sr_);
                pan_r_sm_.set_target(gr, ramp_ms, sr_);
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
        if (!in_l || !in_r || !out_l || !out_r || num_frames == 0) {
            return;
        }

        const int mode = mode_;
        const float sign_l = invert_l_ ? -1.0f : 1.0f;
        const float sign_r = invert_r_ ? -1.0f : 1.0f;

        for (uint32_t i = 0; i < num_frames; ++i) {
            const float l = in_l[i] * sign_l;
            const float r = in_r[i] * sign_r;
            const float gl = pan_l_sm_.next();
            const float gr = pan_r_sm_.next();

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

            out_l[i] = yl * gl;
            out_r[i] = yr * gr;
        }
    }

    float get_meter() const noexcept override { return 0.0f; }

private:
    uint32_t sr_ = 48000u;
    int mode_ = 0;
    bool invert_l_ = false;
    bool invert_r_ = false;
    float pan_ = 0.0f;

    LinearSmoother pan_l_sm_{1.0f, 1.0f, 0.0f, 0};
    LinearSmoother pan_r_sm_{1.0f, 1.0f, 0.0f, 0};
};

} // namespace sin_fx
