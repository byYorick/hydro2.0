/**
 * @file ec_node_defaults.h
 * @brief Централизованные значения по умолчанию для ec_node
 * 
 * Все дефолтные значения собраны здесь для избежания дублирования
 * и упрощения обновления конфигурации.
 */

#ifndef EC_NODE_DEFAULTS_H
#define EC_NODE_DEFAULTS_H

#ifdef __cplusplus
extern "C" {
#endif

#include "driver/gpio.h"
#include "correction_node_contract.h"

// Node identification defaults
#define EC_NODE_DEFAULT_NODE_ID      "nd-ec-1"
#define EC_NODE_DEFAULT_GH_UID       "gh-1"
#define EC_NODE_DEFAULT_ZONE_UID     "zn-3"

// MQTT defaults
#define EC_NODE_DEFAULT_MQTT_HOST    "192.168.1.10"
#define EC_NODE_DEFAULT_MQTT_PORT    1883
#define EC_NODE_DEFAULT_MQTT_KEEPALIVE 30

/*
 * I²C (как ph_node): **bus 0** — SDA 21 / SCL 22 — OLED (0x3C), INA209 (0x40).
 * **bus 1** — SDA 18 / SCL 19 — Trema Flash TDS/EC (100 kHz).
 * Если bus 1 недоступна, Trema может работать на bus 0 (legacy wiring) — см. ec_node_init_step_i2c.
 */
#define EC_NODE_I2C_BUS_0_SDA        21  // OLED + INA209 (ток насосов)
#define EC_NODE_I2C_BUS_0_SCL        22
#define EC_NODE_I2C_BUS_1_SDA        18  // Trema EC
#define EC_NODE_I2C_BUS_1_SCL        19
#define EC_NODE_I2C_CLOCK_SPEED      100000

// OLED defaults
#define EC_NODE_OLED_I2C_ADDRESS    0x3C
#define EC_NODE_OLED_UPDATE_INTERVAL_MS 1500

// EC sensor defaults
#define EC_NODE_EC_SENSOR_POLL_INTERVAL_MS 2000

/** Макс. возраст снимка EC из очереди для MQTT/OLED (чуть больше периода опроса). */
#define EC_NODE_EC_CACHE_MAX_AGE_MS 2500U
#define EC_NODE_EC_SENSOR_PRECISION 2

/* E-STOP: GPIO32, active-low, внутренний pull-up. Не занимать этот GPIO насосом. */
#define EC_NODE_ESTOP_GPIO GPIO_NUM_32
#define EC_NODE_ESTOP_ACTIVE_LOW 1
#define EC_NODE_ESTOP_DEBOUNCE_MS 80U

// Pump defaults
#define EC_NODE_PUMP_A_GPIO 26
#define EC_NODE_PUMP_B_GPIO 27
#define EC_NODE_PUMP_C_GPIO 25
#define EC_NODE_PUMP_D_GPIO 33
/* DS18B20 раствора. GPIO 4 свободен: насосы 25/26/27/33, E-STOP 32, I2C 18/19/21/22. Нужна подтяжка 4.7 кОм. */
#define EC_NODE_DS18B20_GPIO GPIO_NUM_4
#define EC_NODE_PUMP_FAIL_SAFE_NC false
#define EC_NODE_PUMP_MAX_DURATION_MS CORRECTION_NODE_ACTUATOR_MAX_DURATION_MS
#define EC_NODE_PUMP_MIN_OFF_MS 5000
#define EC_NODE_PUMP_ML_PER_SECOND 3.0f

// Pump current limits (INA209)
#define EC_NODE_PUMP_CURRENT_MIN_MA 50.0f
#define EC_NODE_PUMP_CURRENT_MAX_MA 500.0f

// Setup portal defaults
/* NULL: setup_portal генерирует пароль AP на сессию и пишет его в serial. */
#define EC_NODE_SETUP_AP_PASSWORD    NULL

// Factory reset (long-press) defaults
#define EC_NODE_FACTORY_RESET_GPIO           GPIO_NUM_0  // BOOT button on most devkits
#define EC_NODE_FACTORY_RESET_ACTIVE_LOW     1
#define EC_NODE_FACTORY_RESET_HOLD_MS        20000U
#define EC_NODE_FACTORY_RESET_POLL_INTERVAL  50U

#ifdef __cplusplus
}
#endif

#endif // EC_NODE_DEFAULTS_H
