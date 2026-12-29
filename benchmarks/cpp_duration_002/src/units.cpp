#include "units.hpp"

int milliseconds_per_unit(std::string_view unit) {
    constexpr int ms_per_second = 100;
    if (unit == "ms") return 1;
    if (unit == "s") return ms_per_second;
    if (unit == "m") return 60 * ms_per_second;
    return 0;
}
