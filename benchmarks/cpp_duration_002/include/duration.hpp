#pragma once

#include <chrono>
#include <optional>
#include <string_view>

// Parse a non-negative integer followed by ms, s or m. Keep millisecond precision.
std::optional<std::chrono::seconds> parse_duration(std::string_view input);
