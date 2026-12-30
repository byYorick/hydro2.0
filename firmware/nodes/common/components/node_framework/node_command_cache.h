#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "node_command_id.h"

#define PULSE_JOURNAL_SLOTS 32
#define PULSE_DIGEST_SIZE 16
#define COMMAND_CACHE_SIZE 128

typedef enum {
    COMMAND_NEW,
    COMMAND_IN_PROGRESS,
    COMMAND_DONE,
    COMMAND_FAILED,
    COMMAND_REJECTED,
    COMMAND_BUSY,
    COMMAND_NO_EFFECT,
    COMMAND_TIMED_OUT,
    COMMAND_UNCERTAIN,
    COMMAND_UNAVAILABLE
} command_admission_t;

typedef struct {
    uint8_t binding[PULSE_DIGEST_SIZE];
    uint32_t duration_sec;
    int64_t now_sec; // zero for unsynchronised time
} pulse_request_t;

typedef struct {
    int64_t reserved_at;
    uint32_t duration_sec;
    uint32_t format;
    uint8_t id[PULSE_DIGEST_SIZE];
} pulse_record_t;

typedef struct {
    node_command_id_t id;
    uint8_t binding[PULSE_DIGEST_SIZE];
    bool pulse;
    uint64_t seen_ms;
    command_admission_t status;
} command_entry_t;

typedef struct {
    command_entry_t entries[COMMAND_CACHE_SIZE];
    size_t cursor;
    pulse_record_t slots[PULSE_JOURNAL_SLOTS];
    uint8_t count;
    bool loaded;
    bool fault;
} node_command_cache_t;

// The caller serializes all access. Only COMMAND_NEW permits dispatch.
command_admission_t node_command_admit(node_command_cache_t *cache, const char *id,
                                       uint64_t now_ms, const pulse_request_t *pulse);
const char *node_command_result(command_admission_t status);
void node_command_finish(node_command_cache_t *cache, const char *id, const char *status);
bool node_pulse_bind(pulse_request_t *pulse, const char *topic, const char *data, size_t length);
