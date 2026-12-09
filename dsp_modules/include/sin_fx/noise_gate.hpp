#pragma once

#include "dsp_module_base.hpp"

namespace sin_fx {

/**
 * Lightweight Stereo-Linked Downward Expander + Noise Gate.
 *
 * Smoothly morphs from gentle downward expansion (low Ratio, soft Knee, partial Floor)
 * to a full hard gate (Ratio = 20 -> inf:1, Floor = -96 -> -inf digital kill).
 *
 * Parameter layout (9 params):
 *   0: threshold_db  (-80..0 dB)
 *   1: hysteresis_db (0..24 dB)
 *   2: ratio         (1..20, >= 19.95 treated as inf:1 hard gate)
 *   3: floor_db      (-96..0 dB, <= -95.5 treated as -inf exact kill)
 *   4: knee_db       (0..18 dB)
 *   5: attack_ms     (0.1..100 ms)
 *   6: hold_ms       (0..500 ms)
 *   7: release_ms    (5..1500 ms)
 *   8: delta         (0 / 1, audition removed signal: dry - wet)
 */
class NoiseGateModule final : public DspModule {
public:
    void prepare(uint32_t sample_rate, uint32_t /*max_block_size*/) noexcept override {
        sr_ = sample_rate > 0 ? sample_rate : 48000u;
        update_ballistics();
    }

    void reset() noexcept override {
        dc_x1_l_ = 0.0f;
        dc_y1_l_ = 0.0f;
        dc_x1_r_ = 0.0f;
        dc_y1_r_ = 0.0f;
        det_env_ = 0.0f;
        gate_open_ = false;
        hold_counter_ = 0u;
        gain_env_ = 1.0f;
        meter_gr_db_ = 0.0f;
        meter_in_peak_ = 0.0f;
        delta_sm_.snap(delta_);
    }

    void set_param(uint32_t param_index, float value, float ramp_ms) noexcept override {
        switch (param_index) {
            case 0: threshold_db_ = std::clamp(value, -80.0f, 0.0f); break;
            case 1: hysteresis_db_ = std::clamp(value, 0.0f, 24.0f); break;
            case 2: ratio_ = std::clamp(value, 1.0f, 20.0f); break;
            case 3: floor_db_ = std::clamp(value, -96.0f, 0.0f); break;
            case 4: knee_db_ = std::clamp(value, 0.0f, 18.0f); break;
            case 5: attack_ms_ = std::clamp(value, 0.1f, 100.0f); update_ballistics(); break;
            case 6: hold_ms_ = std::clamp(value, 0.0f, 500.0f); update_ballistics(); break;
            case 7: release_ms_ = std::clamp(value, 5.0f, 1500.0f); update_ballistics(); break;
            case 8:
                delta_ = (value >= 0.5f) ? 1.0f : 0.0f;
                delta_sm_.set_target(delta_, ramp_ms, sr_);
                break;
            default: break;
        }
    }

    void process(
        const float* in_l, const float* in_r,
        float* out_l, float* out_r,
        uint32_t num_frames
    ) noexcept override {
        if (!in_l || !in_r || !out_l || !out_r || num_frames == 0) {
            meter_gr_db_ = 0.0f;
            meter_in_peak_ = 0.0f;
            return;
        }

        const float open_thresh = threshold_db_;
        const float close_thresh = threshold_db_ - hysteresis_db_;
        const bool use_hyst = (hysteresis_db_ > 1e-4f);
        const bool is_kill = (floor_db_ <= -95.5f);
        const bool is_hard_gate = (ratio_ >= 19.95f);
        const float exp_slope = std::max(0.0f, ratio_ - 1.0f);
        const float knee = std::max(0.0f, knee_db_);
        const bool neutral_floor = (floor_db_ >= -1e-4f);

        const float dc_r = dc_r_;
        float dc_x1_l = dc_x1_l_;
        float dc_y1_l = dc_y1_l_;
        float dc_x1_r = dc_x1_r_;
        float dc_y1_r = dc_y1_r_;

        float min_gain = 1.0f;
        float block_in_peak = 0.0f;

        for (uint32_t i = 0; i < num_frames; ++i) {
            const float xl = in_l[i];
            const float xr = in_r[i];

            // Sidechain 10 Hz DC blocker so sub-sonic / DC offsets never hold the gate open
            const float det_l = xl - dc_x1_l + dc_r * dc_y1_l;
            dc_x1_l = xl;
            dc_y1_l = det_l;
            const float det_r = xr - dc_x1_r + dc_r * dc_y1_r;
            dc_x1_r = xr;
            dc_y1_r = det_r;

            const float det_lin = std::max(std::abs(det_l), std::abs(det_r));
            if (det_lin > block_in_peak) {
                block_in_peak = det_lin;
            }

            if (det_lin >= det_env_) {
                det_env_ = det_lin;
            } else {
                det_env_ = det_rel_coeff_ * det_env_ + (1.0f - det_rel_coeff_) * det_lin;
            }
            const float det_db = lin_to_db(det_env_);

            if (use_hyst) {
                if (gate_open_) {
                    if (det_db >= close_thresh) {
                        hold_counter_ = hold_samples_;
                    } else if (hold_counter_ > 0u) {
                        --hold_counter_;
                    } else {
                        gate_open_ = false;
                    }
                } else {
                    if (det_db >= open_thresh) {
                        gate_open_ = true;
                        hold_counter_ = hold_samples_;
                    }
                }
            } else {
                if (det_db >= open_thresh) {
                    gate_open_ = true;
                    hold_counter_ = hold_samples_;
                } else if (hold_counter_ > 0u) {
                    --hold_counter_;
                } else {
                    gate_open_ = false;
                }
            }

            float target_gain = 1.0f;
            if (!neutral_floor && !gate_open_) {
                const float under = open_thresh - det_db;
                float target_gr_db = 0.0f;
                if (under > 0.0f) {
                    if (is_hard_gate) {
                        if (knee > 1e-4f && under < knee) {
                            const float t = under / knee;
                            target_gr_db = floor_db_ * (t * t);
                        } else {
                            target_gr_db = floor_db_;
                        }
                    } else {
                        if (knee > 1e-4f && under < knee) {
                            target_gr_db = -0.5f * exp_slope * (under * under) / knee;
                        } else {
                            target_gr_db = -exp_slope * (under - 0.5f * knee);
                        }
                    }
                }
                target_gr_db = std::clamp(target_gr_db, floor_db_, 0.0f);
                if (is_kill && target_gr_db <= -95.5f) {
                    target_gain = 0.0f;
                } else if (target_gr_db >= -1e-5f) {
                    target_gain = 1.0f;
                } else {
                    target_gain = db_to_lin(target_gr_db);
                }
            }

            if (target_gain > gain_env_) {
                gain_env_ = attack_coeff_ * gain_env_ + (1.0f - attack_coeff_) * target_gain;
                if (target_gain == 1.0f && (1.0f - gain_env_) < 1e-6f) {
                    gain_env_ = 1.0f;
                }
            } else if (target_gain < gain_env_) {
                gain_env_ = release_coeff_ * gain_env_ + (1.0f - release_coeff_) * target_gain;
                if (target_gain == 0.0f && gain_env_ < 1e-6f) {
                    gain_env_ = 0.0f;
                }
            }
            gain_env_ = std::clamp(gain_env_, 0.0f, 1.0f);

            if (gain_env_ < min_gain) {
                min_gain = gain_env_;
            }

            const float d = delta_sm_.next();
            const float eff_gain = gain_env_ + d * (1.0f - 2.0f * gain_env_);
            out_l[i] = xl * eff_gain;
            out_r[i] = xr * eff_gain;
        }

        dc_x1_l_ = dc_x1_l;
        dc_y1_l_ = flush_denormal(dc_y1_l);
        dc_x1_r_ = dc_x1_r;
        dc_y1_r_ = flush_denormal(dc_y1_r);
        det_env_ = flush_denormal(det_env_);
        meter_gr_db_ = (min_gain < 0.9999f) ? std::max(-96.0f, lin_to_db(min_gain)) : 0.0f;
        meter_in_peak_ = block_in_peak;
    }

    float get_meter() const noexcept override { return meter_gr_db_; }
    float get_input_peak() const noexcept override { return meter_in_peak_; }

private:
    void update_ballistics() noexcept {
        const float sr = static_cast<float>(sr_ > 0 ? sr_ : 48000u);
        attack_coeff_ = std::exp(-1.0f / std::max(1.0f, (attack_ms_ * 0.001f) * sr));
        release_coeff_ = std::exp(-1.0f / std::max(1.0f, (release_ms_ * 0.001f) * sr));
        const float det_rel_ms = std::clamp(release_ms_ * 0.5f, 2.0f, 15.0f);
        det_rel_coeff_ = std::exp(-1.0f / std::max(1.0f, (det_rel_ms * 0.001f) * sr));
        dc_r_ = std::exp(-2.0f * kPi * 10.0f / sr);
        hold_samples_ = static_cast<uint32_t>(std::round((hold_ms_ * 0.001f) * sr));
    }

    uint32_t sr_ = 48000u;
    float threshold_db_ = -40.0f;
    float hysteresis_db_ = 3.0f;
    float ratio_ = 3.0f;
    float floor_db_ = 0.0f;
    float knee_db_ = 6.0f;
    float attack_ms_ = 1.0f;
    float hold_ms_ = 30.0f;
    float release_ms_ = 120.0f;
    float delta_ = 0.0f;

    float attack_coeff_ = 0.979f;
    float release_coeff_ = 0.9998f;
    float det_rel_coeff_ = 0.9986f;
    float dc_r_ = 0.9987f;
    uint32_t hold_samples_ = 1440u;

    float dc_x1_l_ = 0.0f;
    float dc_y1_l_ = 0.0f;
    float dc_x1_r_ = 0.0f;
    float dc_y1_r_ = 0.0f;
    float det_env_ = 0.0f;
    bool gate_open_ = false;
    uint32_t hold_counter_ = 0u;
    float gain_env_ = 1.0f;
    float meter_gr_db_ = 0.0f;
    float meter_in_peak_ = 0.0f;

    LinearSmoother delta_sm_{0.0f, 0.0f, 0.0f, 0};
};

} // namespace sin_fx
