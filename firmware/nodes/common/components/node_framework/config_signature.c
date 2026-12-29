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

bool config_signature_verify_published(
    const char *data,
    int data_len,
    const char *secret,
    char *signed_out,
    size_t signed_out_size)
{
    if (!data || data_len < 8 || !secret || secret[0] == '\0' || !signed_out) {
        return false;
    }
    const char *marker = NULL;
    for (int i = 0; i + 8 < data_len; ++i) {
        if (memcmp(data + i, ",\"sig\":\"", 8) == 0) {
            marker = data + i;
        }
    }
    if (!marker) {
        return false;
    }
    const char *sig = marker + 8;
    const char *end = sig;
    while (end < data + data_len && *end != '"') {
        end++;
    }
    if (end >= data + data_len || (end - sig) != 64) {
        return false;
    }
    size_t prefix_len = (size_t)(marker - data);
    if (prefix_len + 2 > signed_out_size) {
        return false;
    }
    memcpy(signed_out, data, prefix_len);
    signed_out[prefix_len] = '}';
    signed_out[prefix_len + 1] = '\0';

    char expected[65];
    if (!config_signature_hmac_hex(secret, signed_out, expected, sizeof(expected))) {
        return false;
    }
    char got[65];
    memcpy(got, sig, 64);
    got[64] = '\0';
    return hex_equal(got, expected);
}

bool config_signature_unsigned_allowed(bool signature_required, bool has_sig)
{
    if (has_sig) {
        return true;
    }
    return !signature_required;
}

bool config_signature_ts_not_rollback(bool has_last_ts, int64_t last_ts, int64_t ts)
{
    if (!has_last_ts) {
        return true;
    }
    return ts >= last_ts;
}
