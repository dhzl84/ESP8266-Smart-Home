#include "main.h"
#include "ArduinoJson.h"
#include "print_log.h"

/*
{
  "name":"ABCDEFGHIJKLMNOPQRSTUVWXYZ",
  "state":"true",
  "tTemp":"200",
  "tHyst":"4",
  "calibF":"100",                           // factor in percent
  "calibO":"0",                             // offset in 0.1 *C
  "ssid":"xxxxxxxxxxxxxxxx",
  "wifiPwd":"xxxxxxxxxxxxxxxxx",
  "mqttHost":"123.456.789.012",
  "mqttPort":"1234",
  "mqttUser":"xxxxxxxxxxxxx",
  "mqttPwd":"xxxxxxxxxxxxx",
  "updServer":"http://192.168.178.12:88/firmware/thermostat",
  "sensUpdInterval":"20",
  "mqttPubCycle":"5",
  "sensor":"0"
  "dispBrightn":"50",
  "discovery":0
  "tt":"CET-1CEST,M3.5.0,M10.5.0/3"
  "dispEna":1
  "autoUpd":1
}
*/

#define filename "/configJSON"

/* Capacity of the JSON document holding the configuration: 23 members * 16 byte slots plus all
   key and value strings, which are copied when reading from a file. With every string field at
   its maximum length (update server 255, name/ssid/passwords/host/user/timezone 63 chars each)
   this is ~1.2 kB. 768 bytes, as used before, failed with NoMemory for long values, so the
   config was loaded only partially and saved incompletely.
   The document lives on the heap: on the 4 kB cont stack that runs loop() a document of this
   size plus the LittleFS and MQTT call chains overflows the stack. */
#define cCONFIG_JSON_SIZE 1536

#ifdef CFG_DEBUG
/* pretty print a document, one log call per line so that no line exceeds the log buffer */
static void logJson(const JsonDocument& doc) {
  String text;
  serializeJsonPretty(doc, text);
  int start = 0;
  while (start < static_cast<int>(text.length())) {
    int end = text.indexOf('\n', start);
    if (end < 0) {
      end = text.length();
    }
    String line = text.substring(start, end);
    line.replace("\r", "");
    LogInfo("%s", line.c_str());
    start = end + 1;
  }
}
#endif  /* CFG_DEBUG */

// Loads the configuration from a file
void loadConfiguration(Configuration &config) { // NOLINT: pass by reference
  // Open file for reading
  File file = FileSystem.open(filename, "r");
  delay(1);  // let the UART/WiFi interrupt work after LittleFS access

  DynamicJsonDocument jsonDoc(cCONFIG_JSON_SIZE);  /* heap, see cCONFIG_JSON_SIZE */
  if (!file) {
    LogError("Failed to open configuration, using defaults");
    jsonDoc.clear();
  } else if (jsonDoc.capacity() < cCONFIG_JSON_SIZE) {
    file.close();
    delay(1);  // let the UART/WiFi interrupt work after LittleFS access
    LogError("Not enough heap for configuration, using defaults");
    jsonDoc.clear();
  } else {
    DeserializationError error = deserializeJson(jsonDoc, file);
    file.close();
    delay(1);  // let the UART/WiFi interrupt work after LittleFS access

    if (error || jsonDoc.overflowed()) {
      LogError("deserializeJson() failed with code %s", error ? error.c_str() : "NoMemory");
      LogError("Using default configuration");
      jsonDoc.clear();
    }
  }

  /* CFG_DEBUG on purpose: the dump carries wifiPwd / mqttPwd and the console window is readable by any LAN host */
  #ifdef CFG_DEBUG
  logJson(jsonDoc);
  #endif  /* CFG_DEBUG */

  // Copy values from the jsonDoc to the Config, if the key doesn't exist, load the default config
  strlcpy(config.name,                          jsonDoc["name"]                  | getEspChipId().c_str(), sizeof(config.name));
  config.thermostat_mode =                      jsonDoc["mode"]                  | true;
  strlcpy(config.ssid,                          jsonDoc["ssid"]                  | WIFI_SSID,         sizeof(config.ssid));
  strlcpy(config.wifi_password,                 jsonDoc["wifiPwd"]               | WIFI_PWD ,         sizeof(config.wifi_password));
  strlcpy(config.mqtt_host,                     jsonDoc["mqttHost"]              | LOCAL_MQTT_HOST,   sizeof(config.mqtt_host));
  config.mqtt_port =                            jsonDoc["mqttPort"]              | LOCAL_MQTT_PORT;
  strlcpy(config.mqtt_user,                     jsonDoc["mqttUser"]              | LOCAL_MQTT_USER,   sizeof(config.mqtt_user));
  strlcpy(config.mqtt_password,                 jsonDoc["mqttPwd"]               | LOCAL_MQTT_PWD,    sizeof(config.mqtt_password));
  config.target_temperature =                   jsonDoc["tTemp"]                 | 200;
  config.temperature_hysteresis =               jsonDoc["tHyst"]                 | 4;
  config.calibration_factor =                   jsonDoc["calibF"]                | 100;
  config.calibration_offset =                   jsonDoc["calibO"]                | 0;
  strlcpy(config.update_server_address,         jsonDoc["updServer"]             | DEVICE_BINARY, sizeof(config.update_server_address));
  config.sensor_update_interval =               jsonDoc["sensUpdInterval"]       | 30;
  config.mqtt_publish_cycle =                   jsonDoc["mqttPubCycle"]          | 5;
  config.input_method =                         jsonDoc["inputMethod"]           | false;
  config.sensor_type =                          jsonDoc["sensor"]                | cDHT22;
  config.display_brightness =                   jsonDoc["dispBrightn"]           | 100;
  config.discovery_enabled =                    jsonDoc["discovery"]             | false;
  strlcpy(config.timezone,                      jsonDoc["tz"]                    | TIMEZONE, sizeof(config.timezone));
  config.display_enabled =                      jsonDoc["dispEna"]               | true;
  config.auto_update =                          jsonDoc["autoUpd"]               | true;
  config.planned_restart =                      jsonDoc["planRestart"]           | true;
  config.log_runtime_level =                    jsonDoc["logLevel"]              | static_cast<uint8_t>(LOG_WARNING);
}

// Saves the Configuration to a file
bool saveConfiguration(const Configuration &config) {
  bool ret = true;
  bool writeFile = false;
  DynamicJsonDocument jsonDoc(cCONFIG_JSON_SIZE);  /* heap, see cCONFIG_JSON_SIZE */

  if (jsonDoc.capacity() < cCONFIG_JSON_SIZE) {
    LogInfo("Not enough heap for configuration, file not written");
    return false;
  }

  if (FileSystem.exists(filename)) {
    File file = FileSystem.open(filename, "r");
    delay(1);  // let the UART/WiFi interrupt work after LittleFS access
    if (!file) {
      LogInfo("Failed to open configuration, file not written");
      return false;
    }

    DeserializationError error = deserializeJson(jsonDoc, file);
    file.close();
    delay(1);  // let the UART/WiFi interrupt work after LittleFS access

    if (error || jsonDoc.overflowed()) {
      /* Do not compare fields from a partial document. Keep the file and retry later. */
      jsonDoc.clear();
      LogInfo("deserializeJson() failed with code %s", error ? error.c_str() : "NoMemory");
      return false;
    }

    #ifdef CFG_DEBUG
    LogInfo("FileSystem content:");
    logJson(jsonDoc);
    LogInfo("Check FileSystem vs. current config, 0 is equal, 1 is diff.");
    LogInfo("%d%d%d%d%d%d%d%d%d%d%d%d%d%d%d%d%d%d%d%d%d%d",
      (config.name == jsonDoc["name"]) ? 0 : 1,
      (config.thermostat_mode == jsonDoc["mode"]) ? 0 : 1,
      (config.ssid == jsonDoc["ssid"]) ? 0 : 1,
      (config.wifi_password == jsonDoc["wifiPwd"]) ? 0 : 1,
      (config.mqtt_host == jsonDoc["mqttHost"]) ? 0 : 1,
      (config.mqtt_port == jsonDoc["mqttPort"]) ? 0 : 1,
      (config.mqtt_user == jsonDoc["mqttUser"]) ? 0 : 1,
      (config.mqtt_password == jsonDoc["mqttPwd"]) ? 0 : 1,
      (config.target_temperature == jsonDoc["tTemp"]) ? 0 : 1,
      (config.temperature_hysteresis == jsonDoc["tHyst"]) ? 0 : 1,
      (config.calibration_factor == jsonDoc["calibF"]) ? 0 : 1,
      (config.calibration_offset == jsonDoc["calibO"]) ? 0 : 1,
      (config.update_server_address == jsonDoc["updServer"]) ? 0 : 1,
      (config.sensor_update_interval == jsonDoc["sensUpdInterval"]) ? 0 : 1,
      (config.mqtt_publish_cycle == jsonDoc["mqttPubCycle"]) ? 0 : 1,
      (config.input_method == jsonDoc["inputMethod"]) ? 0 : 1,
      (config.sensor_type == jsonDoc["sensor"]) ? 0 : 1,
      (config.display_brightness == jsonDoc["dispBrightn"]) ? 0 : 1,
      (config.discovery_enabled == jsonDoc["discovery"]) ? 0 : 1,
      (config.timezone == jsonDoc["tz"]) ? 0 : 1,
      (config.display_enabled == jsonDoc["dispEna"]) ? 0 : 1,
      (config.auto_update == jsonDoc["autoUpd"]) ? 0 : 1,
      (config.planned_restart == jsonDoc["planRestart"]) ? 0 : 1,
      (config.log_runtime_level == jsonDoc["logLevel"]) ? 0 : 1);
    #endif  /* CFG_DEBUG */

    /* check if FileSystem content is equal to avoid delete and write */

    writeFile |= (config.name ==                    jsonDoc["name"]) ? false : true;
    writeFile |= (config.thermostat_mode ==         jsonDoc["mode"]) ? false : true;
    writeFile |= (config.ssid ==                    jsonDoc["ssid"]) ? false : true;
    writeFile |= (config.wifi_password ==           jsonDoc["wifiPwd"]) ? false : true;
    writeFile |= (config.mqtt_host ==               jsonDoc["mqttHost"]) ? false : true;
    writeFile |= (config.mqtt_port ==               jsonDoc["mqttPort"]) ? false : true;
    writeFile |= (config.mqtt_user ==               jsonDoc["mqttUser"]) ? false : true;
    writeFile |= (config.mqtt_password ==           jsonDoc["mqttPwd"]) ? false : true;
    writeFile |= (config.target_temperature ==      jsonDoc["tTemp"]) ? false : true;
    writeFile |= (config.temperature_hysteresis ==  jsonDoc["tHyst"]) ? false : true;
    writeFile |= (config.calibration_factor ==      jsonDoc["calibF"]) ? false : true;
    writeFile |= (config.calibration_offset ==      jsonDoc["calibO"]) ? false : true;
    writeFile |= (config.update_server_address ==   jsonDoc["updServer"]) ? false : true;
    writeFile |= (config.sensor_update_interval ==  jsonDoc["sensUpdInterval"]) ? false : true;
    writeFile |= (config.mqtt_publish_cycle ==      jsonDoc["mqttPubCycle"]) ? false : true;
    writeFile |= (config.input_method ==            jsonDoc["inputMethod"]) ? false : true;
    writeFile |= (config.sensor_type ==             jsonDoc["sensor"]) ? false : true;
    writeFile |= (config.display_brightness ==      jsonDoc["dispBrightn"]) ? false : true;
    writeFile |= (config.discovery_enabled ==       jsonDoc["discovery"]) ? false : true;
    writeFile |= (config.timezone ==                jsonDoc["tz"]) ? false : true;
    writeFile |= (config.display_enabled ==         jsonDoc["dispEna"]) ? false : true;
    writeFile |= (config.auto_update ==             jsonDoc["autoUpd"]) ? false : true;
    writeFile |= (config.planned_restart ==         jsonDoc["planRestart"]) ? false : true;
    writeFile |= (config.log_runtime_level ==       jsonDoc["logLevel"]) ? false : true;

  } else {
    /* file does not exist */
    writeFile = true;
  }

  /* if FileSystem content differs current configuration, delete FileSystem and write new content*/
  if (writeFile == true) {
    /* Build and validate the entire new document before replacing the current file. */
    jsonDoc.clear();

    jsonDoc["name"] =                   config.name;
    jsonDoc["mode"] =                   config.thermostat_mode;
    jsonDoc["ssid"] =                   config.ssid;
    jsonDoc["wifiPwd"] =                config.wifi_password;
    jsonDoc["mqttHost"] =               config.mqtt_host;
    jsonDoc["mqttPort"] =               config.mqtt_port;
    jsonDoc["mqttUser"] =               config.mqtt_user;
    jsonDoc["mqttPwd"] =                config.mqtt_password;
    jsonDoc["tTemp"] =                  config.target_temperature;
    jsonDoc["tHyst"] =                  config.temperature_hysteresis;
    jsonDoc["calibF"] =                 config.calibration_factor;
    jsonDoc["calibO"] =                 config.calibration_offset;
    jsonDoc["updServer"] =              config.update_server_address;
    jsonDoc["sensUpdInterval"] =        config.sensor_update_interval;
    jsonDoc["mqttPubCycle"] =           config.mqtt_publish_cycle;
    jsonDoc["inputMethod"] =            config.input_method;
    jsonDoc["sensor"] =                 config.sensor_type;
    jsonDoc["dispBrightn"] =            config.display_brightness;
    jsonDoc["discovery"] =              config.discovery_enabled;
    jsonDoc["tz"] =                     config.timezone;
    jsonDoc["dispEna"] =                config.display_enabled;
    jsonDoc["autoUpd"] =                config.auto_update;
    jsonDoc["planRestart"] =            config.planned_restart;
    jsonDoc["logLevel"] =               config.log_runtime_level;

    if (jsonDoc.overflowed()) {
      /* incomplete document, keep the old file instead of storing half a configuration */
      ret = false;
      LogInfo("Configuration does not fit into JSON document, file not written");
    } else {
      /* Write to a temp file first, then rename: removing the config before writing
         (previous order) lost the whole configuration on a crash between the two steps.
         LittleFS rename refuses to overwrite, so the old file is removed only after the
         new content has fully landed in the temp file. */
      #define configtmpname "/configJSON.tmp"
      File file = FileSystem.open(configtmpname, "w");
      delay(1);  // let the UART/WiFi interrupt work after LittleFS access

      // Serialize JSON to temp file
      if (!file || serializeJson(jsonDoc, file) == 0) {
        ret = false;
        LogInfo("Failed to write temp file, keeping old configuration");
        if (file) {
          file.close();
          delay(1);
        }
        if (FileSystem.exists(configtmpname)) {
          FileSystem.remove(configtmpname);
          delay(1);  // let the UART/WiFi interrupt work after LittleFS access
        }
      } else {
        #ifdef CFG_DEBUG
        LogInfo("new FileSystem content:");
        logJson(jsonDoc);
        #endif  /* CFG_DEBUG */
        file.close();
        delay(1);  // let the UART/WiFi interrupt work after LittleFS access

        if (FileSystem.remove(filename)) {
          LogInfo("Removing old FileSystem file succeeded");
        } else if (!FileSystem.exists(filename)) {
          LogInfo("No old FileSystem file, nothing to remove");
        } else {
          ret = false;
          LogInfo("Removing old FileSystem file failed");
        }
        delay(1);  // let the UART/WiFi interrupt work after LittleFS access

        if (!FileSystem.rename(configtmpname, filename)) {
          ret = false;
          LogInfo("Renaming temp file over configuration failed");
        }
        delay(1);  // let the UART/WiFi interrupt work after LittleFS access
      }
    }
  } else {
    LogInfo("FileSystem content equals current config, no FileSystem write necessary");
  }
  return ret;
}

/* read FileSystem */
String readSpiffs(String file) {
  String fileContent = "";

  if (FileSystem.exists(file)) {
    File f = FileSystem.open(file, "r");
    yield();  // yield after LittleFS open()
    if (!f) {
      LogInfo("oh no, failed to open file: %s", file.c_str());
      /* TODO: Error handling */
    } else {
      fileContent = f.readStringUntil('\n');
      f.close();
      delay(1);  // let the UART/WiFi interrupt work after LittleFS access

      if (fileContent == "") {
        LogInfo("File %s is empty", file.c_str());
      }
    }
  }
  return fileContent;
}

/*===================================================================================================================*/
/* logRuntimeLevel persistence — log level survives a reboot, written to the same JSON document */
/*===================================================================================================================*/

#define LOG_LEVEL_FILE "/log_level.dat"

static uint8_t _loggedRuntimeLevel = 0U;  /* true once we know the runtime level is persisted */

/**
 * Lädt den gespeicherten Log-Level aus LittleFS.
 * Die Datei enthält nur eine Zahl (0..2). Wenn die Datei fehlt, wird LOG_WARNING verwendet.
 */
void logLoadLevel(void) {
  File f = FileSystem.open(LOG_LEVEL_FILE, "r");
  if (f) {
    uint8_t level = 0U;
    if (f.readBytes(reinterpret_cast<char*>(&level), sizeof(level)) == sizeof(level)) {
      /* Clamp auf gültigen Bereich */
      if (level < static_cast<uint8_t>(LOG_ERROR)) {
        level = static_cast<uint8_t>(LOG_ERROR);
      } else if (level > static_cast<uint8_t>(LOG_INFO)) {
        level = static_cast<uint8_t>(LOG_INFO);
      }
      _loggedRuntimeLevel = level;
    }
    f.close();
  }

  /* Falls die Datei fehlt oder der Wert ungültig ist, den Default verwenden */
  if (_loggedRuntimeLevel == 0U) {
    _loggedRuntimeLevel = static_cast<uint8_t>(LOG_WARNING);
  }
}

/**
 * Speichert den aktuellen Runtime-Log-Level in LittleFS.
 * Der Wert wird sofort zurückgeladen, damit er beim nächsten Neustart greift.
 */
void logSaveLevel(uint8_t level) {
  /* Clamp auf gültigen Bereich */
  if (level < static_cast<uint8_t>(LOG_ERROR)) {
    level = static_cast<uint8_t>(LOG_ERROR);
  } else if (level > static_cast<uint8_t>(LOG_INFO)) {
    level = static_cast<uint8_t>(LOG_INFO);
  }

  File f = FileSystem.open(LOG_LEVEL_FILE, "w");
  if (!f) {
    LogInfo("Failed to open %s for writing", LOG_LEVEL_FILE);
    return;
  }
  f.write(reinterpret_cast<const char*>(&level), sizeof(level));
  f.close();
  delay(1);  // let the UART/WiFi interrupt work after LittleFS access

  /* Sofort den neuen Wert übernehmen */
  _loggedRuntimeLevel = level;
}
