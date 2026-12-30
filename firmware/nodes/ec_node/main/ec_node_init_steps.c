/**
 * @file ec_node_init_steps.c
 * @brief Реализация модульных шагов инициализации ec_node
 *
 * I²C: **две шины**, как на ph_node — bus 0 (21/22) OLED+INA209, bus 1 (18/19) Trema EC.
 * Каждый шаг инициализации вынесен в отдельную функцию,
 * что позволяет:
 * - Легко тестировать отдельные компоненты
 * - Повторно применять шаги при обновлении конфигурации
 * - Упростить отладку и логирование
 */

#include "ec_node_init_steps.h"
#include "ec_node_defaults.h"
#include "ec_node_channel_map.h"
#include "init_steps_utils.h"
#include "config_storage.h"
#include "wifi_manager.h"
#include "i2c_bus.h"
#include "trema_ec.h"
#include "ds18b20.h"
#include "oled_ui.h"
#include "pump_driver.h"
#include "dose_limit_node.h"
#include "mqtt_manager.h"
#include "esp_log.h"
#include "esp_err.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include <stdio.h>
#include <string.h>

static const char *TAG = "ec_node_init_steps";

/** Скан I²C (0x08–0x77) и вывод отозвавшихся 7-bit адресов в лог (INFO). */
static void ec_node_log_i2c_scan_bus(i2c_bus_id_t bus_id, int sda, int scl)
{
    uint8_t addrs[128];
    const int bi = (int)bus_id;

    if (!i2c_bus_is_initialized_bus(bus_id)) {
        ESP_LOGW(TAG, "i2c_scan bus%d: шина не инициализирована, пропуск", bi);
        return;
    }

    ESP_LOGI(TAG, "i2c_scan bus%d: старт SDA=%d SCL=%d, диапазон 0x08–0x77", bi, sda, scl);

    size_t n = 0;
    esp_err_t r = i2c_bus_scan_bus(bus_id, addrs, sizeof(addrs), &n);
    if (r != ESP_OK) {
        ESP_LOGW(TAG, "i2c_scan bus%d: ошибка сканирования: %s", bi, esp_err_to_name(r));
        return;
    }
    if (n == 0) {
        ESP_LOGW(TAG, "i2c_scan bus%d: ответов нет (ни один адрес не подтвердил приём 1 байта)", bi);
        return;
    }

    for (size_t i = 0; i < n; i++) {
        ESP_LOGI(TAG, "i2c_scan bus%d: найдено устройство 7-bit адрес 0x%02X", bi, addrs[i]);
    }

    char line[224];
    size_t p = 0;
    for (size_t i = 0; i < n && p + 6 < sizeof(line); i++) {
        int w = snprintf(line + p, sizeof(line) - p, "%s0x%02X", (i == 0) ? "" : ", ", addrs[i]);
        if (w <= 0) {
            break;
        }
        p += (size_t)w;
    }
    ESP_LOGI(TAG, "i2c_scan bus%d: итого %zu адрес(ов): %s", bi, n, line);
}

static esp_err_t ec_node_patch_pump_config(void) {
    return init_steps_utils_patch_pump_config(
        ec_node_build_config_channels,
        EC_NODE_PUMP_CURRENT_MIN_MA,
        EC_NODE_PUMP_CURRENT_MAX_MA
    );
}

esp_err_t ec_node_init_step_config_storage(ec_node_init_context_t *ctx, 
                                           ec_node_init_step_result_t *result) {
    (void)ctx;
    ESP_LOGI(TAG, "[Step 1/8] Loading config...");
    
    if (result) {
        result->component_name = "config_storage";
        result->component_initialized = false;
    }
    
    esp_err_t err = config_storage_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Failed to initialize config storage: %s", esp_err_to_name(err));
        if (result) result->err = err;
        return err;
    }
    
    err = config_storage_load();
    if (err == ESP_ERR_NOT_FOUND) {
        ESP_LOGW(TAG, "No config in NVS, using defaults. Waiting for config from MQTT...");
    } else if (err != ESP_OK) {
        ESP_LOGE(TAG, "Failed to load config from NVS: %s", esp_err_to_name(err));
        ESP_LOGW(TAG, "Using default values, waiting for config from MQTT...");
    }
    
    if (result) {
        result->err = ESP_OK;
        result->component_initialized = true;
    }
    
    return ESP_OK;
}

esp_err_t ec_node_init_step_wifi(ec_node_init_context_t *ctx,
                                  ec_node_init_step_result_t *result) {
    (void)ctx;
    ESP_LOGI(TAG, "[Step 2/8] Wi-Fi manager init...");
    
    if (result) {
        result->component_name = "wifi_manager";
        result->component_initialized = false;
    }
    
    esp_err_t err = wifi_manager_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Failed to initialize Wi-Fi manager: %s", esp_err_to_name(err));
        if (result) result->err = err;
        return err;
    }
    
    // Проверка конфигурации WiFi
    config_storage_wifi_t wifi_cfg;
    bool wifi_configured = (config_storage_get_wifi(&wifi_cfg) == ESP_OK) && 
                           (strlen(wifi_cfg.ssid) > 0);
    
    if (!wifi_configured) {
        ESP_LOGW(TAG, "WiFi config not found, setup mode will be triggered");
        if (result) {
            result->err = ESP_ERR_NOT_FOUND;
            result->component_initialized = false;
        }
        return ESP_ERR_NOT_FOUND;
    }
    
    // Подключение к WiFi будет выполнено позже, после проверки setup mode
    if (result) {
        result->err = ESP_OK;
        result->component_initialized = true;
    }
    
    return ESP_OK;
}

esp_err_t ec_node_init_step_i2c(ec_node_init_context_t *ctx,
                                 ec_node_init_step_result_t *result) {
    (void)ctx;
    ESP_LOGI(TAG, "[Step 3/8] I2C init...");
    
    if (result) {
        result->component_name = "i2c_bus";
        result->component_initialized = false;
    }
    
    esp_err_t err = ESP_OK;
    
    // Шина 0: OLED + INA209 (как ph_node)
    if (!i2c_bus_is_initialized_bus(I2C_BUS_0)) {
        ESP_LOGI(TAG, "Initializing I2C bus 0 (OLED + INA209)...");
        i2c_bus_config_t i2c0_config = {
            .sda_pin = EC_NODE_I2C_BUS_0_SDA,
            .scl_pin = EC_NODE_I2C_BUS_0_SCL,
            .clock_speed = EC_NODE_I2C_CLOCK_SPEED,
            .pullup_enable = false
        };
        err = i2c_bus_init_bus(I2C_BUS_0, &i2c0_config);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "Failed to initialize I2C bus 0: %s", esp_err_to_name(err));
            if (result) result->err = err;
            return err;
        }
        ESP_LOGI(TAG, "I2C bus 0 initialized: SDA=%d, SCL=%d",
                 i2c0_config.sda_pin, i2c0_config.scl_pin);
    }

    ec_node_log_i2c_scan_bus(I2C_BUS_0, EC_NODE_I2C_BUS_0_SDA, EC_NODE_I2C_BUS_0_SCL);

    ESP_LOGI(TAG, "Configured I2C bus 1 pins: SDA=%d, SCL=%d (ec_node_defaults.h)",
             EC_NODE_I2C_BUS_1_SDA, EC_NODE_I2C_BUS_1_SCL);
    if (!i2c_bus_is_initialized_bus(I2C_BUS_1)) {
        ESP_LOGI(TAG, "Initializing I2C bus 1 (Trema EC)...");
        i2c_bus_config_t i2c1_config = {
            .sda_pin = EC_NODE_I2C_BUS_1_SDA,
            .scl_pin = EC_NODE_I2C_BUS_1_SCL,
            .clock_speed = EC_NODE_I2C_CLOCK_SPEED,
            .pullup_enable = false
        };
        err = i2c_bus_init_bus(I2C_BUS_1, &i2c1_config);
        if (err != ESP_OK) {
            ESP_LOGW(TAG,
                     "I2C bus 1 init failed (%s): Trema EC остаётся на шине 0 (GPIO %d/%d) — legacy wiring",
                     esp_err_to_name(err), EC_NODE_I2C_BUS_0_SDA, EC_NODE_I2C_BUS_0_SCL);
            trema_ec_set_i2c_bus(I2C_BUS_0);
        } else {
            ESP_LOGI(TAG, "I2C bus 1 initialized: SDA=%d, SCL=%d",
                     i2c1_config.sda_pin, i2c1_config.scl_pin);
            trema_ec_set_i2c_bus(I2C_BUS_1);
        }
    } else {
        trema_ec_set_i2c_bus(I2C_BUS_1);
    }

    ec_node_log_i2c_scan_bus(I2C_BUS_1, EC_NODE_I2C_BUS_1_SDA, EC_NODE_I2C_BUS_1_SCL);

    if (result) {
        result->err = ESP_OK;
        result->component_initialized = true;
    }
    
    return ESP_OK;
}

esp_err_t ec_node_init_step_ec_sensor(ec_node_init_context_t *ctx,
                                      ec_node_init_step_result_t *result) {
    (void)ctx;
    ESP_LOGI(TAG, "[Step 4/8] EC Sensor init...");
    if (ds18b20_init(EC_NODE_DS18B20_GPIO) != ESP_OK) {
        ESP_LOGW(TAG, "DS18B20 GPIO init failed; EC compensation stays on last stored temperature or 25C");
    } else {
        ESP_LOGI(TAG, "DS18B20 1-Wire on GPIO %d (external 4.7k pull-up required)", EC_NODE_DS18B20_GPIO);
    }
    
    if (result) {
        result->component_name = "ec_sensor";
        result->component_initialized = false;
    }
    
    if (!i2c_bus_is_initialized_bus(trema_ec_get_i2c_bus())) {
        ESP_LOGW(TAG, "I2C bus %d (Trema EC) not available, EC sensor initialization skipped",
                 (int)trema_ec_get_i2c_bus());
        if (result) {
            result->err = ESP_ERR_INVALID_STATE;
        }
        return ESP_ERR_INVALID_STATE;
    }
    
    if (trema_ec_init()) {
        ESP_LOGI(TAG, "Trema EC sensor initialized successfully");
        if (result) {
            result->err = ESP_OK;
            result->component_initialized = true;
        }
        return ESP_OK;
    } else {
        ESP_LOGW(TAG, "Failed to initialize Trema EC sensor, will retry later");
        ESP_LOGI(TAG, "Повторный i2c_scan шины %d после ошибки Trema EC:", (int)trema_ec_get_i2c_bus());
        if (trema_ec_get_i2c_bus() == I2C_BUS_1) {
            ec_node_log_i2c_scan_bus(I2C_BUS_1, EC_NODE_I2C_BUS_1_SDA, EC_NODE_I2C_BUS_1_SCL);
        } else {
            ec_node_log_i2c_scan_bus(I2C_BUS_0, EC_NODE_I2C_BUS_0_SDA, EC_NODE_I2C_BUS_0_SCL);
        }
        if (result) {
            result->err = ESP_FAIL;
        }
        return ESP_FAIL;
    }
}

esp_err_t ec_node_init_step_oled(ec_node_init_context_t *ctx,
                                  ec_node_init_step_result_t *result) {
    ESP_LOGI(TAG, "[Step 5/8] OLED UI init...");
    
    if (result) {
        result->component_name = "oled_ui";
        result->component_initialized = false;
    }
    
    if (!i2c_bus_is_initialized_bus(I2C_BUS_0)) {
        ESP_LOGW(TAG, "I2C bus 0 not initialized, cannot initialize OLED");
        if (result) {
            result->err = ESP_ERR_INVALID_STATE;
        }
        return ESP_ERR_INVALID_STATE;
    }
    
    // Получаем node_id из config_storage или используем дефолт
    char node_id[64];
    init_steps_utils_get_config_string("node_id", node_id, sizeof(node_id), EC_NODE_DEFAULT_NODE_ID);
    ESP_LOGI(TAG, "Node ID for OLED: %s", node_id);
    
    oled_ui_config_t oled_config = {
        .i2c_address = EC_NODE_OLED_I2C_ADDRESS,
        .update_interval_ms = EC_NODE_OLED_UPDATE_INTERVAL_MS,
        .enable_task = true
    };
    
    esp_err_t err = oled_ui_init(OLED_UI_NODE_TYPE_EC, node_id, &oled_config);
    if (err == ESP_OK) {
        err = oled_ui_set_state(OLED_UI_STATE_BOOT);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "Failed to set OLED state: %s", esp_err_to_name(err));
        }
        
        // Показываем предыдущие шаги, если OLED уже инициализирован
        if (ctx && ctx->show_oled_steps) {
            oled_ui_show_init_step(3, "I2C init");
            vTaskDelay(pdMS_TO_TICKS(200));
            oled_ui_show_init_step(4, "EC Sensor init");
            vTaskDelay(pdMS_TO_TICKS(200));
            oled_ui_show_init_step(5, "OLED UI init");
        }
        
        ESP_LOGI(TAG, "OLED UI initialized successfully");
        if (result) {
            result->err = ESP_OK;
            result->component_initialized = true;
        }
    } else {
        ESP_LOGE(TAG, "Failed to initialize OLED UI: %s", esp_err_to_name(err));
        if (result) {
            result->err = err;
        }
    }
    
    return err;
}

esp_err_t ec_node_init_step_pumps(ec_node_init_context_t *ctx,
                                   ec_node_init_step_result_t *result) {
    (void)ctx;
    ESP_LOGI(TAG, "[Step 6/8] Pumps init...");
    
    if (result) {
        result->component_name = "pump_driver";
        result->component_initialized = false;
    }
    
    esp_err_t err = ec_node_patch_pump_config();
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "Pump config patched with firmware channels/limits");
    } else if (err != ESP_ERR_NOT_FOUND) {
        ESP_LOGW(TAG, "Failed to patch pump config: %s", esp_err_to_name(err));
    }

    err = dose_limit_node_boot(DOSE_LIMIT_NODE_EC);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Dose limiter boot failed: %s", esp_err_to_name(err));
    }

    err = pump_driver_init_from_config();
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "Pump driver initialized successfully from config");
        if (result) {
            result->err = ESP_OK;
            result->component_initialized = true;
        }
    } else if (err == ESP_ERR_NOT_FOUND) {
        ESP_LOGW(TAG, "No pump channels found in config, pumps will be initialized when config is received");
        if (result) {
            result->err = ESP_ERR_NOT_FOUND;
        }
    } else {
        ESP_LOGE(TAG, "Failed to initialize pump driver: %s", esp_err_to_name(err));
        if (result) {
            result->err = err;
        }
    }
    
    return err;
}

esp_err_t ec_node_init_step_mqtt(ec_node_init_context_t *ctx,
                                 ec_node_init_step_result_t *result) {
    (void)ctx;
    ESP_LOGI(TAG, "[Step 7/8] MQTT init...");
    
    if (result) {
        result->component_name = "mqtt_manager";
        result->component_initialized = false;
    }
    
    // Загрузка конфигурации MQTT
    config_storage_mqtt_t mqtt_cfg;
    mqtt_manager_config_t mqtt_config;
    mqtt_node_info_t node_info;
    
    static char mqtt_host[CONFIG_STORAGE_MAX_STRING_LEN];
    static char mqtt_username[CONFIG_STORAGE_MAX_STRING_LEN];
    static char mqtt_password[CONFIG_STORAGE_MAX_STRING_LEN];
    static char node_id[64];
    static char gh_uid[CONFIG_STORAGE_MAX_STRING_LEN];
    static char zone_uid[CONFIG_STORAGE_MAX_STRING_LEN];
    
    if (config_storage_get_mqtt(&mqtt_cfg) == ESP_OK) {
        strncpy(mqtt_host, mqtt_cfg.host, sizeof(mqtt_host) - 1);
        mqtt_host[sizeof(mqtt_host) - 1] = '\0';  // Гарантируем null-termination
        mqtt_config.host = mqtt_host;
        mqtt_config.port = mqtt_cfg.port;
        mqtt_config.keepalive = mqtt_cfg.keepalive;
        mqtt_config.client_id = NULL;
        if (strlen(mqtt_cfg.username) > 0) {
            strncpy(mqtt_username, mqtt_cfg.username, sizeof(mqtt_username) - 1);
            mqtt_username[sizeof(mqtt_username) - 1] = '\0';  // Гарантируем null-termination
            mqtt_config.username = mqtt_username;
        } else {
            mqtt_config.username = NULL;
        }
        if (strlen(mqtt_cfg.password) > 0) {
            strncpy(mqtt_password, mqtt_cfg.password, sizeof(mqtt_password) - 1);
            mqtt_password[sizeof(mqtt_password) - 1] = '\0';  // Гарантируем null-termination
            mqtt_config.password = mqtt_password;
        } else {
            mqtt_config.password = NULL;
        }
        mqtt_config.use_tls = mqtt_cfg.use_tls;
        ESP_LOGI(TAG, "MQTT config from storage: %s:%d", mqtt_cfg.host, mqtt_cfg.port);
    } else {
        // Default values из ec_node_defaults.h
        strncpy(mqtt_host, EC_NODE_DEFAULT_MQTT_HOST, sizeof(mqtt_host) - 1);
        mqtt_host[sizeof(mqtt_host) - 1] = '\0';  // Гарантируем null-termination
        mqtt_config.host = mqtt_host;
        mqtt_config.port = EC_NODE_DEFAULT_MQTT_PORT;
        mqtt_config.keepalive = EC_NODE_DEFAULT_MQTT_KEEPALIVE;
        mqtt_config.client_id = NULL;
        mqtt_config.username = NULL;
        mqtt_config.password = NULL;
        mqtt_config.use_tls = false;
        ESP_LOGW(TAG, "Using default MQTT config");
    }
    
    // Получение node_id, gh_uid, zone_uid
    init_steps_utils_get_config_string("node_id", node_id, sizeof(node_id), EC_NODE_DEFAULT_NODE_ID);
    init_steps_utils_get_config_string("gh_uid", gh_uid, sizeof(gh_uid), EC_NODE_DEFAULT_GH_UID);
    init_steps_utils_get_config_string("zone_uid", zone_uid, sizeof(zone_uid), EC_NODE_DEFAULT_ZONE_UID);
    
    node_info.node_uid = node_id;
    node_info.gh_uid = gh_uid;
    node_info.zone_uid = zone_uid;
    
    esp_err_t err = mqtt_manager_init(&mqtt_config, &node_info);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Failed to initialize MQTT client: %s", esp_err_to_name(err));
        if (result) {
            result->err = err;
        }
        return err;
    }
    
    // Callbacks будут зарегистрированы в ec_node_init.c перед ec_node_init_step_finalize
    // MQTT старт перенесен в ec_node_init_step_finalize, чтобы callbacks были зарегистрированы до старта
    
    if (result) {
        result->err = ESP_OK;
        result->component_initialized = true;
    }
    
    return ESP_OK;
}

esp_err_t ec_node_init_step_finalize(ec_node_init_context_t *ctx,
                                      ec_node_init_step_result_t *result) {
    ESP_LOGI(TAG, "[Step 8/8] Starting...");
    
    if (result) {
        result->component_name = "finalize";
        result->component_initialized = true;
    }
    
    // Запускаем MQTT после регистрации callbacks (которые происходят в ec_node_init.c)
    // Это гарантирует, что ранние входящие команды/config не будут дропнуты
    esp_err_t err = mqtt_manager_start();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Failed to start MQTT client: %s", esp_err_to_name(err));
        if (result) {
            result->err = err;
        }
        return err;
    }
    ESP_LOGI(TAG, "MQTT client started (callbacks already registered)");
    
    // Останавливаем анимацию шагов инициализации
    if (oled_ui_is_initialized()) {
        oled_ui_stop_init_steps();
        oled_ui_set_state(OLED_UI_STATE_NORMAL);
    }
    
    ESP_LOGI(TAG, "All components initialized successfully");
    
    if (result) {
        result->err = ESP_OK;
    }
    
    return ESP_OK;
}
