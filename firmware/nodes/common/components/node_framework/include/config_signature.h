#ifndef CONFIG_SIGNATURE_H
#define CONFIG_SIGNATURE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/** Каноническая строка подписи NodeConfig: node_id|version|ts. */
int config_signature_payload(
    const char *node_id,
    int version,
    int64_t ts,
    char *out,
    size_t out_size
);

/** HMAC-SHA256 hex. Совпадает с history-logger и ConfigSignatureService. */
bool config_signature_hmac_hex(
    const char *secret,
    const char *payload,
    char *sig_out,
    size_t sig_out_size
);

/**
 * Проверка подписи конфига.
 * Подпись отсутствует — принять (совместимость со старым publisher).
 * Подпись есть — секрет обязателен, HMAC должен совпасть.
 * Возраст ts не проверяется: retained MQTT-конфиг переживает окно 60 с.
 */
bool config_signature_accept(
    const char *node_id,
    int version,
    bool has_ts,
    int64_t ts,
    const char *sig,
    const char *secret
);

#ifdef __cplusplus
}
#endif

#endif
