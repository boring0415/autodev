#include <iostream>
#include <string>
#include <vector>

double calculate_average(const std::vector<int>& values);

int main(int argc, char** argv) {
    struct Case {
        std::string name;
        std::vector<int> input;
        double expected;
    };
    const std::vector<Case> cases = {
        {"fractional", {1, 2}, 1.5}, {"negative", {-1, -2}, -1.5},
        {"empty", {}, 0.0}, {"whole", {2, 4}, 3.0},
    };
    for (const auto& test : cases) {
        if (argc == 2 && test.name == argv[1]) {
            const auto actual = calculate_average(test.input);
            if (actual == test.expected) return 0;
            std::cerr << test.name << ": expected " << test.expected << ", got " << actual << "\n";
            return 1;
        }
    }
    std::cerr << "Expected a test case name\n";
    return 2;
}
