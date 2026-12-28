# levoit

A quieter, smarter controller for the Levoit OasisMist 4.5L humidifier.

The built-in auto mode reacts late and then reaches for the noisy heater. This one learns how your room
behaves, plans ahead, and picks the quietest setting that does the job.

## What it does

- **Rules by time of day.** Each period has a target, a lowest acceptable level, and limits on mist and heating.
- **Off hours.** Outside the hours you set, 21:30 to 07:45 to begin with, the humidifier is switched off. A boost or a manual setting still works.
- **Going to bed early.** One tap starts the quiet period right away, for that evening only.
- **Quiet by default.** It compares every mist and heat combination and takes the quietest one that will get there in time.
- **Boost on sudden drops**, such as an open window.
- **Fills up before bed**, so the night needs less.
- **Knows when to give up.** If humidity levels off below the target, it holds the best realistic level, or stays quiet if you prefer that at night. It tries again later.
- **Dark at night.** The humidifier's own display goes off for the periods you choose and comes back on afterwards.
- **Empty-tank light.** The night light glows red when the tank is empty, by default not at night. Afterwards it goes back to how you had it.
- **Comfort mode.** No fixed target, just the best balance of humidity and noise for the hour.
- **Claude can help.** It can read the history, test rule changes in a simulation and suggest them. You approve, unless you allow direct changes. Your hard limits stay yours.
- **Weather alongside.** Optional: enter your town or district under Rules, and outdoor temperature and moisture appear next to the humidity, past hours included. It is only shown, it doesn't steer anything.

It starts by only watching. Nothing is sent to the humidifier until you tap **Take control**.

## Good to know

- VeSync has no local or official public API for this. It uses [pyvesync](https://github.com/webdjoe/pyvesync), which talks to VeSync's cloud. A change on their side can break it.
- Turn off schedules and timers in the VeSync app, or the two will compete. Changes made on the device or in VeSync are left alone for an hour.
- If this service stops, the humidifier stays on its last setting. As a safety net the app asks the device to stop itself at your ceiling. The manual describes that stop for auto mode only, so whether it also works while this app is in control is still to be tested.
- The display and night light commands come from pyvesync and are still to be tested on the real humidifier. The library sends at least 40% brightness for the light, so it may be bright in a dark room.
- Noise scores are relative, not decibels.
- Weather comes from [Open-Meteo](https://open-meteo.com/) (CC BY 4.0, free for non-commercial use). It is modelled for the area, not measured at your window. Only the place you enter and its coordinates, rounded to about 1 km, are sent there. The place is kept in the app's database, not in the code.

## Run it

Try it with a simulated room:

```sh
pip install -r requirements.txt
DEMO=1 uvicorn oasis.app:app
```

For the real thing, deploy the Dockerfile with a volume at `/data` and exactly one instance.

Set one variable, `STORAGE_KEY`: at least 32 random characters, for example from a password generator. It encrypts the stored VeSync login.

Then open the app and set it up. You enter:

1. **The setup code** from the server log. The address is public, so this proves the server is yours. It changes on every restart until setup is done.
2. **Your VeSync login.** It is checked right away.
3. **A new password for this app**, at least 12 characters. Your phone then stays signed in for 180 days.

The app password is stored as a hash. The VeSync login is encrypted in the database with `STORAGE_KEY`, which is kept outside the volume. A copy of the volume or a backup is therefore not enough to read it. Someone who can see both the volume and the variables, or who controls the running service, still can: the server has to open it by itself after a restart. If the key is lost or changed, enter the VeSync login again.

The other variables are optional:

| Variable | |
|---|---|
| `VESYNC_DEVICE` | Name of the humidifier in VeSync, if you have several |
| `TZ_NAME` | Default `Europe/Zurich` |
| `ANTHROPIC_API_KEY` | Turns on the in-app chat and the comfort mode check-ins. Billed by usage |
| `CLAUDE_MODEL`, `CHECK_IN_HOURS` | Defaults `claude-sonnet-5-6` and `9,21` |
| `RESET_LOGIN` | Forgot the app password? Set this to any new value: it clears the logins once and logs a new setup code. History and rules stay |
| `MCP_TOKEN` | At least 32 random characters. Turns on the MCP server |

**Use it from the Claude app instead:** set `MCP_TOKEN` and add `https://<your-domain>/mcp/<token>` as a custom connector. Anyone with that address can use it, so treat it like a password.

## Tests

```sh
pip install pytest && DEMO=1 DB_PATH=/tmp/test.db pytest
```

Not affiliated with Levoit or VeSync.
