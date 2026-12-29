#include "duration.hpp"
#include "units.hpp"

#include <charconv>
#include <limits>

std::optional<std::chrono::milliseconds> parse_duration(std::string_view input) {
    using Milliseconds = std::chrono::milliseconds;
    if (input.empty()) return std::nullopt;

    Milliseconds::rep count = 0;
    const auto end = input.data() + input.size();
    const auto [next, ec] = std::from_chars(input.data(), end, count);
    if (ec != std::errc{} || count < 0) return std::nullopt;

    const auto factor = milliseconds_per_unit(input.substr(next - input.data()));
    if (factor == 0 || count > std::numeric_limits<Milliseconds::rep>::max() / factor)
        return std::nullopt;
    return Milliseconds{count * factor};
}
