// GENERATED from schema/canonical/metrics.yaml v1.5 by tools/gen_fw_registry.py
// Do not edit - re-run the generator after a registry change.
#pragma once

namespace iotcore {

static const char* const REGISTRY_VERSION = "1.5";

enum ValueType { IOT_NUMBER, IOT_BOOL, IOT_STRING };

struct MetricInfo {
  const char* name;
  const char* unit;      // canonical UCUM unit, sent as `u`
  bool writable;         // may be commanded through <point>/cmd
  ValueType type;        // what `v` must be
  const char* enums;     // allowed values for enum metrics, '|'-separated; nullptr otherwise
};

static const MetricInfo METRICS[] = {
  {"electrical.voltage", "V", false, IOT_NUMBER, nullptr},
  {"electrical.current", "A", false, IOT_NUMBER, nullptr},
  {"electrical.active_power", "W", false, IOT_NUMBER, nullptr},
  {"electrical.reactive_power", "var", false, IOT_NUMBER, nullptr},
  {"electrical.apparent_power", "V.A", false, IOT_NUMBER, nullptr},
  {"electrical.power_factor", "1", false, IOT_NUMBER, nullptr},
  {"electrical.frequency", "Hz", false, IOT_NUMBER, nullptr},
  {"electrical.energy", "W.h", false, IOT_NUMBER, nullptr},
  {"electrical.energy_export", "W.h", false, IOT_NUMBER, nullptr},
  {"battery.soc", "%", false, IOT_NUMBER, nullptr},
  {"battery.soh", "%", false, IOT_NUMBER, nullptr},
  {"battery.voltage", "V", false, IOT_NUMBER, nullptr},
  {"battery.current", "A", false, IOT_NUMBER, nullptr},
  {"battery.power", "W", false, IOT_NUMBER, nullptr},
  {"battery.temperature", "Cel", false, IOT_NUMBER, nullptr},
  {"battery.capacity_usable", "W.h", false, IOT_NUMBER, nullptr},
  {"battery.cell_imbalance", "V", false, IOT_NUMBER, nullptr},
  {"battery.cycles", "1", false, IOT_NUMBER, nullptr},
  {"battery.energy_charged", "W.h", false, IOT_NUMBER, nullptr},
  {"battery.energy_discharged", "W.h", false, IOT_NUMBER, nullptr},
  {"battery.state", "enum", false, IOT_STRING, "idle|charging|discharging|fault"},
  {"battery.soc_floor", "%", true, IOT_NUMBER, nullptr},
  {"battery.charge_current_limit", "A", true, IOT_NUMBER, nullptr},
  {"pv.power", "W", false, IOT_NUMBER, nullptr},
  {"pv.voltage", "V", false, IOT_NUMBER, nullptr},
  {"pv.current", "A", false, IOT_NUMBER, nullptr},
  {"pv.energy", "W.h", false, IOT_NUMBER, nullptr},
  {"pv.irradiance", "W/m2", false, IOT_NUMBER, nullptr},
  {"inverter.state", "enum", false, IOT_STRING, "off|standby|grid|inverting|bypass|fault"},
  {"inverter.temperature", "Cel", false, IOT_NUMBER, nullptr},
  {"inverter.grid_charge", "bool", true, IOT_BOOL, nullptr},
  {"inverter.output_priority", "enum", true, IOT_STRING, "solar|solar_battery|solar_grid|grid"},
  {"inverter.charge_priority", "enum", true, IOT_STRING, "solar|solar_grid|grid|none"},
  {"grid.available", "bool", false, IOT_BOOL, nullptr},
  {"grid.import_limit", "W", true, IOT_NUMBER, nullptr},
  {"genset.command", "enum", true, IOT_STRING, "stop|start|auto"},
  {"genset.mode", "enum", false, IOT_STRING, "off|manual|auto|test"},
  {"genset.fault", "enum", false, IOT_STRING, "none|warning|shutdown|fail_to_start"},
  {"genset.load_fraction", "1", false, IOT_NUMBER, nullptr},
  {"genset.oil_pressure", "kPa", false, IOT_NUMBER, nullptr},
  {"genset.coolant_temp", "Cel", false, IOT_NUMBER, nullptr},
  {"genset.start_battery_voltage", "V", false, IOT_NUMBER, nullptr},
  {"genset.starts", "1", false, IOT_NUMBER, nullptr},
  {"environment.temperature", "Cel", false, IOT_NUMBER, nullptr},
  {"environment.humidity", "%", false, IOT_NUMBER, nullptr},
  {"environment.co2", "[ppm]", false, IOT_NUMBER, nullptr},
  {"environment.occupancy", "1", false, IOT_NUMBER, nullptr},
  {"environment.pressure", "hPa", false, IOT_NUMBER, nullptr},
  {"environment.illuminance", "lx", false, IOT_NUMBER, nullptr},
  {"environment.contact", "enum", false, IOT_STRING, "open|closed"},
  {"environment.leak", "bool", false, IOT_BOOL, nullptr},
  {"fuel.level", "L", false, IOT_NUMBER, nullptr},
  {"fuel.level_fraction", "1", false, IOT_NUMBER, nullptr},
  {"fuel.flow", "L/h", false, IOT_NUMBER, nullptr},
  {"fuel.consumed", "L", false, IOT_NUMBER, nullptr},
  {"genset.run_hours", "h", false, IOT_NUMBER, nullptr},
  {"genset.state", "enum", false, IOT_STRING, "off|running|fault"},
  {"flow.volumetric", "m3/h", false, IOT_NUMBER, nullptr},
  {"flow.volume_total", "m3", false, IOT_NUMBER, nullptr},
  {"flow.mass", "kg/h", false, IOT_NUMBER, nullptr},
  {"light.brightness", "%", true, IOT_NUMBER, nullptr},
  {"light.color_temp", "K", true, IOT_NUMBER, nullptr},
  {"light.color", "rgb-hex", true, IOT_NUMBER, nullptr},
  {"production.count", "1", false, IOT_NUMBER, nullptr},
  {"production.rate", "/h", false, IOT_NUMBER, nullptr},
  {"security.motion", "bool", false, IOT_BOOL, nullptr},
  {"security.vehicles", "1", false, IOT_NUMBER, nullptr},
  {"security.recording", "bool", false, IOT_BOOL, nullptr},
  {"security.sound", "enum", false, IOT_STRING, "none|alarm|gunshot|glass_break|shouting|speech|animal"},
  {"security.transcript", "text", false, IOT_STRING, nullptr},
  {"hub.children", "1", false, IOT_NUMBER, nullptr},
  {"hub.permit_join", "s", true, IOT_NUMBER, nullptr},
  {"hub.pair_code", "text", true, IOT_STRING, nullptr},
  {"device.relay", "enum", true, IOT_STRING, "off|on"},
  {"device.name", "text", true, IOT_STRING, nullptr},
  {"device.online", "bool", false, IOT_BOOL, nullptr},
  {"device.rssi", "dB[mW]", false, IOT_NUMBER, nullptr},
  {"device.battery", "%", false, IOT_NUMBER, nullptr},
  {"device.snr", "dB", false, IOT_NUMBER, nullptr},
  {"level.distance", "m", false, IOT_NUMBER, nullptr},
  {"level.fraction", "1", false, IOT_NUMBER, nullptr},
  {"soil.moisture", "%", false, IOT_NUMBER, nullptr},
  {"soil.temperature", "Cel", false, IOT_NUMBER, nullptr},
  {"soil.conductivity", "uS/cm", false, IOT_NUMBER, nullptr},
  {"position.latitude", "deg", false, IOT_NUMBER, nullptr},
  {"position.longitude", "deg", false, IOT_NUMBER, nullptr},
};
static const unsigned METRIC_COUNT = sizeof(METRICS) / sizeof(METRICS[0]);

}  // namespace iotcore
