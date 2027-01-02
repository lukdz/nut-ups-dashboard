<h1 align="center">
  <img src="docs/logo.svg" width="510" alt="nut-ups-dashboard">
</h1>

[nut-ups-dashboard](https://github.com/lukdz/nut-ups-dashboard) is a small
self-hosted web page, written in [Python](https://www.python.org/) and plain
[JavaScript](https://developer.mozilla.org/en-US/docs/Web/JavaScript) and
released under the [MIT license](https://opensource.org/license/mit), that shows
at a glance how long an uninterruptible power supply (UPS, a battery that keeps
computers running in a power cut) will last and which computers are shutting
down. It is for people who run a home or small office server with
[Network UPS Tools](https://networkupstools.org/) (NUT) on
[Debian](https://www.debian.org/) or
[Raspberry Pi OS](https://www.raspberrypi.com/software/). It is a hobby project
that aims to stay readable in a panic and light enough for a
[Raspberry Pi 3](https://en.wikipedia.org/wiki/Raspberry_Pi). First released on
2026-12-31, current version 0.1.2 of 2027-01-01.

[Get started](#getting-started) · [Settings](#settings) · [Data for scripts](#read-the-data-with-a-script-or-an-agent) · [Design](#design) · [Participation](#participation)

**On a normal day**

<img src="docs/mains.png" width="760" alt="The page on mains power with the last week selected. Beside Automatic shutdown, the event list shows a 25-second power cut and a drop in charge from 100% to 58%.">

**In a power cut**

<img src="docs/power-cut.png" width="760" alt="The page during a power cut: about 9 minutes left, battery 93%, load 56%, out for 37 seconds, and two servers that should be shutting down">

The pictures show simulated readings. The page also works [on a phone](docs/phone.png).

- **One page, no tabs.** In a power cut the time left, the battery and each
  computer's state move to the top. It turns yellow on battery and red at 20%.
- **It says when it does not know.** Old readings are never shown as current,
  and lost contact never looks like mains power.
- **History** for an hour to a year: mains voltage, battery charge and voltage,
  load and battery time, plus every recorded power cut.
- **It only reads.** The page cannot switch the UPS or any computer off.
- **No accounts, no cloud, no tracking.** Nothing leaves your network unless you
  turn on the optional alerts.

## Getting Started

### Try it without a UPS

You only need Python 3.11 or newer. This simulates a power cut that empties the
battery in about 95 seconds.

```sh
git clone https://github.com/lukdz/nut-ups-dashboard.git
cd nut-ups-dashboard
python3 test/test-ups-page.py demo battery
```

Open <http://127.0.0.1:9900/>. Press Ctrl+C to stop. Other states are listed at
the top of [the test file](test/test-ups-page.py).

### Install it

Use the machine that the UPS is connected to. It needs Debian 12 or newer, or a
system based on it, on a 64-bit ARM or x86 processor, 3 GB of free disk space, and NUT
already working as a [server](https://networkupstools.org/docs/user-manual.chunked/Configuration_notes.html).

```sh
sudo apt install -y git nut curl logrotate python3
upsc -l
git clone https://github.com/lukdz/nut-ups-dashboard.git
cd nut-ups-dashboard
sudo ./install
```

`upsc -l` lists the names of your UPSes. The installer expects one called `ups`. If
yours has another name, the installer stops and tells you to set it in
`/etc/ups-history/config.toml`. Then run it again. It stops without changes if another
program already uses the same service names or port 8428. A successful run looks like
this:

```text
Downloading VictoriaMetrics 1.158.0
Waiting for new readings, up to 90 seconds
Installed. The page is on port 9000 of this machine: 192.0.2.5
Power cuts are not recorded yet. See "Record power cuts" in README.md.
```

Open `http://192.0.2.5:9000/` with your machine's address in a browser.

**Anyone who can reach port 9000 can see the page. It has no login.** Keep it on a
network you trust and never forward the port from the Internet.

### Record power cuts

The live status works without this step. The list of past power cuts needs `upsmon`, the
part of NUT that watches the UPS, to call a small script on every event. The installer does not touch your NUT configuration, because it may
control real shutdowns. If `/etc/nut/upsmon.conf` has no `NOTIFYCMD` line yet, add
this:

```text
NOTIFYCMD /usr/local/sbin/ups-event
NOTIFYFLAG ONLINE SYSLOG+EXEC
NOTIFYFLAG ONBATT SYSLOG+EXEC
NOTIFYFLAG LOWBATT SYSLOG+EXEC
NOTIFYFLAG REPLBATT SYSLOG+EXEC
NOTIFYFLAG COMMOK SYSLOG+EXEC
NOTIFYFLAG COMMBAD SYSLOG+EXEC
```

Then create the log and restart the monitor while mains power is on:

```sh
sudo -u nut touch /var/log/ups/events.log
sudo systemctl restart nut-monitor
```

If you already use [upssched](https://networkupstools.org/docs/man/upssched.html),
call `/usr/local/sbin/ups-event ONBATT` and so on from your own command script
instead.

### Settings

Everything is in `/etc/ups-history/config.toml`. The
[example](config.example.toml) explains each line. List your computers under
`[machines]` with the addresses they connect from, so that the page can show whether
they are connected and whether they shut down. By default the page expects them to
shut down when the UPS reports a low battery, as NUT does. If yours shut down after a
fixed time, set `shutdown_delay`. After a change run:

```sh
sudo systemctl restart ups-collector ups-readings ups-page
```

### Update or remove it

To update, run `git pull` and `sudo ./install` again. Settings, passwords and
readings stay. Avoid it during a power cut, because the page then forgets which
computers were connected. To remove it:

1. Take `ups-event` out of your NUT configuration and restart `nut-monitor`.
2. Remove the programs:

   ```sh
   sudo systemctl disable --now ups-page ups-collector ups-readings ups-database ups-kuma.timer
   cd /etc/systemd/system
   sudo rm ups-page.service ups-collector.service ups-readings.service ups-database.service ups-kuma.service ups-kuma.timer
   sudo rm /usr/local/lib/ups-page.py /usr/local/lib/ups-page.html /usr/local/lib/ups-page.svg /usr/local/lib/ups-history.py
   sudo rm /usr/local/lib/ups-victoria-metrics /usr/local/sbin/ups-event /etc/logrotate.d/ups-history
   sudo systemctl daemon-reload
   ```

3. The readings stay in `/var/lib/ups-database` and `/var/log/ups`, and the settings
   and passwords in `/etc/ups-history`. Delete those folders if you do not need them.
   Then remove the two accounts with `sudo userdel ups-history` and
   `sudo userdel ups-database`.

## Read the data with a script or an agent

These addresses return [JSON](https://www.json.org/) without a login:

| Address | Content |
| --- | --- |
| `/api/status` | Current state, charge, seconds left, load, voltages and each computer |
| `/api/cuts` | Daily summary and up to eight most recent power cuts in the last 30 calendar days |
| `/api/charts/24h` | Lowest, average and highest values plus logged events. Also `1h`, `7d`, `30d` and `1y` |

```console
$ curl -s http://192.0.2.5:9000/api/status
{"state": "mains", "age": 0.9, "elapsed": null, "flags": ["OL"], "low": false,
 "charge": 100.0, "runtime": 1200.0, "load": 24.0, "mains": 231.0, ...}
```

`state` is `mains`, `battery`, `lost` (no contact with the UPS) or `problem` (an
unusual status, such as a forced shutdown). `age` is the number of seconds
since the last good reading. The database is read in the background, so the first
request for `/api/cuts` or `/api/charts/…` can return `null` data. Ask again after a
second.

Chart `start` and `end` are Unix times in seconds. The selected window moves
with the clock even if the database is unavailable. Each entry in `events`
has a NUT `type`, `start` and `end`. For `ONBATT` and `COMMBAD`, the end is the
logged return of power or contact. If the live reading sees mains return
first, `estimated_end: true` marks the provisional time and the page shows
`~` before the duration. Otherwise `end` is `null` for warnings and missing
recoveries. An open cut is only marked `now` while the UPS is reporting
battery power. If the event log is unavailable, `events` is `null`.

Both endpoints report the starting charge (`from`) and lowest charge (`low`)
for completed cuts. The lowest reading includes the minute after power returns
because the UPS can be slow to update. Missing readings are `null`. Both
responses set `charge_pending` while waiting for the first charge lookup.
Their `age` refers to the cached charts or daily summary.

On the machine itself there is more:

- `upsc ups` prints every value the UPS reports.
- `/var/log/ups/readings.log` has one line every 15 seconds and
  `/var/log/ups/events.log` one line for each event. Both need `sudo`.
- The database answers any
  [MetricsQL](https://docs.victoriametrics.com/victoriametrics/metricsql/) query on
  `127.0.0.1:8428`. This login can also write.

```sh
sudo sh -c 'curl -s -u "ups:$(cat /etc/ups-history/password)" \
  --data-urlencode "query=min_over_time(ups_battery_charge_percent[1d])" \
  http://127.0.0.1:8428/api/v1/query'
```

## Rationale

General monitoring dashboards show UPS values well when nothing is wrong. In a power
cut they need clicks, show many numbers of equal size and often keep displaying the
last reading as if it were live. This page was made to answer three questions within
a second: is the power out, how long is left, and do I need to do anything?

## Design

```text
UPS ── NUT ─┬─ ups-page ───────────── web page on port 9000
            ├─ ups-collector ── ups-database ── charts
            ├─ ups-readings ── readings.log (second copy)
            └─ ups-event ───── events.log ──────── history events
```

- [ups-page.py](src/ups-page.py) asks NUT every two seconds and serves
  [one HTML file](src/ups-page.html). It uses only the Python standard library.
  Live status does not depend on the database.
- [ups-history.py](src/ups-history.py) stores readings every 15 seconds in
  `ups-database`, a private copy of
  [VictoriaMetrics](https://victoriametrics.com/), a time series database under the
  [Apache License 2.0](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/LICENSE).
  The installer downloads a fixed version and checks it. It listens only on the
  machine itself and keeps 18 months. It stops storing when less than 3 GB of disk
  space is free.
- [ups-event](src/ups-event) writes each NUT event to a file, so power cuts shorter
  than 15 seconds are recorded too.
- The services run without root rights under
  [systemd](https://systemd.io/), which starts them at boot. They give way to NUT when
  memory runs out. See [their files](systemd).

History opens at 24h on the first visit. Your browser remembers the last range
you select if it allows local storage.

Charts use the finest step that fits the readings that exist. A range longer than
the history shows everything so far and says since when.

An amber line and lightning bolt mark the start of each recorded power cut on
all five charts. Shading shows its duration when it is wide enough to see.
The mains chart also marks lost contact with a purple diamond and battery
warnings or forced shutdowns with a red triangle. The Events panel follows the
selected history range. On wide screens it matches the height of Automatic
shutdown. Scroll inside the list for older events. It shows exact times and
charge changes, including events too close together to show separately.
It remains available when the database is down.
Markers use the current NUT event log. A gap in readings alone says nothing
about whether the power went out.

**Limits.** The battery time is the UPS's own estimate and can fall quickly. *Ready*
means that a computer is connected to NUT, not that its shutdown was tested. The
values are UPS readings, not a power quality measurement. An abrupt loss of power can
lose the last five minutes of charts and the last lines of `readings.log`.

### Optional alerts

`ups-kuma` reports every minute to
[Uptime Kuma](https://github.com/louislam/uptime-kuma), a self-hosted monitor that can
send an email or message when something is down or stops reporting. It sends the
monitor state and a short text with the charge, battery time, load and voltage to the
address you set. Create three monitors of the type *Push* there, set `kuma` in `config.toml` and put
their tokens in `/etc/ups-history/kuma.json`:

```json
{"UPS connection": "token1", "UPS mains power": "token2", "UPS history": "token3"}
```

```sh
sudo chmod 600 /etc/ups-history/kuma.json
sudo systemctl enable --now ups-kuma.timer
```

## Tests

```sh
python3 test/test-ups-page.py
```

The tests simulate the UPS and the database on the same machine and need nothing
else. The installer was tested with a simulated UPS on Debian 13 (ARM) and Debian 12
(x86). The page runs with one APC Back-UPS ES 700G on a Raspberry Pi 3. A real power cut
with this page, 120 V mains and a full year of history have not been tried yet.

## Participation

Bug reports and pull requests are welcome on
[GitHub](https://github.com/lukdz/nut-ups-dashboard/issues), the only place for them.
This is a spare-time project, so an answer can take a while, and changes that make
the page busier may be declined. Please include a test and run the tests above. There
is no Contributor License Agreement: contributions are made under the MIT license.
There is no formal code of conduct. Be kind and stay on topic.

Versions follow [Semantic Versioning](https://semver.org/).

## See also

[macos-nut-shutdown](https://github.com/lukdz/macos-nut-shutdown) warns and shuts
down Macs that use the same NUT server.

## Authors

[lukdz](https://github.com/lukdz) is the only maintainer. Please use
[GitHub issues](https://github.com/lukdz/nut-ups-dashboard/issues) to get in touch.

## License

[MIT](LICENSE). NUT and VictoriaMetrics are separate programs under their own
licenses.
