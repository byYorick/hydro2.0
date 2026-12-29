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
    char payload[64];
    expect_true("payload", config_signature_payload("nd-1", 3, 1737355500, payload, sizeof(payload)) > 0);
    expect_true("payload text", strcmp(payload, "nd-1|3|1737355500") == 0);

    char sig[65];
    expect_true("hmac", config_signature_hmac_hex("node-secret", payload, sig, sizeof(sig)));
    expect_true("unsigned accepted", config_signature_accept("nd-1", 3, false, 0, NULL, "node-secret"));
    expect_true("valid sig", config_signature_accept("nd-1", 3, true, 1737355500, sig, "node-secret"));
    expect_true("bad sig", !config_signature_accept("nd-1", 3, true, 1737355500, sig, "other-secret"));
    expect_true("missing secret", !config_signature_accept("nd-1", 3, true, 1737355500, sig, ""));
    expect_true("missing ts", !config_signature_accept("nd-1", 3, false, 0, sig, "node-secret"));

    if (g_failures) {
        fprintf(stderr, "%d failures\n", g_failures);
        return 1;
    }
    printf("config signature ok\n");
    return 0;
}
