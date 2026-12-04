/*===================================================================================================================*/
/* print_log_spiffs.cpp  — LittleFS-Persistenz für logRuntimeLevel                                              */
/*===================================================================================================================*/
/* logRuntimeLevel wird beim Booten aus LittleFS geladen (default: LOG_WARNING).
 * Jede Änderung über das Web-Interface speichert den neuen Wert zurück.
 * Bei Fehlschlag des FS-Zugriffs wird der Default-Wert verwendet.        */

#include <Arduino.h>
#include "print_log.h"   /* LOG_ERROR, LOG_WARNING, LOG_INFO, logRuntimeLevel, LogError, LogWarning, LogInfo */

/* Wrapper um LittleFS.begin() ohne Argumente (der globalen FS::begin()-Variante) */
static bool littlefs_begin(bool format = false) {
  return FS.begin(format);
}

/* Pfade unter LittleFS, nicht auf dem SPIFFS-Root (vermeidet Konflikte mit anderen Dateien) */
#define LOG_LEVEL_FILE "/log_runtime_level.dat"

/*===================================================================================================================*/
/* persistence layer                                                     */
/*===================================================================================================================*/

static bool logLevelLoaded = false;  /* true: wirksam aus LittleFS geladen, false: Default oder Fehler */
static uint8_t logLevelDefault   = LOG_WARNING;  /* Fallback-Wert bei FS-Fehler */

/**
 * Lädt den gespeicherten Log-Level aus LittleFS.
 * Wenn die Datei nicht existiert oder ein Schreibfehler auftritt, wird der Default zurückgeladen.
 */
static void logLoadLevel(void) {
  if (!littlefs_begin(true)) {
    LogError("print_log_spiffs: LittleFS.begin() failed");
    return;
  }

  File f = FS.open(LOG_LEVEL_FILE, "r");
  if (!f) {
    /* Datei nicht gefunden — Default verwenden */
    logLevelLoaded = false;
    return;
  }

  uint8_t level = 0;
  if (f.readBytes(reinterpret_cast<char*>(&level), sizeof(level)) == sizeof(level)) {
    f.close();
    if (level <= LOG_INFO) {
      logRuntimeLevel = level;
      logLevelLoaded = true;
      LogInfo("print_log_spiffs: loaded runtime log level %u from LittleFS", static_cast<unsigned int>(level));
    } else {
      /* ungültiger Wert — Default verwenden */
      LogWarning("print_log_spiffs: invalid stored level %u, using default %u",
                  static_cast<unsigned int>(level), static_cast<unsigned int>(logLevelDefault));
    }
  } else {
    f.close();
    LogError("print_log_spiffs: failed to read log level from file");
  }
}

/**
 * Speichert den aktuellen Runtime-Log-Level zurück in LittleFS.
 * Bei Fehlschlag wird ein Warnlog gesendet, aber keine Fehlermeldung ausgegeben.
 */
static void logSaveLevel(uint8_t level) {
  if (!littlefs_begin(true)) {
    LogError("print_log_spiffs: LittleFS.begin() failed (save)");
    return;
  }

  File f = FS.open(LOG_LEVEL_FILE, "w");
  if (!f) {
    LogWarning("print_log_spiffs: failed to open %s for writing", LOG_LEVEL_FILE);
    return;
  }

  f.write(reinterpret_cast<const char*>(&level), sizeof(level));
  f.close();

  /* Den Wert sofort in die laufende Variable übernehmen */
  logRuntimeLevel = level;
  logLevelLoaded = true;
}

/**
 * Initialisiert die Persistenz-Schicht.
 * Wird einmal pro Boot aufgerufen.
 */
void logSpiffsInit(void) {
  logLoadLevel();
}

/*===================================================================================================================*/
/* public API                                                            */
/*===================================================================================================================*/

/* Lädt den Log-Level aus LittleFS (aufrufbar z.B. vom Web-Interface) */
void logSpiffsReload(void) {
  logLoadLevel();
}

/* Speichert den aktuellen Runtime-Log-Level zurück in LittleFS */
void logSpiffsSave(uint8_t level) {
  logSaveLevel(level);
}
