#include "duration.hpp"

#include <iostream>
#include <string>

int main(int argc, char** argv) {
    if (argc != 3) return 2;
    const auto value = parse_duration(argv[1]);
    const std::string actual = value ? std::to_string(value->count()) : "invalid";
    if (actual == argv[2]) return 0;
    std::cerr << argv[1] << ": expected " << argv[2] << ", got " << actual << '\n';
    return 1;
}
