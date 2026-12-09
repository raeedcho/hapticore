// Non-finite number rejection: try_get_double, field update_params, clamp_force.
#include <cmath>
#include <functional>
#include <limits>
#include <memory>
#include <string>
#include <vector>

#include <gtest/gtest.h>
#include <msgpack.hpp>

#include "force_clamp.hpp"
#include "force_fields/field_factory.hpp"
#include "msgpack_helpers.hpp"

namespace {

using Packer = msgpack::packer<msgpack::sbuffer>;
using PackFn = std::function<void(Packer&)>;

constexpr double NaN = std::numeric_limits<double>::quiet_NaN();
constexpr double INF = std::numeric_limits<double>::infinity();

msgpack::object_handle pack_and_unpack(const PackFn& fn) {
    msgpack::sbuffer sbuf;
    Packer pk(sbuf);
    fn(pk);
    return msgpack::unpack(sbuf.data(), sbuf.size());
}

}  // namespace

// ==================== try_get_double ====================

TEST(TryGetDoubleTest, RejectsNonFiniteFloat64) {
    for (double bad : {NaN, INF, -INF}) {
        auto oh = pack_and_unpack([&](Packer& pk) { pk.pack_double(bad); });
        double out = 42.0;
        EXPECT_FALSE(haptic::try_get_double(oh.get(), out));
        EXPECT_EQ(out, 42.0);  // untouched on failure
    }
}

TEST(TryGetDoubleTest, RejectsNonFiniteFloat32) {
    for (float bad : {std::numeric_limits<float>::quiet_NaN(),
                      std::numeric_limits<float>::infinity(),
                      -std::numeric_limits<float>::infinity()}) {
        auto oh = pack_and_unpack([&](Packer& pk) { pk.pack_float(bad); });
        ASSERT_EQ(oh.get().type, msgpack::type::FLOAT32);
        double out = 42.0;
        EXPECT_FALSE(haptic::try_get_double(oh.get(), out));
    }
}

TEST(TryGetDoubleTest, AcceptsFiniteFloatsAndIntegers) {
    double out = 0.0;
    auto f64 = pack_and_unpack([](Packer& pk) { pk.pack_double(-2.5); });
    EXPECT_TRUE(haptic::try_get_double(f64.get(), out));
    EXPECT_DOUBLE_EQ(out, -2.5);

    auto f32 = pack_and_unpack([](Packer& pk) { pk.pack_float(1.5f); });
    EXPECT_TRUE(haptic::try_get_double(f32.get(), out));
    EXPECT_DOUBLE_EQ(out, 1.5);

    auto pos = pack_and_unpack([](Packer& pk) { pk.pack_uint32(7); });
    EXPECT_TRUE(haptic::try_get_double(pos.get(), out));
    EXPECT_DOUBLE_EQ(out, 7.0);

    auto neg = pack_and_unpack([](Packer& pk) { pk.pack_int32(-7); });
    EXPECT_TRUE(haptic::try_get_double(neg.get(), out));
    EXPECT_DOUBLE_EQ(out, -7.0);
}

TEST(TryGetVec3Test, RejectsNonFiniteComponent) {
    for (int axis = 0; axis < 3; ++axis) {
        auto oh = pack_and_unpack([&](Packer& pk) {
            pk.pack_array(3);
            for (int i = 0; i < 3; ++i) pk.pack_double(i == axis ? NaN : 1.0);
        });
        Vec3 out{};
        EXPECT_FALSE(haptic::try_get_vec3(oh.get(), out)) << "axis " << axis;
    }
}

TEST(TryGetKeyedVec3Test, RejectsNonFiniteComponent) {
    auto oh = pack_and_unpack([](Packer& pk) {
        pk.pack_map(1);
        pk.pack("center");
        pk.pack_array(3);
        pk.pack_double(0.0); pk.pack_double(INF); pk.pack_double(0.0);
    });
    EXPECT_FALSE(haptic::try_get_keyed_vec3(oh.get(), "center").has_value());
}

// ==================== Field update_params ====================

namespace {

// Map of numeric params; ``bad`` replaces the value of ``bad_key`` (if non-empty).
struct Num {
    const char* key;
    double value;
};

PackFn num_map(std::vector<Num> nums, const std::string& bad_key, double bad) {
    return [nums, bad_key, bad](Packer& pk) {
        pk.pack_map(static_cast<uint32_t>(nums.size()));
        for (const auto& n : nums) {
            pk.pack(n.key);
            pk.pack_double(n.key == bad_key ? bad : n.value);
        }
    };
}

PackFn vec_map(const char* key, const std::string& bad_key, double bad) {
    return [=](Packer& pk) {
        pk.pack_map(1);
        pk.pack(key);
        pk.pack_array(3);
        for (int i = 0; i < 3; ++i) {
            pk.pack_double(i == 1 && bad_key == key ? bad : 0.01 * (i + 1));
        }
    };
}

struct FieldCase {
    std::string label;
    std::string type;
    std::function<PackFn(double /*bad or 0 for none*/, bool /*use_bad*/)> params;
};

// Params for each field type; when use_bad is true one numeric value is ``bad``.
std::vector<FieldCase> field_cases() {
    std::vector<FieldCase> cases;
    cases.push_back({"constant_force", "constant", [](double bad, bool use) {
        return vec_map("force", use ? "force" : "", bad);
    }});
    for (const char* key : {"stiffness", "damping"}) {
        std::string k = key;
        cases.push_back({"spring_damper_" + k, "spring_damper", [k](double bad, bool use) {
            return num_map({{"stiffness", 100.0}, {"damping", 5.0}}, use ? k : "", bad);
        }});
        cases.push_back({"channel_" + k, "channel", [k](double bad, bool use) {
            return num_map({{"stiffness", 100.0}, {"damping", 5.0}}, use ? k : "", bad);
        }});
        cases.push_back({"workspace_limit_" + k, "workspace_limit", [k](double bad, bool use) {
            return num_map({{"stiffness", 100.0}, {"damping", 5.0}}, use ? k : "", bad);
        }});
    }
    cases.push_back({"spring_damper_center", "spring_damper", [](double bad, bool use) {
        return vec_map("center", use ? "center" : "", bad);
    }});
    cases.push_back({"channel_center", "channel", [](double bad, bool use) {
        return vec_map("center", use ? "center" : "", bad);
    }});
    for (const char* key : {"ball_mass", "cup_mass", "pendulum_length", "gravity",
                            "angular_damping", "spill_threshold", "coupling_stiffness",
                            "coupling_damping", "initial_phi", "initial_phi_dot"}) {
        std::string k = key;
        cases.push_back({"cart_pendulum_" + k, "cart_pendulum", [k](double bad, bool use) {
            return num_map({{"ball_mass", 0.2}, {"cup_mass", 0.5}, {"pendulum_length", 0.3},
                            {"gravity", 9.81}, {"angular_damping", 0.05},
                            {"spill_threshold", 1.0}, {"coupling_stiffness", 200.0},
                            {"coupling_damping", 5.0}, {"initial_phi", 0.1},
                            {"initial_phi_dot", 0.0}},
                           use ? k : "", bad);
        }});
    }
    cases.push_back({"workspace_limit_bounds", "workspace_limit", [](double bad, bool use) -> PackFn {
        return [bad, use](Packer& pk) {
            pk.pack_map(1);
            pk.pack("bounds");
            pk.pack_map(1);
            pk.pack("x");
            pk.pack_array(2);
            pk.pack_double(-0.1);
            pk.pack_double(use ? bad : 0.1);
        };
    }});
    for (const char* key : {"force_scale", "sub_steps", "gravity_x", "radius"}) {
        std::string k = key;
        cases.push_back({"physics_" + k, "physics_world", [k](double bad, bool use) -> PackFn {
            return [k, bad, use](Packer& pk) {
                bool b = use;
                pk.pack_map(5);
                pk.pack("gravity"); pk.pack_array(2);
                pk.pack_double(b && k == "gravity_x" ? bad : 0.0); pk.pack_double(0.0);
                pk.pack("hand_body"); pk.pack("hand");
                pk.pack("force_scale"); pk.pack_double(b && k == "force_scale" ? bad : 1.0);
                pk.pack("sub_steps"); pk.pack_double(b && k == "sub_steps" ? bad : 1.0);
                pk.pack("bodies"); pk.pack_array(1);
                pk.pack_map(3);
                pk.pack("id"); pk.pack("hand");
                pk.pack("type"); pk.pack("kinematic");
                pk.pack("shape"); pk.pack_map(2);
                pk.pack("type"); pk.pack("circle");
                pk.pack("radius"); pk.pack_double(b && k == "radius" ? bad : 0.02);
            };
        }});
    }
    cases.push_back({"composite_child_stiffness", "composite", [](double bad, bool use) -> PackFn {
        return [bad, use](Packer& pk) {
            pk.pack_map(1);
            pk.pack("fields"); pk.pack_array(1);
            pk.pack_map(2);
            pk.pack("type"); pk.pack("spring_damper");
            pk.pack("params"); pk.pack_map(1);
            pk.pack("stiffness"); pk.pack_double(use ? bad : 100.0);
        };
    }});
    return cases;
}

}  // namespace

TEST(FieldNonFiniteTest, RejectsNonFiniteAndKeepsPreviousParams) {
    for (const auto& c : field_cases()) {
        for (double bad : {NaN, INF, -INF}) {
            SCOPED_TRACE(c.label + " bad=" + std::to_string(bad));
            auto reference = create_field(c.type);
            auto subject = create_field(c.type);
            ASSERT_NE(reference, nullptr);
            ASSERT_NE(subject, nullptr);

            auto good = pack_and_unpack(c.params(0.0, false));
            ASSERT_TRUE(reference->update_params(good.get())) << "valid params rejected";
            ASSERT_TRUE(subject->update_params(good.get()));

            auto badp = pack_and_unpack(c.params(bad, true));
            EXPECT_FALSE(subject->update_params(badp.get()));

            // The previous params must still be in effect: the subject must
            // behave exactly like a field that never saw the bad update.
            Vec3 pos = {0.05, -0.03, 0.02};
            Vec3 vel = {0.1, 0.2, -0.1};
            for (int tick = 0; tick < 5; ++tick) {
                Vec3 a = reference->compute(pos, vel, 0.00025);
                Vec3 b = subject->compute(pos, vel, 0.00025);
                for (size_t i = 0; i < 3; ++i) EXPECT_DOUBLE_EQ(a[i], b[i]);
                EXPECT_TRUE(haptic::is_finite(b));
            }
        }
    }
}

// ==================== is_finite / clamp_force ====================

TEST(IsFiniteTest, DetectsAnyBadComponent) {
    EXPECT_TRUE(haptic::is_finite({1.0, -2.0, 0.0}));
    for (size_t axis = 0; axis < 3; ++axis) {
        for (double bad : {NaN, INF, -INF}) {
            Vec3 v = {1.0, 1.0, 1.0};
            v[axis] = bad;
            EXPECT_FALSE(haptic::is_finite(v));
        }
    }
}

TEST(ClampForceTest, NonFiniteAxisGivesZeroForce) {
    for (size_t axis = 0; axis < 3; ++axis) {
        for (double bad : {NaN, INF, -INF}) {
            Vec3 f = {1.0, 2.0, 3.0};
            f[axis] = bad;
            Vec3 out = haptic::clamp_force(f, 10.0);
            EXPECT_EQ(out[0], 0.0);
            EXPECT_EQ(out[1], 0.0);
            EXPECT_EQ(out[2], 0.0);
        }
    }
}

TEST(ClampForceTest, FiniteInsideLimitUnchanged) {
    Vec3 out = haptic::clamp_force({1.0, -2.0, 3.0}, 10.0);
    EXPECT_DOUBLE_EQ(out[0], 1.0);
    EXPECT_DOUBLE_EQ(out[1], -2.0);
    EXPECT_DOUBLE_EQ(out[2], 3.0);
}

TEST(ClampForceTest, PerComponentLimit) {
    Vec3 out = haptic::clamp_force({50.0, -50.0, 0.0}, 10.0);
    // Per-component clamp gives (10, -10, 0); the magnitude limit then scales it.
    EXPECT_NEAR(std::sqrt(out[0] * out[0] + out[1] * out[1] + out[2] * out[2]), 10.0, 1e-12);
    EXPECT_GT(out[0], 0.0);
    EXPECT_LT(out[1], 0.0);
    EXPECT_DOUBLE_EQ(out[0], -out[1]);
    EXPECT_DOUBLE_EQ(out[2], 0.0);
}

TEST(ClampForceTest, SingleAxisSaturates) {
    Vec3 out = haptic::clamp_force({50.0, 0.0, 0.0}, 10.0);
    EXPECT_DOUBLE_EQ(out[0], 10.0);
    EXPECT_DOUBLE_EQ(out[1], 0.0);
}

TEST(ClampForceTest, MagnitudeLimit) {
    Vec3 out = haptic::clamp_force({8.0, 8.0, 8.0}, 10.0);
    EXPECT_NEAR(std::sqrt(out[0] * out[0] + out[1] * out[1] + out[2] * out[2]), 10.0, 1e-12);
    EXPECT_DOUBLE_EQ(out[0], out[1]);
    EXPECT_DOUBLE_EQ(out[1], out[2]);
}
