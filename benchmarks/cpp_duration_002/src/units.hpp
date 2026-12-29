#pragma once

#include <string_view>

// Return 0 for an unsupported unit.
int milliseconds_per_unit(std::string_view unit);
