/*===================================================================================================================*/
/* print_log_spiffs.h — LittleFS-Persistenz für logRuntimeLevel                                              */
/*===================================================================================================================*/
/* Lädt den gespeicherten Log-Level aus LittleFS beim Booten und speichert Änderungen. */

#ifndef PRINT_LOG_SPIFFS_H_
#define PRINT_LOG_SPIFFS_H_

#include "print_log.h"

#ifdef __cplusplus
extern "C" {
#endif

/**
 * Initialisiert die Persistenz-Schicht.
 * Wird einmal pro Boot aufgerufen (z.B. von main.cpp).
 */
void logSpiffsInit(void);

/**
 * Lädt den Log-Level aus LittleFS neu (aufrufbar z.B. vom Web-Interface).
 */
void logSpiffsReload(void);

/**
 * Speichert den aktuellen Runtime-Log-Level zurück in LittleFS.
 * Wird aufgerufen, wenn der Wert über das Web-Interface geändert wird.
 */
void logSpiffsSave(uint8_t level);

#ifdef __cplusplus
}
#endif

#endif  // PRINT_LOG_SPIFFS_H_
