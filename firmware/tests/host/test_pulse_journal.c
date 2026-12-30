// Exercise the production cache, hashing and journal with a power-loss NVS double.
#include "node_command_cache.h"
#include "nvs.h"
#include "dose_limit.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    uint8_t count;
    pulse_record_t slots[PULSE_JOURNAL_SLOTS];
} storage_t;

static storage_t flash, staged;
static node_command_cache_t ram;
static unsigned commits;
static enum { OK, OPEN, READ, WRITE, COUNT, COMMIT, AFTER_COMMIT, VERIFY } failure;

esp_err_t nvs_open(const char *name, int mode, nvs_handle_t *handle)
{
    assert(!strcmp(name, "pulse_v1") && mode == NVS_READWRITE);
    staged = flash;
    *handle = 1;
    return failure == OPEN ? -1 : ESP_OK;
}

void nvs_close(nvs_handle_t handle) { assert(handle == 1); }

esp_err_t nvs_get_u8(nvs_handle_t handle, const char *key, uint8_t *value)
{
    assert(handle == 1 && !strcmp(key, "count"));
    *value = flash.count;
    return flash.count ? ESP_OK : ESP_ERR_NVS_NOT_FOUND;
}

esp_err_t nvs_set_u8(nvs_handle_t handle, const char *key, uint8_t value)
{
    assert(handle == 1 && !strcmp(key, "count"));
    if (failure == COUNT) return -1;
    staged.count = value;
    return ESP_OK;
}

static unsigned index_of(const char *key)
{
    unsigned slot;
    assert(sscanf(key, "p%u", &slot) == 1 && slot < PULSE_JOURNAL_SLOTS);
    return slot;
}

esp_err_t nvs_get_blob(nvs_handle_t handle, const char *key, void *data, size_t *size)
{
    assert(handle == 1 && *size == sizeof(pulse_record_t));
    if (failure == READ || (failure == VERIFY && commits)) return -1;
    pulse_record_t *record = &flash.slots[index_of(key)];
    if (!record->format) return ESP_ERR_NVS_NOT_FOUND;
    memcpy(data, record, *size);
    return ESP_OK;
}

esp_err_t nvs_set_blob(nvs_handle_t handle, const char *key, const void *data, size_t size)
{
    assert(handle == 1 && size == sizeof(pulse_record_t));
    if (failure == WRITE) return -1;
    memcpy(&staged.slots[index_of(key)], data, size);
    return ESP_OK;
}

esp_err_t nvs_commit(nvs_handle_t handle)
{
    assert(handle == 1);
    if (failure == COMMIT) return -1;
    flash = staged;
    ++commits;
    return failure == AFTER_COMMIT ? -1 : ESP_OK;
}

static void reboot(void)
{
    memset(&ram, 0, sizeof(ram));
    failure = OK;
}

static void fresh(void)
{
    reboot();
    memset(&flash, 0, sizeof(flash));
    commits = 0;
}

static pulse_request_t request(const char *topic, const char *payload)
{
    pulse_request_t pulse = {.duration_sec = 60, .now_sec = 1800000000};
    assert(node_pulse_bind(&pulse, topic, payload, strlen(payload)));
    return pulse;
}

static void interruption(int point)
{
    fresh();
    pulse_request_t p = request("pump_c", "dose-10");
    const char *id = "test-h15-001";
    unsigned starts = 0;
    dose_limit_state_t limits;
    dose_limit_result_t result;
    dose_limit_init(&limits);
    assert(dose_limit_bind(&limits, "pump_c", 80000, 200000));
    if (point == 0) failure = COMMIT;
    command_admission_t first = node_command_admit(&ram, id, 1, &p);
    if (point == 0) assert(first == COMMAND_UNAVAILABLE);
    else assert(first == COMMAND_NEW && commits == 1);
    if (point >= 2) {
        assert(dose_limit_authorize(&limits, "pump_c", 10, p.now_sec, true, &result) == DOSE_LIMIT_ALLOW);
        ++starts;
        if (point == 3) node_command_finish(&ram, id, "DONE");
    }
    uint8_t blob[DOSE_LIMIT_BLOB_MAX];
    size_t size = 0;
    assert(dose_limit_export(&limits, blob, sizeof(blob), &size));
    reboot();
    dose_limit_init(&limits);
    assert(dose_limit_bind(&limits, "pump_c", 80000, 200000));
    assert(dose_limit_import(&limits, blob, size));
    ++p.now_sec;
    command_admission_t retry = node_command_admit(&ram, id, 0, &p);
    if (retry == COMMAND_NEW) {
        assert(dose_limit_authorize(&limits, "pump_c", 10, p.now_sec, true, &result) == DOSE_LIMIT_ALLOW);
        ++starts;
    }
    assert(retry == (point == 0 ? COMMAND_NEW : COMMAND_UNCERTAIN));
    assert(starts == (point == 1 ? 0U : 1U));
    int used = dose_limit_active_used_milli(&limits, "pump_c", p.now_sec, true);
    assert(used == (int)starts * 10000);
    printf("T15 point=%d cmd_id=%s starts=%u used_milli=%d retry=%s commits=%u\n",
           point, id, starts, used, retry == COMMAND_NEW ? "new" : "uncertain", commits);
}

static void duplicates(void)
{
    fresh();
    pulse_request_t p = request("a", "dose-10");
    pulse_request_t changed = request("a", "dose-20");
    pulse_request_t moved = request("b", "dose-10");
    char id[NODE_COMMAND_ID_MAX_LEN + 1];
    memset(id, 'x', sizeof(id) - 1);
    id[sizeof(id) - 1] = 0;
    assert(node_command_admit(&ram, id, 0, &p) == COMMAND_NEW);
    assert(node_command_admit(&ram, id, 1, &p) == COMMAND_IN_PROGRESS);
    node_command_finish(&ram, id, "DONE");
    assert(node_command_admit(&ram, id, 2, &p) == COMMAND_DONE);
    assert(node_command_admit(&ram, id, 3, &changed) == COMMAND_UNCERTAIN);
    assert(node_command_admit(&ram, id, 4, &moved) == COMMAND_UNCERTAIN);
    for (unsigned i = 0; i < COMMAND_CACHE_SIZE; ++i) {
        char other[20];
        snprintf(other, sizeof(other), "query-%u", i);
        assert(node_command_admit(&ram, other, 5, NULL) == COMMAND_NEW);
    }
    assert(node_command_admit(&ram, id, 6, &p) == COMMAND_UNCERTAIN);
    reboot();
    p.now_sec += 86400;
    assert(node_command_admit(&ram, id, 0, &p) == COMMAND_UNCERTAIN);
    assert(commits == 1);
}

static void faults(void)
{
    pulse_request_t p = request("a", "pulse");
    for (int fault = OPEN; fault <= VERIFY; ++fault) {
        fresh();
        failure = fault;
        assert(node_command_admit(&ram, "bad", 0, &p) == COMMAND_UNAVAILABLE);
        assert(node_command_admit(&ram, "stop", 0, NULL) == COMMAND_NEW);
        reboot();
        if (fault == AFTER_COMMIT || fault == VERIFY)
            assert(node_command_admit(&ram, "bad", 0, &p) == COMMAND_UNCERTAIN);
    }
    fresh();
    assert(node_command_admit(&ram, "a", 0, &p) == COMMAND_NEW);
    reboot();
    flash.count = 0; // interrupted first allocation, blob present but counter missing
    assert(node_command_admit(&ram, "b", 0, &p) == COMMAND_UNAVAILABLE);
    reboot();
    flash.count = 1;
    flash.slots[0].format = 0;
    assert(node_command_admit(&ram, "b", 0, &p) == COMMAND_UNAVAILABLE);
    fresh();
    p.now_sec = 0;
    assert(node_command_admit(&ram, "no-clock", 0, &p) == COMMAND_UNAVAILABLE);
    assert(commits == 0);
}

static void rollover(void)
{
    fresh();
    pulse_request_t p = request("a", "run");
    for (unsigned i = 0; i < PULSE_JOURNAL_SLOTS; ++i) {
        char id[16];
        snprintf(id, sizeof(id), "p%u", i);
        p.duration_sec = i == 0 ? 7200 : 60;
        assert(node_command_admit(&ram, id, i, &p) == COMMAND_NEW);
    }
    reboot();
    --p.now_sec;
    assert(node_command_admit(&ram, "new", 0, &p) == COMMAND_UNAVAILABLE);
    p.now_sec += 361;
    assert(node_command_admit(&ram, "new", 0, &p) == COMMAND_UNAVAILABLE);
    ++p.now_sec;
    assert(node_command_admit(&ram, "new", 0, &p) == COMMAND_NEW);
    reboot();
    assert(node_command_admit(&ram, "p0", 0, &p) == COMMAND_UNCERTAIN);
    assert(node_command_admit(&ram, "new", 0, &p) == COMMAND_UNCERTAIN);
    assert(commits == PULSE_JOURNAL_SLOTS + 1);
}

static void terminal_status(void)
{
    const char *statuses[] = {"ERROR", "DONE", "INVALID", "BUSY", "TIMEOUT", "NO_EFFECT"};
    for (unsigned i = 0; i < sizeof(statuses) / sizeof(statuses[0]); ++i) {
        fresh();
        pulse_request_t p = request("a", "pulse");
        assert(node_command_admit(&ram, "op", 0, &p) == COMMAND_NEW);
        node_command_finish(&ram, "op", "ACK");
        assert(node_command_admit(&ram, "op", 1, &p) == COMMAND_IN_PROGRESS);
        node_command_finish(&ram, "op", statuses[i]);
        node_command_finish(&ram, "op", "ERROR");
        const char *cached = node_command_result(node_command_admit(&ram, "op", 2, &p));
        assert(cached && !strcmp(cached, statuses[i]));
        assert(node_command_admit(&ram, "op", 310000, &p) == COMMAND_UNCERTAIN);
        assert(commits == 1);
    }
}

int main(void)
{
    for (int point = 0; point <= 3; ++point) interruption(point);
    duplicates();
    faults();
    rollover();
    terminal_status();
    puts("test_pulse_journal: ok");
}
