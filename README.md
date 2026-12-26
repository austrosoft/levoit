# levoit

A quieter, smarter controller for the Levoit OasisMist 4.5L humidifier.

The built-in auto mode reacts late and then reaches for the noisy heater. This one learns how your room
behaves, plans ahead, and picks the quietest setting that does the job.

## What it does

- **Rules by time of day.** Each period has a target, a lowest acceptable level, and limits on mist and heating.
- **Quiet by default.** It compares every mist and heat combination and takes the quietest one that will get there in time.
- **Boost on sudden drops**, such as an open window.
- **Fills up before bed**, so the night needs less.
- **Knows when to give up.** If humidity levels off below the target, it holds the best realistic level, or stays quiet if you prefer that at night. It tries again later.
- **Comfort mode.** No fixed target, just the best balance of humidity and noise for the hour.
- **Claude can help.** It can read the history, test rule changes in a simulation and suggest them. You approve, unless you allow direct changes. Your hard limits stay yours.

It starts by only watching. Nothing is sent to the humidifier until you tap **Take control**.

## Good to know

- VeSync has no local or official public API for this. It uses [pyvesync](https://github.com/webdjoe/pyvesync), which talks to VeSync's cloud. A change on their side can break it.
- Turn off schedules and timers in the VeSync app, or the two will compete. Changes made on the device or in VeSync are left alone for an hour.
- If this service stops, the humidifier stays on its last setting. As a safety net the app asks the device to stop itself at your ceiling.
- Noise scores are relative, not decibels.

## Run it

Try it with a simulated room:

```sh
pip install -r requirements.txt
DEMO=1 uvicorn oasis.app:app
```

For the real thing, deploy the Dockerfile with a volume at `/data` and exactly one instance.

| Variable | |
|---|---|
| `VESYNC_EMAIL`, `VESYNC_PASSWORD` | Your VeSync login. Required |
| `APP_PASSWORD` | Password for this app, at least 12 characters. Required |
| `VESYNC_COUNTRY` | Country of the VeSync account. Default `CH` |
| `VESYNC_DEVICE` | Name of the humidifier in VeSync, if you have several |
| `TZ_NAME` | Default `Europe/Zurich` |
| `ANTHROPIC_API_KEY` | Turns on the in-app chat and the comfort mode check-ins. Billed by usage |
| `CLAUDE_MODEL`, `CHECK_IN_HOURS` | Defaults `claude-sonnet-5-6` and `9,21` |
| `MCP_TOKEN` | At least 32 random characters. Turns on the MCP server |

**Use it from the Claude app instead:** set `MCP_TOKEN` and add `https://<your-domain>/mcp/<token>` as a custom connector. Anyone with that address can use it, so treat it like a password.

## Tests

```sh
pip install pytest && DEMO=1 DB_PATH=/tmp/test.db pytest
```

Not affiliated with Levoit or VeSync.
