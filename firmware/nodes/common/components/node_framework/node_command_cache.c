#include "node_command_cache.h"

#include <stdio.h>
#include <string.h>
#include "mbedtls/sha256.h"
#include "mbedtls/version.h"
#include "nvs.h"

#if MBEDTLS_VERSION_MAJOR < 3
#define mbedtls_sha256_starts mbedtls_sha256_starts_ret
#define mbedtls_sha256_update mbedtls_sha256_update_ret
#define mbedtls_sha256_finish mbedtls_sha256_finish_ret
#endif

#define CACHE_TTL_SEC 300U
#define PULSE_FORMAT 0x48590101U
#define PULSE_NAMESPACE "pulse_v1"

_Static_assert(sizeof(pulse_record_t) == 32, "Unexpected pulse journal layout");

// Domain separation: cmd_id alone is the durable key. The volatile binding also
// covers the topic and exact payload, so changed requests cannot inherit DONE.
static bool digest(const char *prefix, const char *data, size_t len, uint8_t *out)
{
    mbedtls_sha256_context ctx;
    uint8_t hash[32];
    mbedtls_sha256_init(&ctx);
    int rc = mbedtls_sha256_starts(&ctx, 0);
    if (!rc) rc = mbedtls_sha256_update(&ctx, (const unsigned char *)prefix, strlen(prefix) + 1);
    if (!rc) rc = mbedtls_sha256_update(&ctx, (const unsigned char *)data, len);
    if (!rc) rc = mbedtls_sha256_finish(&ctx, hash);
    mbedtls_sha256_free(&ctx);
    if (rc) return false;
    memcpy(out, hash, PULSE_DIGEST_SIZE);
    return true;
}

bool node_pulse_bind(pulse_request_t *pulse, const char *topic, const char *data, size_t length)
{
    return pulse && topic && data && digest(topic, data, length, pulse->binding);
}

static bool restore(node_command_cache_t *cache, nvs_handle_t handle)
{
    uint8_t count = 0;
    esp_err_t err = nvs_get_u8(handle, "count", &count);
    if ((err != ESP_OK && err != ESP_ERR_NVS_NOT_FOUND) || count > PULSE_JOURNAL_SLOTS) return false;

    // Check both sides of the high-water mark. A missing occupied slot or a
    // partially committed first allocation cannot be treated as an empty journal.
    for (unsigned i = 0; i < PULSE_JOURNAL_SLOTS; ++i) {
        char key[12];
        snprintf(key, sizeof(key), "p%u", i);
        pulse_record_t *record = &cache->slots[i];
        size_t size = sizeof(*record);
        err = nvs_get_blob(handle, key, record, &size);
        if (i >= count) {
            if (err != ESP_ERR_NVS_NOT_FOUND) return false;
        } else if (err != ESP_OK || size != sizeof(*record) ||
                   record->format != PULSE_FORMAT || record->reserved_at <= 0 ||
                   record->duration_sec == 0) {
            return false;
        }
    }
    cache->count = count;
    cache->loaded = true;
    return true;
}

static bool persist(node_command_cache_t *cache, nvs_handle_t handle, unsigned slot,
                    const pulse_record_t *record)
{
    char key[12];
    snprintf(key, sizeof(key), "p%u", slot);
    if (nvs_set_blob(handle, key, record, sizeof(*record)) != ESP_OK) return false;
    if (slot == cache->count && nvs_set_u8(handle, "count", cache->count + 1) != ESP_OK) return false;
    if (nvs_commit(handle) != ESP_OK) return false;
    pulse_record_t check;
    size_t size = sizeof(check);
    if (nvs_get_blob(handle, key, &check, &size) != ESP_OK || size != sizeof(check) ||
        memcmp(&check, record, sizeof(check)) != 0) return false;
    cache->slots[slot] = *record;
    if (slot == cache->count) ++cache->count;
    return true;
}

static command_admission_t reserve(node_command_cache_t *cache, const char *id,
                                    const pulse_request_t *pulse)
{
    pulse_record_t next = {
        .format = PULSE_FORMAT, .reserved_at = pulse->now_sec, .duration_sec = pulse->duration_sec
    };
    if (cache->fault || !pulse->duration_sec || !digest("cmd_id", id, strlen(id), next.id)) {
        return COMMAND_UNAVAILABLE;
    }
    nvs_handle_t handle;
    if (nvs_open(PULSE_NAMESPACE, NVS_READWRITE, &handle) != ESP_OK) return COMMAND_UNAVAILABLE;
    command_admission_t result = COMMAND_UNAVAILABLE;
    if (!cache->loaded && !restore(cache, handle)) {
        cache->fault = true;
        goto out;
    }
    unsigned slot = cache->count;
    bool rollback = pulse->now_sec <= 0;
    for (unsigned i = 0; i < cache->count; ++i) {
        const pulse_record_t *old = &cache->slots[i];
        if (!memcmp(old->id, next.id, sizeof(next.id))) {
            result = COMMAND_UNCERTAIN;
            goto out;
        }
        if (old->reserved_at > pulse->now_sec) {
            rollback = true;
        } else if (cache->count == PULSE_JOURNAL_SLOTS &&
                   pulse->now_sec - old->reserved_at > (int64_t)old->duration_sec + CACHE_TTL_SEC &&
                   (slot == PULSE_JOURNAL_SLOTS || old->reserved_at < cache->slots[slot].reserved_at)) {
            slot = i;
        }
    }
    if (rollback || slot == PULSE_JOURNAL_SLOTS) goto out;
    if (!persist(cache, handle, slot, &next)) {
        // A failed commit can have reached flash. Do not retry in this boot.
        cache->fault = true;
        goto out;
    }
    result = COMMAND_NEW;
out:
    nvs_close(handle);
    return result;
}

command_admission_t node_command_admit(node_command_cache_t *cache, const char *id,
                                       uint64_t now_ms, const pulse_request_t *pulse)
{
    if (!id || !*id || strlen(id) > NODE_COMMAND_ID_MAX_LEN) return COMMAND_UNAVAILABLE;
    for (unsigned i = 0; i < COMMAND_CACHE_SIZE; ++i) {
        command_entry_t *entry = &cache->entries[i];
        if (!entry->id[0] || strcmp(entry->id, id)) continue;
        if (now_ms - entry->seen_ms > CACHE_TTL_SEC * 1000U) {
            entry->id[0] = 0;
            break;
        }
        if (pulse && (!entry->pulse || memcmp(entry->binding, pulse->binding, sizeof(entry->binding)))) {
            return COMMAND_UNCERTAIN;
        }
        if (entry->status == COMMAND_IN_PROGRESS) entry->seen_ms = now_ms;
        return entry->status;
    }
    if (pulse) {
        command_admission_t admission = reserve(cache, id, pulse);
        if (admission != COMMAND_NEW) return admission;
    }
    command_entry_t *entry = &cache->entries[cache->cursor];
    cache->cursor = (cache->cursor + 1) % COMMAND_CACHE_SIZE;
    node_command_id_copy(entry->id, id);
    entry->seen_ms = now_ms;
    entry->status = COMMAND_IN_PROGRESS;
    entry->pulse = pulse != NULL;
    if (pulse) memcpy(entry->binding, pulse->binding, sizeof(entry->binding));
    return COMMAND_NEW;
}

const char *node_command_result(command_admission_t status)
{
    switch (status) {
    case COMMAND_IN_PROGRESS: return "ACK";
    case COMMAND_DONE: return "DONE";
    case COMMAND_FAILED: return "ERROR";
    case COMMAND_REJECTED: return "INVALID";
    case COMMAND_BUSY: return "BUSY";
    case COMMAND_NO_EFFECT: return "NO_EFFECT";
    case COMMAND_TIMED_OUT: return "TIMEOUT";
    default: return NULL;
    }
}

void node_command_finish(node_command_cache_t *cache, const char *id, const char *status)
{
    if (!id || !*id || !status) return;
    command_admission_t terminal = COMMAND_DONE;
    while (terminal <= COMMAND_TIMED_OUT && strcmp(node_command_result(terminal), status)) ++terminal;
    if (terminal > COMMAND_TIMED_OUT) return;
    for (unsigned i = 0; i < COMMAND_CACHE_SIZE; ++i) {
        command_entry_t *entry = &cache->entries[i];
        if (!strcmp(entry->id, id)) {
            if (entry->status == COMMAND_IN_PROGRESS) entry->status = terminal;
            return;
        }
    }
}
