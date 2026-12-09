#pragma once
#include "../include/sin_dsp.h"
#include "smoother.hpp"
#include "sin_fx/clipper.hpp"
#include "sin_fx/compressor.hpp"
#include "sin_fx/convolver.hpp"
#include "sin_fx/limiter.hpp"
#include "sin_fx/noise_gate.hpp"
#include "sin_fx/param_eq.hpp"
#include "sin_fx/utility.hpp"
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <memory>

namespace sin_dsp {

struct ProcessContext {
    uint32_t sample_rate = SIN_DEFAULT_SAMPLE_RATE;
    uint32_t num_frames = 0;
    double   bpm = 120.0;
    int64_t  playhead_frame = 0;
    bool     offline_mode = false;
};

/* Minimal stereo In -> Out DSP processor contract (audio-thread safe, zero alloc). */
class DspProcessor {
public:
    virtual ~DspProcessor() = default;
    virtual SinProcessorType type_id() const noexcept = 0;
    virtual void prepare(uint32_t sample_rate, uint32_t max_block_size) noexcept = 0;
    virtual void reset() noexcept = 0;
    virtual void set_param(uint32_t param_index, float value, float ramp_ms) noexcept = 0;
    virtual void process(
        const float* in_l, const float* in_r,
        float* out_l, float* out_r,
        const ProcessContext& ctx
    ) noexcept = 0;
    virtual float get_meter() const noexcept { return 0.0f; }
    virtual float get_input_peak() const noexcept { return -1.0f; }
    virtual void set_impulse_response(const float* /*ir_l*/, const float* /*ir_r*/, uint32_t /*num_frames*/) noexcept {}
};

/* Zipper-free Gain stage (param 0 = linear gain). */
class GainProcessor final : public DspProcessor {
public:
    SinProcessorType type_id() const noexcept override { return SIN_PROC_GAIN; }

    void prepare(uint32_t sr, uint32_t /*max_block*/) noexcept override {
        sr_ = sr > 0 ? sr : SIN_DEFAULT_SAMPLE_RATE;
    }

    void reset() noexcept override {
        gain_sm_.snap(gain_sm_.target);
    }

    void set_param(uint32_t param_index, float value, float ramp_ms) noexcept override {
        if (param_index == 0) {
            gain_sm_.set_target(std::max(0.0f, value), ramp_ms, sr_);
        }
    }

    void process(
        const float* in_l, const float* in_r,
        float* out_l, float* out_r,
        const ProcessContext& ctx
    ) noexcept override {
        if (!in_l || !in_r || !out_l || !out_r || ctx.num_frames == 0) {
            return;
        }
        if (gain_sm_.remaining == 0) {
            const float g = gain_sm_.current;
            if (g == 1.0f) {
                if (in_l != out_l) std::memcpy(out_l, in_l, sizeof(float) * ctx.num_frames);
                if (in_r != out_r) std::memcpy(out_r, in_r, sizeof(float) * ctx.num_frames);
                return;
            }
            if (g == 0.0f) {
                std::memset(out_l, 0, sizeof(float) * ctx.num_frames);
                std::memset(out_r, 0, sizeof(float) * ctx.num_frames);
                return;
            }
            for (uint32_t i = 0; i < ctx.num_frames; ++i) {
                out_l[i] = in_l[i] * g;
                out_r[i] = in_r[i] * g;
            }
            return;
        }
        for (uint32_t i = 0; i < ctx.num_frames; ++i) {
            float g = gain_sm_.current;
            if (gain_sm_.remaining > 0) {
                gain_sm_.current += gain_sm_.step;
                --gain_sm_.remaining;
                if (gain_sm_.remaining == 0) {
                    gain_sm_.current = gain_sm_.target;
                }
                g = gain_sm_.current;
            }
            out_l[i] = in_l[i] * g;
            out_r[i] = in_r[i] * g;
        }
    }

private:
    uint32_t sr_ = SIN_DEFAULT_SAMPLE_RATE;
    ParamSmoother gain_sm_{1.0f, 1.0f, 0.0f, 0};
};

/* Thin adapter bridging standalone sin_fx::DspModule implementations into SIN's audio graph. */
template <typename ModuleT, SinProcessorType TypeId>
class FxModuleAdapter final : public DspProcessor {
public:
    SinProcessorType type_id() const noexcept override { return TypeId; }

    void prepare(uint32_t sample_rate, uint32_t max_block_size) noexcept override {
        mod_.prepare(sample_rate, max_block_size);
    }

    void reset() noexcept override {
        mod_.reset();
    }

    void set_param(uint32_t param_index, float value, float ramp_ms) noexcept override {
        mod_.set_param(param_index, value, ramp_ms);
    }

    void process(
        const float* in_l, const float* in_r,
        float* out_l, float* out_r,
        const ProcessContext& ctx
    ) noexcept override {
        mod_.process(in_l, in_r, out_l, out_r, ctx.num_frames);
    }

    float get_meter() const noexcept override {
        return mod_.get_meter();
    }

    float get_input_peak() const noexcept override {
        return mod_.get_input_peak();
    }

    void set_impulse_response(const float* ir_l, const float* ir_r, uint32_t num_frames) noexcept override {
        if constexpr (requires(ModuleT& m) { m.load_ir(ir_l, ir_r, num_frames); }) {
            mod_.load_ir(ir_l, ir_r, num_frames);
        }
    }

private:
    ModuleT mod_;
};

inline std::unique_ptr<DspProcessor> create_processor(SinProcessorType type) {
    switch (type) {
        case SIN_PROC_GAIN:     return std::make_unique<GainProcessor>();
        case SIN_PROC_PARAM_EQ: return std::make_unique<FxModuleAdapter<sin_fx::ParamEqModule, SIN_PROC_PARAM_EQ>>();
        case SIN_PROC_COMP:     return std::make_unique<FxModuleAdapter<sin_fx::CompressorModule, SIN_PROC_COMP>>();
        case SIN_PROC_CLIPPER:  return std::make_unique<FxModuleAdapter<sin_fx::ClipperModule, SIN_PROC_CLIPPER>>();
        case SIN_PROC_LIMITER:  return std::make_unique<FxModuleAdapter<sin_fx::LimiterModule, SIN_PROC_LIMITER>>();
        case SIN_PROC_UTILITY:    return std::make_unique<FxModuleAdapter<sin_fx::UtilityModule, SIN_PROC_UTILITY>>();
        case SIN_PROC_NOISE_GATE: return std::make_unique<FxModuleAdapter<sin_fx::NoiseGateModule, SIN_PROC_NOISE_GATE>>();
        case SIN_PROC_CONVOLVER:  return std::make_unique<FxModuleAdapter<sin_fx::ConvolverModule, SIN_PROC_CONVOLVER>>();
        default:                  return nullptr;
    }
}

} // namespace sin_dsp
