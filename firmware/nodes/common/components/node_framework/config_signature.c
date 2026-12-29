#include "config_signature.h"

#include "mbedtls/md.h"

#include <stdio.h>
#include <string.h>

int config_signature_payload(const char *node_id, int version, int64_t ts, char *out, size_t out_size)
{
    if (!node_id || !out || out_size == 0) {
        return -1;
    }
    int n = snprintf(out, out_size, "%s|%d|%lld", node_id, version, (long long)ts);
    if (n < 0 || (size_t)n >= out_size) {
        return -1;
    }
    return n;
}

bool config_signature_hmac_hex(const char *secret, const char *payload, char *sig_out, size_t sig_out_size)
{
    if (!secret || !payload || !sig_out || sig_out_size < 65) {
        return false;
    }
    const mbedtls_md_info_t *info = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
    if (!info) {
        return false;
    }
    unsigned char mac[32];
    if (mbedtls_md_hmac(info,
                        (const unsigned char *)secret,
                        strlen(secret),
                        (const unsigned char *)payload,
                        strlen(payload),
                        mac) != 0) {
        return false;
    }
    for (int i = 0; i < 32; ++i) {
        snprintf(sig_out + i * 2, 3, "%02x", mac[i]);
    }
    sig_out[64] = '\0';
    return true;
}

static bool hex_equal(const char *a, const char *b)
{
    if (!a || !b || strlen(a) != 64 || strlen(b) != 64) {
        return false;
    }
    unsigned diff = 0;
    for (int i = 0; i < 64; ++i) {
        char ca = a[i];
        char cb = b[i];
        if (ca >= 'A' && ca <= 'F') {
            ca = (char)(ca - 'A' + 'a');
        }
        if (cb >= 'A' && cb <= 'F') {
            cb = (char)(cb - 'A' + 'a');
        }
        diff |= (unsigned)(ca ^ cb);
    }
    return diff == 0;
}

bool config_signature_accept(
    const char *node_id,
    int version,
    bool has_ts,
    int64_t ts,
    const char *sig,
    const char *secret)
{
    /* Нет подписи: старый publisher и уже развёрнутые узлы продолжают принимать конфиг. */
    if (sig == NULL || sig[0] == '\0') {
        return true;
    }
    if (!has_ts || !secret || secret[0] == '\0' || !node_id || node_id[0] == '\0') {
        return false;
    }
    char payload[160];
    if (config_signature_payload(node_id, version, ts, payload, sizeof(payload)) < 0) {
        return false;
    }
    char expected[65];
    if (!config_signature_hmac_hex(secret, payload, expected, sizeof(expected))) {
        return false;
    }
    return hex_equal(sig, expected);
}
