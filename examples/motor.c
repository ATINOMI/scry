/* DWARF fixture only. The demo never runs target code. */
struct Telemetry {
  float target_rpm, speed_rpm, error_rpm, current_a;
  float voltage_v, temperature_c, duty_pct, position_deg;
};
volatile struct Telemetry motor = {900};
