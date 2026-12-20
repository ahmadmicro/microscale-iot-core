// GENERATED from schema/canonical/lora-ids.yaml by tools/gen_fw_registry.py
// Do not edit - re-run the generator. An id never changes meaning (docs/lora-link.md).
#pragma once

#define MS_LORA_ELECTRICAL_VOLTAGE 1
#define MS_LORA_ELECTRICAL_CURRENT 2
#define MS_LORA_ELECTRICAL_ACTIVE_POWER 3
#define MS_LORA_ELECTRICAL_REACTIVE_POWER 4
#define MS_LORA_ELECTRICAL_APPARENT_POWER 5
#define MS_LORA_ELECTRICAL_POWER_FACTOR 6
#define MS_LORA_ELECTRICAL_FREQUENCY 7
#define MS_LORA_ELECTRICAL_ENERGY 8
#define MS_LORA_ELECTRICAL_ENERGY_EXPORT 9
#define MS_LORA_BATTERY_SOC 10
#define MS_LORA_BATTERY_SOH 11
#define MS_LORA_BATTERY_VOLTAGE 12
#define MS_LORA_BATTERY_CURRENT 13
#define MS_LORA_BATTERY_POWER 14
#define MS_LORA_BATTERY_TEMPERATURE 15
#define MS_LORA_BATTERY_CAPACITY_USABLE 16
#define MS_LORA_BATTERY_CELL_IMBALANCE 17
#define MS_LORA_BATTERY_CYCLES 18
#define MS_LORA_BATTERY_ENERGY_CHARGED 19
#define MS_LORA_BATTERY_ENERGY_DISCHARGED 20
#define MS_LORA_BATTERY_STATE 21  // 0 = idle, 1 = charging, 2 = discharging, 3 = fault
#define MS_LORA_BATTERY_SOC_FLOOR 22
#define MS_LORA_BATTERY_CHARGE_CURRENT_LIMIT 23
#define MS_LORA_PV_POWER 24
#define MS_LORA_PV_VOLTAGE 25
#define MS_LORA_PV_CURRENT 26
#define MS_LORA_PV_ENERGY 27
#define MS_LORA_PV_IRRADIANCE 28
#define MS_LORA_INVERTER_STATE 29  // 0 = off, 1 = standby, 2 = grid, 3 = inverting, 4 = bypass, 5 = fault
#define MS_LORA_INVERTER_TEMPERATURE 30
#define MS_LORA_INVERTER_GRID_CHARGE 31  // 0 = false, 1 = true
#define MS_LORA_INVERTER_OUTPUT_PRIORITY 32  // 0 = solar, 1 = solar_battery, 2 = solar_grid, 3 = grid
#define MS_LORA_INVERTER_CHARGE_PRIORITY 33  // 0 = solar, 1 = solar_grid, 2 = grid, 3 = none
#define MS_LORA_GRID_AVAILABLE 34  // 0 = false, 1 = true
#define MS_LORA_GRID_IMPORT_LIMIT 35
#define MS_LORA_GENSET_COMMAND 36  // 0 = stop, 1 = start, 2 = auto
#define MS_LORA_GENSET_MODE 37  // 0 = off, 1 = manual, 2 = auto, 3 = test
#define MS_LORA_GENSET_FAULT 38  // 0 = none, 1 = warning, 2 = shutdown, 3 = fail_to_start
#define MS_LORA_GENSET_LOAD_FRACTION 39
#define MS_LORA_GENSET_OIL_PRESSURE 40
#define MS_LORA_GENSET_COOLANT_TEMP 41
#define MS_LORA_GENSET_START_BATTERY_VOLTAGE 42
#define MS_LORA_GENSET_STARTS 43
#define MS_LORA_ENVIRONMENT_TEMPERATURE 44
#define MS_LORA_ENVIRONMENT_HUMIDITY 45
#define MS_LORA_ENVIRONMENT_CO2 46
#define MS_LORA_ENVIRONMENT_OCCUPANCY 47
#define MS_LORA_ENVIRONMENT_PRESSURE 48
#define MS_LORA_ENVIRONMENT_ILLUMINANCE 49
#define MS_LORA_ENVIRONMENT_CONTACT 50  // 0 = open, 1 = closed
#define MS_LORA_ENVIRONMENT_LEAK 51  // 0 = false, 1 = true
#define MS_LORA_FUEL_LEVEL 52
#define MS_LORA_FUEL_LEVEL_FRACTION 53
#define MS_LORA_FUEL_FLOW 54
#define MS_LORA_FUEL_CONSUMED 55
#define MS_LORA_GENSET_RUN_HOURS 56
#define MS_LORA_GENSET_STATE 57  // 0 = off, 1 = running, 2 = fault
#define MS_LORA_FLOW_VOLUMETRIC 58
#define MS_LORA_FLOW_VOLUME_TOTAL 59
#define MS_LORA_FLOW_MASS 60
#define MS_LORA_LIGHT_BRIGHTNESS 61
#define MS_LORA_LIGHT_COLOR_TEMP 62
#define MS_LORA_PRODUCTION_COUNT 63
#define MS_LORA_PRODUCTION_RATE 64
#define MS_LORA_SECURITY_MOTION 65  // 0 = false, 1 = true
#define MS_LORA_SECURITY_VEHICLES 66
#define MS_LORA_SECURITY_RECORDING 67  // 0 = false, 1 = true
#define MS_LORA_SECURITY_SOUND 68  // 0 = none, 1 = alarm, 2 = gunshot, 3 = glass_break, 4 = shouting, 5 = speech, 6 = animal
#define MS_LORA_DEVICE_RELAY 69  // 0 = off, 1 = on
#define MS_LORA_DEVICE_ONLINE 70  // 0 = false, 1 = true
#define MS_LORA_DEVICE_RSSI 71
#define MS_LORA_DEVICE_BATTERY 72
