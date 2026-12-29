#include "config_signature.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int g_failures = 0;

static void expect_true(const char *name, int value)
{
    if (!value) {
        fprintf(stderr, "FAIL %s\n", name);
        g_failures++;
    }
}

static int read_field(const char *json, const char *key, char *out, size_t out_size)
{
    char pattern[64];
    snprintf(pattern, sizeof(pattern), "\"%s\"", key);
    const char *pos = strstr(json, pattern);
    if (!pos) {
        return -1;
    }
    pos = strchr(pos + strlen(pattern), ':');
    if (!pos) {
        return -1;
    }
    pos++;
    while (*pos == ' ') {
        pos++;
    }
    if (*pos == '"') {
        pos++;
        size_t n = 0;
        while (*pos && *pos != '"' && n + 1 < out_size) {
            out[n++] = *pos++;
        }
        out[n] = '\0';
        return 0;
    }
    size_t n = 0;
    while (*pos && *pos != ',' && *pos != '}' && *pos != '\n' && n + 1 < out_size) {
        out[n++] = *pos++;
    }
    out[n] = '\0';
    return 0;
}

int main(void)
{
    FILE *fp = fopen("firmware/tests/host/config_signature_vectors.json", "r");
    if (!fp) {
        fp = fopen("config_signature_vectors.json", "r");
    }
    if (!fp) {
        fprintf(stderr, "FAIL vectors file\n");
        return 1;
    }
    char json[1024];
    size_t n = fread(json, 1, sizeof(json) - 1, fp);
    json[n] = '\0';
    fclose(fp);

    char secret[80];
    char node_id[32];
    char version_s[16];
    char ts_s[24];
    char payload_expected[80];
    char sig_expected[80];
    expect_true("secret", read_field(json, "secret", secret, sizeof(secret)) == 0);
    expect_true("node", read_field(json, "node_id", node_id, sizeof(node_id)) == 0);
    expect_true("version", read_field(json, "version", version_s, sizeof(version_s)) == 0);
    expect_true("ts", read_field(json, "ts", ts_s, sizeof(ts_s)) == 0);
    expect_true("payload field", read_field(json, "payload", payload_expected, sizeof(payload_expected)) == 0);
    expect_true("sig field", read_field(json, "sig", sig_expected, sizeof(sig_expected)) == 0);

    int version = atoi(version_s);
    long long ts = atoll(ts_s);
    char payload[80];
    expect_true("payload", config_signature_payload(node_id, version, ts, payload, sizeof(payload)) > 0);
    expect_true("payload bytes", strcmp(payload, payload_expected) == 0);

    char sig[65];
    expect_true("hmac", config_signature_hmac_hex(secret, payload, sig, sizeof(sig)));
    expect_true("hmac bytes", strcmp(sig, sig_expected) == 0);
    expect_true("unsigned accepted", config_signature_accept(node_id, version, 0, 0, NULL, secret));
    expect_true("valid sig", config_signature_accept(node_id, version, 1, ts, sig, secret));
    expect_true("bad sig", !config_signature_accept(node_id, version, 1, ts, sig, "other-secret"));

    if (g_failures) {
        fprintf(stderr, "%d failures\n", g_failures);
        return 1;
    }
    printf("config signature ok\n");
    return 0;
}
