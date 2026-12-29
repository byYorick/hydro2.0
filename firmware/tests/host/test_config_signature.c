#include "config_signature.h"

#include <stdio.h>
#include <string.h>

static int g_failures = 0;

static void expect_true(const char *name, int value)
{
    if (!value) {
        fprintf(stderr, "FAIL %s\n", name);
        g_failures++;
    }
}

int main(void)
{
    const char *secret = "node-secret-32-bytes-padding!!!!";
    const char *body = "{\"channels\":[{\"name\":\"pump_acid\"}],\"node_id\":\"nd-ph-1\",\"ts\":1737355500}";
    char sig[65];
    expect_true("hmac", config_signature_hmac_hex(secret, body, sig, sizeof(sig)));

    char published[256];
    snprintf(published, sizeof(published),
             "{\"channels\":[{\"name\":\"pump_acid\"}],\"node_id\":\"nd-ph-1\",\"ts\":1737355500,\"sig\":\"%s\"}",
             sig);
    char restored[256];
    expect_true("valid", config_signature_verify_published(published, (int)strlen(published), secret, restored, sizeof(restored)));
    expect_true("restored", strcmp(restored, body) == 0);

    char tampered[256];
    snprintf(tampered, sizeof(tampered),
             "{\"channels\":[{\"name\":\"pump_base\"}],\"node_id\":\"nd-ph-1\",\"ts\":1737355500,\"sig\":\"%s\"}",
             sig);
    expect_true("tamper", !config_signature_verify_published(tampered, (int)strlen(tampered), secret, restored, sizeof(restored)));
    expect_true("unsigned before latch", config_signature_unsigned_allowed(false, false));
    expect_true("unsigned after latch", !config_signature_unsigned_allowed(true, false));
    expect_true("rollback", !config_signature_ts_not_rollback(true, 200, 100));
    expect_true("same ts", config_signature_ts_not_rollback(true, 200, 200));

    if (g_failures) {
        fprintf(stderr, "%d failures\n", g_failures);
        return 1;
    }
    printf("config signature ok\n");
    return 0;
}
