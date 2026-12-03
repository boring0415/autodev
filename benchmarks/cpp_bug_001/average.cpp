#include <numeric>
#include <vector>

double calculate_average(const std::vector<int>& values) {
    if (values.empty()) return 0.0;
    return std::accumulate(values.begin(), values.end(), 0) / values.size();
}
