/**
 * @file climate_node_framework_integration.h
 * @brief Интеграция climate_node с node_framework
 * 
 * Этот файл связывает climate_node с унифицированным фреймворком node_framework,
 * заменяя дублирующуюся логику обработки конфигов, команд и телеметрии.
 */

#ifndef CLIMATE_NODE_FRAMEWORK_INTEGRATION_H
#define CLIMATE_NODE_FRAMEWORK_INTEGRATION_H

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/**
 * @brief Инициализация интеграции climate_node с node_framework
 * 
 * Регистрирует обработчики команд и настраивает callbacks для:
 * - Обработки NodeConfig
 * - Обработки команд (set_relay, set_pwm, test_sensor)
 * - Публикации телеметрии
 * 
 * @return ESP_OK при успехе
 */
esp_err_t climate_node_framework_init_integration(void);

/**
 * @brief Регистрация MQTT обработчиков через node_framework
 * 
 * Устанавливает callbacks для mqtt_manager для обработки config и command сообщений
 */
void climate_node_framework_register_mqtt_handlers(void);

/**
 * @brief Callback для публикации телеметрии climate
 * 
 * Используется в climate_node_tasks.c для периодической публикации телеметрии
 * 
 * @param user_ctx Пользовательский контекст (не используется)
 * @return ESP_OK при успехе
 */
esp_err_t climate_node_publish_telemetry_callback(void *user_ctx);

/**
 * Гасит все реле и PWM climate_node, затем останавливает форточки и вытяжку.
 * Используется safe_mode, link-loss и E-STOP.
 */
esp_err_t climate_node_force_all_actuators_off(void);

#ifdef __cplusplus
}
#endif

#endif // CLIMATE_NODE_FRAMEWORK_INTEGRATION_H
