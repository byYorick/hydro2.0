#ifndef CONFIG_SIGNATURE_H
#define CONFIG_SIGNATURE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/** HMAC-SHA256 hex через mbedTLS. */
bool config_signature_hmac_hex(
    const char *secret,
    const char *payload,
    char *sig_out,
    size_t sig_out_size
);

/**
 * Проверить HMAC точных MQTT-байт NodeConfig.
 * Поле sig должно быть последним. Подписанные байты — payload без этого поля.
 * signed_out получает восстановленный JSON без sig; буфер не меньше data_len.
 */
bool config_signature_verify_published(
    const char *data,
    int data_len,
    const char *secret,
    char *signed_out,
    size_t signed_out_size
);

/** После первой принятой подписи unsigned конфиг отвергается. */
bool config_signature_unsigned_allowed(bool signature_required, bool has_sig);

/** ts меньше уже принятого — откат retained-конфига. Равный ts допустим. */
bool config_signature_ts_not_rollback(bool has_last_ts, int64_t last_ts, int64_t ts);

#ifdef __cplusplus
}
#endif

#endif
