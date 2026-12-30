/**
 * @file wifi_manager.c
 * @brief Реализация Wi-Fi менеджера
 * 
 * Базовая реализация подключения к Wi-Fi сети
 * Согласно WIFI_CONNECTIVITY_ENGINE.md
 */

#include "wifi_manager.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include <string.h>

static const char *TAG = "wifi_manager";

// Event group для Wi-Fi событий
#define WIFI_CONNECTED_BIT BIT0
#define WIFI_FAIL_BIT      BIT1
#define WIFI_CONNECT_TIMEOUT_MS_DEFAULT 30000U
#define WIFI_AUTO_RECONNECT_DEFAULT true
#define WIFI_MAX_RECONNECT_ATTEMPTS_DEFAULT 5U

static EventGroupHandle_t s_wifi_event_group = NULL;
static wifi_connection_cb_t s_connection_cb = NULL;
static void *s_connection_user_ctx = NULL;
static bool s_is_connected = false;
static bool s_manual_disconnect = false;  // Флаг для ручного отключения
static uint32_t s_reconnect_attempts = 0;  // Счетчик попыток переподключения
static uint32_t s_max_reconnect_attempts = WIFI_MAX_RECONNECT_ATTEMPTS_DEFAULT;
static bool s_auto_reconnect = WIFI_AUTO_RECONNECT_DEFAULT;
static esp_timer_handle_t s_reconnect_timer = NULL;

static void wifi_reconnect_timer_cb(void *arg)
{
    (void)arg;
    if (s_manual_disconnect || !s_auto_reconnect || s_is_connected) {
        return;
    }
    esp_err_t err = esp_wifi_connect();
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "Deferred Wi-Fi reconnect failed: %s", esp_err_to_name(err));
    }
}

static void wifi_schedule_reconnect(uint32_t delay_ms)
{
    if (s_reconnect_timer == NULL) {
        const esp_timer_create_args_t args = {
            .callback = wifi_reconnect_timer_cb,
            .name = "wifi_reconn",
        };
        if (esp_timer_create(&args, &s_reconnect_timer) != ESP_OK) {
            ESP_LOGW(TAG, "Wi-Fi reconnect timer unavailable, connecting immediately");
            (void)esp_wifi_connect();
            return;
        }
    }
    (void)esp_timer_stop(s_reconnect_timer);
    if (esp_timer_start_once(s_reconnect_timer, (uint64_t)delay_ms * 1000ULL) != ESP_OK) {
        ESP_LOGW(TAG, "Wi-Fi reconnect timer start failed, connecting immediately");
        (void)esp_wifi_connect();
    }
}

static void wifi_cancel_reconnect(void)
{
    if (s_reconnect_timer != NULL) {
        (void)esp_timer_stop(s_reconnect_timer);
    }
}

// Handles для event handlers (нужны для удаления при deinit)
static esp_event_handler_instance_t s_wifi_event_handler_instance = NULL;
static esp_event_handler_instance_t s_ip_got_ip_handler_instance = NULL;
static esp_event_handler_instance_t s_ip_lost_ip_handler_instance = NULL;

/**
 * @brief Обработчик событий Wi-Fi
 */
static void wifi_event_handler(void* arg, esp_event_base_t event_base,
                              int32_t event_id, void* event_data) {
    if (event_base == WIFI_EVENT) {
        switch (event_id) {
            case WIFI_EVENT_STA_START:
                ESP_LOGI(TAG, "Wi-Fi station started");
                esp_wifi_connect();
                break;
                
            case WIFI_EVENT_STA_CONNECTED: {
                wifi_event_sta_connected_t* event = (wifi_event_sta_connected_t*) event_data;
                ESP_LOGI(TAG, "Connected to AP SSID:%s", event->ssid);
                break;
            }
            
            case WIFI_EVENT_STA_DISCONNECTED: {
                wifi_event_sta_disconnected_t* event = (wifi_event_sta_disconnected_t*) event_data;
                ESP_LOGW(TAG, "Disconnected from AP. Reason: %d", event->reason);
                s_is_connected = false;
                xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
                
                // Вызов callback отключения
                if (s_connection_cb) {
                    s_connection_cb(false, s_connection_user_ctx);
                }
                
                // Если это ручное отключение, не пытаемся переподключаться
                if (s_manual_disconnect) {
                    ESP_LOGI(TAG, "Manual disconnect, not reconnecting");
                    s_manual_disconnect = false;  // Сбрасываем флаг
                    xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
                    break;
                }
                
                // Если auto_reconnect отключен, не пытаемся переподключаться
                if (!s_auto_reconnect) {
                    ESP_LOGI(TAG, "Auto-reconnect disabled, not reconnecting");
                    xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
                    break;
                }
                
                // Увеличиваем счетчик попыток
                s_reconnect_attempts++;
                
                // Если превышен лимит попыток, устанавливаем FAIL_BIT (0 = безлимит)
                if (s_max_reconnect_attempts > 0 && s_reconnect_attempts >= s_max_reconnect_attempts) {
                    ESP_LOGE(TAG, "Max reconnect attempts reached (%d), setting FAIL_BIT", s_max_reconnect_attempts);
                    xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
                    s_reconnect_attempts = 0;  // Сбрасываем счетчик
                } else {
                    uint32_t delay_ms = 1000U;
                    if (s_reconnect_attempts > 1) {
                        delay_ms = 1000U << (s_reconnect_attempts - 1);
                        if (delay_ms > 60000U) {
                            delay_ms = 60000U;
                        }
                    }
                    delay_ms += (esp_random() % 500U);
                    if (delay_ms > 60000U) {
                        delay_ms = 60000U;
                    }
                    if (s_max_reconnect_attempts > 0) {
                        ESP_LOGI(TAG, "Reconnecting to Wi-Fi in %u ms (attempt %d/%d)",
                                 (unsigned)delay_ms, s_reconnect_attempts, s_max_reconnect_attempts);
                    } else {
                        ESP_LOGI(TAG, "Reconnecting to Wi-Fi in %u ms (attempt %d/unlimited)",
                                 (unsigned)delay_ms, s_reconnect_attempts);
                    }
                    wifi_schedule_reconnect(delay_ms);
                }
                break;
            }
            
            default:
                break;
        }
    } else if (event_base == IP_EVENT) {
        switch (event_id) {
            case IP_EVENT_STA_GOT_IP: {
                ip_event_got_ip_t* event = (ip_event_got_ip_t*) event_data;
                ESP_LOGI(TAG, "Got IP:" IPSTR, IP2STR(&event->ip_info.ip));
                s_is_connected = true;
                s_reconnect_attempts = 0;  // Сбрасываем счетчик при успешном подключении
                wifi_cancel_reconnect();
                xEventGroupClearBits(s_wifi_event_group, WIFI_FAIL_BIT);
                xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
                
                // Вызов callback подключения
                if (s_connection_cb) {
                    s_connection_cb(true, s_connection_user_ctx);
                }
                break;
            }
            
            case IP_EVENT_STA_LOST_IP:
                ESP_LOGW(TAG, "Lost IP address");
                s_is_connected = false;
                xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
                
                // Вызов callback отключения
                if (s_connection_cb) {
                    s_connection_cb(false, s_connection_user_ctx);
                }
                break;
                
            default:
                break;
        }
    }
}

esp_err_t wifi_manager_init(void) {
    // Проверка на повторную инициализацию
    if (s_wifi_event_group != NULL) {
        ESP_LOGW(TAG, "Wi-Fi manager already initialized");
        return ESP_OK;
    }
    
    // Дополнительная проверка: если handlers уже зарегистрированы, удаляем их перед повторной регистрацией
    // (защита от случая, когда deinit не был вызван)
    if (s_wifi_event_handler_instance != NULL) {
        ESP_LOGW(TAG, "Found existing event handlers, cleaning up before reinit");
        esp_event_handler_instance_unregister(WIFI_EVENT, ESP_EVENT_ANY_ID, s_wifi_event_handler_instance);
        s_wifi_event_handler_instance = NULL;
    }
    if (s_ip_got_ip_handler_instance != NULL) {
        esp_event_handler_instance_unregister(IP_EVENT, IP_EVENT_STA_GOT_IP, s_ip_got_ip_handler_instance);
        s_ip_got_ip_handler_instance = NULL;
    }
    if (s_ip_lost_ip_handler_instance != NULL) {
        esp_event_handler_instance_unregister(IP_EVENT, IP_EVENT_STA_LOST_IP, s_ip_lost_ip_handler_instance);
        s_ip_lost_ip_handler_instance = NULL;
    }
    
    s_wifi_event_group = xEventGroupCreate();
    if (s_wifi_event_group == NULL) {
        ESP_LOGE(TAG, "Failed to create event group");
        return ESP_ERR_NO_MEM;
    }
    
    // Регистрация обработчиков событий с сохранением instance handles
    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT,
                                                        ESP_EVENT_ANY_ID,
                                                        &wifi_event_handler,
                                                        NULL,
                                                        &s_wifi_event_handler_instance));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT,
                                                        IP_EVENT_STA_GOT_IP,
                                                        &wifi_event_handler,
                                                        NULL,
                                                        &s_ip_got_ip_handler_instance));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT,
                                                        IP_EVENT_STA_LOST_IP,
                                                        &wifi_event_handler,
                                                        NULL,
                                                        &s_ip_lost_ip_handler_instance));
    
    ESP_LOGI(TAG, "Wi-Fi manager initialized");
    return ESP_OK;
}

esp_err_t wifi_manager_connect(const wifi_manager_config_t *config) {
    if (config == NULL || config->ssid == NULL) {
        ESP_LOGE(TAG, "Invalid Wi-Fi config");
        return ESP_ERR_INVALID_ARG;
    }
    
    if (s_wifi_event_group == NULL) {
        ESP_LOGE(TAG, "Wi-Fi manager not initialized");
        return ESP_ERR_INVALID_STATE;
    }
    
    // Применяем конфигурацию менеджера (0 в max_reconnect_attempts = безлимит)
    uint32_t connect_timeout_ms = WIFI_CONNECT_TIMEOUT_MS_DEFAULT;
    s_auto_reconnect = config->auto_reconnect;
    s_max_reconnect_attempts = config->max_reconnect_attempts;
    if (config->timeout_sec > 0) {
        connect_timeout_ms = (uint32_t)config->timeout_sec * 1000U;
    }
    if (config->max_reconnect_attempts == 0) {
        s_max_reconnect_attempts = 0;
    }

    // Сбрасываем флаги и счетчики
    s_manual_disconnect = false;
    s_reconnect_attempts = 0;
    xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT | WIFI_FAIL_BIT);
    
    wifi_config_t wifi_config = {0};
    strncpy((char*)wifi_config.sta.ssid, config->ssid, sizeof(wifi_config.sta.ssid) - 1);
    wifi_config.sta.ssid[sizeof(wifi_config.sta.ssid) - 1] = '\0';
    if (config->password) {
        strncpy((char*)wifi_config.sta.password, config->password, sizeof(wifi_config.sta.password) - 1);
        wifi_config.sta.password[sizeof(wifi_config.sta.password) - 1] = '\0';
    }
    wifi_config.sta.threshold.authmode = WIFI_AUTH_WPA2_PSK;
    wifi_config.sta.pmf_cfg.capable = true;
    wifi_config.sta.pmf_cfg.required = false;
    
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    
    ESP_LOGI(TAG, "Connecting to Wi-Fi SSID: %s", config->ssid);
    esp_wifi_connect();
    
    // Ожидание подключения (таймаут 30 секунд)
    EventBits_t bits = xEventGroupWaitBits(s_wifi_event_group,
                                          WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
                                          pdFALSE,
                                          pdFALSE,
                                          pdMS_TO_TICKS(connect_timeout_ms));
    
    if (bits & WIFI_CONNECTED_BIT) {
        ESP_LOGI(TAG, "Connected to Wi-Fi successfully");
        return ESP_OK;
    } else if (bits & WIFI_FAIL_BIT) {
        ESP_LOGE(TAG, "Failed to connect to Wi-Fi");
        return ESP_FAIL;
    } else {
        ESP_LOGE(TAG, "Wi-Fi connection timeout");
        // Устанавливаем FAIL_BIT при таймауте
        xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
        return ESP_ERR_TIMEOUT;
    }
}

esp_err_t wifi_manager_disconnect(void) {
    if (s_wifi_event_group == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    
    // Устанавливаем флаг ручного отключения
    s_manual_disconnect = true;
    s_reconnect_attempts = 0;
    
    esp_wifi_disconnect();
    s_is_connected = false;
    xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
    xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
    
    ESP_LOGI(TAG, "Disconnected from Wi-Fi (manual)");
    return ESP_OK;
}

bool wifi_manager_is_connected(void) {
    return s_is_connected;
}

esp_err_t wifi_manager_get_rssi(int8_t *rssi) {
    if (rssi == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    
    if (!s_is_connected) {
        *rssi = -100;
        return ESP_ERR_INVALID_STATE;
    }
    
    wifi_ap_record_t ap_info;
    esp_err_t err = esp_wifi_sta_get_ap_info(&ap_info);
    if (err == ESP_OK) {
        *rssi = ap_info.rssi;
    } else {
        *rssi = -100;
    }
    
    return err;
}

void wifi_manager_register_connection_cb(wifi_connection_cb_t cb, void *user_ctx) {
    s_connection_cb = cb;
    s_connection_user_ctx = user_ctx;
}

void wifi_manager_deinit(void) {
    // Удаление обработчиков событий
    if (s_wifi_event_handler_instance != NULL) {
        esp_event_handler_instance_unregister(WIFI_EVENT, ESP_EVENT_ANY_ID, s_wifi_event_handler_instance);
        s_wifi_event_handler_instance = NULL;
    }
    if (s_ip_got_ip_handler_instance != NULL) {
        esp_event_handler_instance_unregister(IP_EVENT, IP_EVENT_STA_GOT_IP, s_ip_got_ip_handler_instance);
        s_ip_got_ip_handler_instance = NULL;
    }
    if (s_ip_lost_ip_handler_instance != NULL) {
        esp_event_handler_instance_unregister(IP_EVENT, IP_EVENT_STA_LOST_IP, s_ip_lost_ip_handler_instance);
        s_ip_lost_ip_handler_instance = NULL;
    }
    
    if (s_wifi_event_group != NULL) {
        vEventGroupDelete(s_wifi_event_group);
        s_wifi_event_group = NULL;
    }

    wifi_cancel_reconnect();
    if (s_reconnect_timer != NULL) {
        (void)esp_timer_delete(s_reconnect_timer);
        s_reconnect_timer = NULL;
    }
    
    // Сброс флагов
    s_connection_cb = NULL;
    s_connection_user_ctx = NULL;
    s_is_connected = false;
    s_manual_disconnect = false;
    s_reconnect_attempts = 0;
    s_auto_reconnect = WIFI_AUTO_RECONNECT_DEFAULT;
    s_max_reconnect_attempts = WIFI_MAX_RECONNECT_ATTEMPTS_DEFAULT;
}








