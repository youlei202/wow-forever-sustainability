#include <stddef.h>
#include <stdint.h>

/* In the frozen Druid catalogue either of the two 1/2-weight tasks can
   satisfy the 1/2 required mass, separately for each published source and gain. */
static uint64_t supported_sources(uint64_t active, const uint64_t *sources,
                                  const uint64_t *retention_blockers, size_t rows) {
    uint64_t available = 0;
    for (uint64_t remaining = active; remaining; remaining &= remaining - 1) {
        unsigned int row = (unsigned int)__builtin_ctzll(remaining);
        if (!(active & retention_blockers[row]) ||
            !(active & retention_blockers[rows + row])) {
            available |= sources[row];
        }
    }
    return available;
}

int druid_publications(size_t count, size_t rows, const uint64_t *active_rows,
                       const uint64_t *publication_sources, const uint64_t *row_sources,
                       const uint64_t *retention_blockers, uint64_t cap_blockers,
                       uint64_t gaining_rows, uint8_t *feasible) {
    for (size_t publication = 0; publication < count; ++publication) {
        uint64_t active = active_rows[publication];
        uint64_t required = publication_sources[publication];
        feasible[publication] = 0;
        if (!(active & cap_blockers) && (active & gaining_rows)) {
            uint64_t available = supported_sources(active, row_sources, retention_blockers, rows);
            feasible[publication] = (available & required) == required;
        }
    }
    uint64_t initial = active_rows[0];
    uint64_t history = publication_sources[0];
    return initial && !(initial & cap_blockers) &&
           (supported_sources(initial, row_sources, retention_blockers, rows) & history) == history;
}

void druid_project_targets(size_t count, uint8_t *feasible) {
    for (size_t stride = 1; stride < count; stride *= 2) {
        for (size_t block = 0; block < count; block += 2 * stride) {
            for (size_t offset = 0; offset < stride; ++offset) {
                feasible[block + offset] |= feasible[block + stride + offset];
            }
        }
    }
}
