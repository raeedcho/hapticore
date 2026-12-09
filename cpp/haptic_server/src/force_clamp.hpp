#pragma once

#include <algorithm>
#include <cmath>
#include <cstddef>

#include "types.hpp"

namespace haptic {

/// True when all three components are finite (not NaN or +/-inf).
inline bool is_finite(const Vec3& v) {
    return std::isfinite(v[0]) && std::isfinite(v[1]) && std::isfinite(v[2]);
}

/// Last line of defense before the force reaches the device.
///
/// If any component is non-finite the whole vector is meaningless, so the
/// result is zero force.  Finite forces are clamped per component to
/// +/-limit, then scaled so the magnitude does not exceed ``limit``.
/// Allocation-free; safe to call from the 4 kHz haptic thread.
inline Vec3 clamp_force(const Vec3& f, double limit) {
    if (!is_finite(f)) return Vec3{0.0, 0.0, 0.0};
    Vec3 clamped;
    for (size_t i = 0; i < 3; ++i) {
        clamped[i] = std::clamp(f[i], -limit, limit);
    }
    double mag = std::sqrt(clamped[0] * clamped[0]
                         + clamped[1] * clamped[1]
                         + clamped[2] * clamped[2]);
    if (mag > limit && mag > 0.0) {
        double scale = limit / mag;
        for (size_t i = 0; i < 3; ++i) clamped[i] *= scale;
    }
    return clamped;
}

} // namespace haptic
