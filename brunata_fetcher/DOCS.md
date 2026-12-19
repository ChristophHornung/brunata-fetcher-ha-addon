# Brunata Fetcher

Pulls heating, cold-water and warm-water consumption from the Brunata
München Nutzerportal (BRUdirekt) and publishes it to Home Assistant as
MQTT sensors — ready for the Energy Dashboard. Requires Home Assistant
2025.11 or newer.

## Configuration

| Option | Description |
|---|---|
| `email` | Your Brunata portal email (required) |
| `password` | Your Brunata portal password (required) |
| `energy_types` | Which consumption types to fetch — Heizung, Kaltwasser, Warmwasser |
| `scan_interval_hours` | How often to poll the portal (1–168, default 24) |

The advanced `mqtt_*` options only need filling in if you're **not** using
the Home Assistant MQTT add-on — leave them empty and the broker is
resolved automatically.

## What you get

Entities appear under the **BRUdirekt** device, plus one device per room:

- Heating, cold-water and warm-water totals — Energy Dashboard ready
- A weather-adjusted ("witterungsbereinigt") companion for each heating
  sensor
- Per-room heating breakdown in kWh
- Building-average comparison — your year-to-date usage as a percentage
  of the building average. Cold water also has a "(Monat)" sensor for the
  current month alone, which is Brunata's estimate until the month closes
- A portal-health sensor, plus a notification if a fetch fails

You can rename any entity in Home Assistant without breaking the add-on.

## Historical backfill

To pull your consumption history back to 2023 into the Energy Dashboard:

**Developer Tools → Actions → `mqtt.publish`**, topic
`brunata_fetcher/cmd/backfill`, empty payload, then **Perform Action**.

It runs once in the background (a couple of minutes) and is safe to
re-run.

### Building-comparison history

To fill the "vs. Gebäude" sensors' monthly history (your year-to-date
usage as a % of the building average at each month-end, back to 2023 —
the same figure the live sensor shows; "(Monat)" gets each month's own
percentage), publish to topic
`brunata_fetcher/cmd/backfill_comparison` the same way. It only adds
statistics rows for closed months and doesn't touch the energy history,
so it is safe to run on its own and to re-run. Re-run it now and then to
record the final "(Monat)" percentage of months that have since closed.

## Troubleshooting

- Check the add-on log first.
- `LOGIN_FAILED` in the log → check your `email` and `password`.
- No entities appear → make sure the Home Assistant MQTT integration is
  set up and the broker is reachable.
- The heating or warm-water "vs. Gebäude" value looks off early in the
  year → the portal only provides whole numbers for that comparison, so
  the percentage is rough until more consumption has added up.
- Values haven't changed in days → almost always normal. Brunata
  recomputes the current month's "Prognose" (forecast) on an irregular
  schedule and it can sit unchanged for several days at a time. Compare
  against the Prognose number in the Brunata portal UI to confirm.
