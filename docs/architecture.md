# Architecture

How the web UI is put together: its processes, who may do what, where it keeps its
data and in which order things start and stop. The reasons behind these choices are
in [decisions.md](decisions.md).

## Processes

```
browser ──HTTPS/HTTP──▶ gateway (unprivileged)  ──Unix socket──▶ core (root)
                        login, CSRF, TLS,                         settings, fans,
                        static files                              daemons, history
                                                                     │
                                       ┌─────────────────────────────┼──────────────┐
                                       ▼                             ▼              ▼
                                 hddfancontrol                    hd-idle      smartctl, ipmitool,
                                 (measures only)                (spin-down)    sensors-detect
```

- **Core** (`__main__.py`, `web.py`), root. It builds everything from the environment,
  writes the PWM files, starts the daemons and keeps the history. Its API listens on a
  **Unix socket only** (folder mode 0710, socket 0660 for the gateway's group), never
  on the network. `core_guard` checks the peer of each connection (`SO_PEERCRED`):
  only the gateway's user and root may talk to it. Every request that changes
  something is written to the audit log (`[audit]`).
- **Gateway** (`gateway.py`), the user `hddfancontrol-webui` (`WEBUI_USER`). It is the
  only process the network reaches: it serves the pages, checks the login, CSRF, the
  `Host` header and the client network, speaks TLS, and forwards `/api/…` and
  `/metrics` to the core. It runs with `python -I`, a filtered environment and no
  writable home. See [security.md](security.md).
- **hddfancontrol** measures the drive temperatures without waking sleeping drives and
  writes them to a JSON lines log. It never touches a fan: it always runs with
  `--fan-cmd /bin/true`. See [fan-control.md](fan-control.md).
- **hd-idle** spins down the drives that have a spin-down time.
- Short-lived programs: `smartctl` (SMART data and self-tests), `sdparm` (whether a SAS
  drive that is not ready only sleeps), `sensors-detect` and `modprobe` (sensor modules
  at start), `ipmitool` (the BMC of a server, experimental, [bmc.md](bmc.md)), `openssl`
  (the self-signed certificate, in the gateway).

Without a usable gateway user (as root: a missing user, root itself or root's group),
there is no gateway and no web UI, but the core still controls the fans. It never
falls back to `nobody`.

Every program of the core is started with `aio.start_program`, never through a shell,
and every value that reaches a command line has been checked by `settings.from_dict`.

## Inside the core

| Module | Job |
| --- | --- |
| `supervisor.py` | Runs hddfancontrol and hd-idle (`Daemon`: restart with a growing delay, 5 s doubling to 60 s), owns the fan controller, manual control and the PWM test behind one lock |
| `fancontrol.py` | Writes the PWM files: curve and auto modes, manual control, the safety rules |
| `templog.py` | Reads the last line of hddfancontrol's temperature log, and empties it before it gets large in memory |
| `answers.py` | Asks each drive alone whether hddfancontrol can measure it, to leave out a dead one (`LEAVE_OUT_DEAD_DRIVES`) |
| `hardware.py` | Reads `/dev/disk/by-id` (the drives alone: no array, volume or optical drive), `/sys/class/hwmon`, `/sys/class/block`, `/proc`; never sends a command to a drive (nor reads a `drivetemp` temperature, which does); the host report of the hardware support request |
| `settings.py` | The settings and their only validation |
| `codes.py` | The code of each problem (`HFC-201`), for the alerts, the log and the answers of the API; [errors.md](errors.md) explains them |
| `monitor.py`, `history.py` | Records temperatures and fan speeds, reads SMART, raises alerts |
| `alerts.py`, `notify.py` | Alert states, notes, quiet hours, sending to ntfy, Gotify or JSON |
| `smart.py`, `drivedb.py` | SMART data and self-tests; brand and recording type of a model |
| `cron.py` | The cron expressions of every schedule |
| `bmc.py` | EXPERIMENTAL: the iDRAC or iLO of a server |
| `labels.py`, `bays.py` | Names of drives and fans, the bay map |
| `backup.py` | The settings and the names in one document, exported and imported (`/api/backup`) |
| `updates.py` | Once a day, the latest release on GitHub, for the footer of the page (`CHECK_UPDATES`) |
| `privsep.py`, `tls.py`, `auth.py` | The gateway's user and folders, TLS, credentials and the access token |
| `twofactor.py`, `qr.py` | The codes of the two-factor login, and the QR code that brings its secret to the phone |
| `watchdog.py` | A thread that puts the fans at full speed when the event loop stands still all the same |
| `aio.py`, `storage.py`, `echo.py` | What must not hold the event loop: programs, a disk that does not answer, the lines on stdout and stderr (always UTF-8: `write_utf8`) |

Nothing blocks the event loop: file and SQLite work goes through `asyncio.to_thread`,
programs through `aio.start_program`. That one starts each program from a thread of its
own: asyncio starts them on the event loop, which stands still until the kernel has read
the program from its disk ([why](decisions.md#fan-control)). A test
(`tests/test_core.py`) runs the whole core and fails if its event loop opens a file, but
in `/sys`, `/dev` and `/proc`, or starts a program.

The control of the fans waits for none of those threads. They are few (asyncio starts
four more than there are processors), and when the disk of `/config` does not answer,
each request that needs it keeps one until it does. For the two things that the control
needs of that disk, to read the newest sample and to save the state of the fans, there
is `storage.DiskThread`: a thread for each, waited for `READ_PATIENCE_S` (1 s) and
`STATE_PATIENCE_S` (5 s) at most. The status of the page reads the sample in the same
way ([why](decisions.md#fan-control)).

The database has a `DiskThread` too, the only thread that uses it (`_on_disk` of
`history.py`), and whoever asks waits `PATIENCE_S` (30 s) at most. When a call is late
the next ones are refused at once, with an `sqlite3.OperationalError`, until it ends. So
the alerts go on without the history, and the page is told that it cannot be read (503
`history_unavailable`; [why](decisions.md#data)). The same goes for a database that cannot
be opened at the start: each use tries again.

## Where the data lives

Everything is in `/config` (`CONFIG_DIR`), written with mode 0600 through
`storage.write_atomic` (temporary file, fsync, rename, fsync of the folder), so a power
cut never leaves an empty file. The core runs with umask 077.

| Path | Owner | What |
| --- | --- | --- |
| `settings.json` | core | The settings; wins over the environment |
| `environment-places.json` | core | The chip, and the place of now, of each fan and extra sensor that the environment names by its path ([Chips](fan-control.md#extra-sensors)) |
| `labels.json`, `bays.json` | core | Names of drives and fans, the bay map. One that cannot be read at the start is kept as `….unreadable-<time>` when a change needs a new one (`set_aside`) |
| `bmc.json` | core | EXPERIMENTAL: who drives the fans of a server and how |
| `pwm-state.json` | core | The original mode of each PWM output and its chip, with the boot id |
| `history.db` | core | SQLite (WAL): samples, SMART summaries, alert notes, `meta` |
| `templog/` | hddfancontrol | Its temperature log, only on a host that has no place in memory for it ([Measuring](fan-control.md#measuring)) |
| `web/` | gateway | `auth.json` (scrypt), `two-factor.json`, `token.json`, the self-signed certificate |
| `web-tls/` | core | Copies of `TLS_CERT`/`TLS_KEY`, readable by the gateway's group |

Root never writes in or follows anything inside `web/`: a gateway taken over could
plant links there. At start, `tighten_config` closes older files of `/config`, and a
`/config` the gateway could write is closed first (`_close_config`, the sticky bit
does not count); when it cannot be closed, no gateway runs (see
[security.md](security.md)).

## Settings

`settings.json` wins over the environment variables, which keep working for a
container set up the upstream way (`env_document`). The quotes around a value, which a list
in the YAML leaves there, go at the start of the core (`_plain_environment`), but for the
username and the password ([why](decisions.md#data)). A broken file falls back to the
environment, and variables with an invalid value to the defaults, all of them, with no fan
controlled; the page says which of the two it is (`SettingsStore.unusable`). Applying
settings restarts hddfancontrol and hd-idle; names, bays and the BMC configuration have
their own files and never restart anything.

The PWM outputs are kept with the `/sys/devices/…` path of their chip. When the hwmon
numbers change (`hwmon2` becomes `hwmon3`, at a reboot or when a module is loaded again),
`Supervisor._placed` finds the same output again (`Hardware.locate`), saves the settings
and moves the label. It runs at every start of the daemons and the fan controller
(`_look_again`, in `_start_daemons`): the start of the web UI, a save, **Restart**, manual
control on and off, before and after a PWM test. A fan
whose chip is gone is listed in `missing_pwms` and only that fan is not controlled: the
others are, and hddfancontrol measures the drives all the same. When its old path is
another fan's now, the missing fan is kept, with its label, under a hwmon number that
nothing has (`_aside`), so that no path stands for two fans. When no fan is left to
control, the mode is `fans_missing` rather than `running`. While the list is not
empty, or a chip has gone or changed number since the start (`_astray`: it is not at its
path, a fan cannot be written, or hddfancontrol, which exits when it cannot read an extra
sensor, does not stay up; a drive that is not there counts too), or a fan that is not driven
any more is still owed its mode
([Writing the PWM files](fan-control.md#writing-the-pwm-files)), the supervisor looks again
every `PLACE_PERIOD` (60 s) and after each sensor scan of the page (`recheck_fans`), and
restarts when something changed. The
chip of a fan is always the host's: `apply` drops one sent with the settings (but for
that of a backup, below), and `_placed` finds the real one with `Hardware.chip_of`. A fan
of the settings in force keeps the chip recorded for it instead: it is followed if the
chip changed number, and if the chip is gone the settings can be saved all the same, with
the fan missing, and what was saved for it, until the chip is back. A chip whose path
`from_dict` would refuse (`is_chip_path`) is not recorded: that fan stays at its path. The chip is
read from the hwmon folder of the path, so it is recorded only from a PWM file that is
there: a path that is no file is an unknown fan (`unknown_pwm` at a save, missing at a
start), whatever chip has its folder. Saving at
start and moving the label are extras: when `/config` is full or read only, the error
is logged (`ERROR: …`) and the fans are controlled at their new place anyway. An apply
still fails with `save_failed` when the settings cannot be saved (that is what was
asked), but never because of a label.

A page may have read the settings long before it saves them, and a chip that comes back
or goes meanwhile changes the path of its fans and sensors. So the settings have a
revision (`Supervisor.revision`), which counts the changes of what is in force. It comes
with every answer that holds the settings and is in the status (`settings_revision`), so
a page knows when to read them again (the names and the bay map are counted there in the
same way, `labels_revision` and `bays_revision`); and a save names the revision its document was
made from (`revision`, next to the settings). `apply` then follows the paths of that
revision through the moves made since (`_moved`, the last `MOVES_KEPT`, 100;
`_renamed`), under the lock that the moves are made under. A document without a revision
(a program) is taken as it is: a path of the settings in force is that fan or sensor,
any other one is what the host has there.

A backup is of another day, or of another host, so its paths say nothing by themselves.
`GET /api/backup` writes the chip of each fan and sensor next to it, and that of every
named fan (`chips`); `POST /api/backup` applies the settings with `apply(backup=True)`,
the only case in which a chip that comes from outside counts. Each fan and sensor is
then looked for on its chip, as at a start: found under another number, or missing,
never another chip's output. The names are placed after them (`place_labels`). The fans
in force are looked for first, so that their names follow a chip that has just changed
number, and they start again at once where they are, since the backup may still be
refused and no later look would find anything new; the moves of the backup's paths move
none of the names this host has, and no form of a page that was drawn before the import
follows them.

The extra temperature sensors are kept with their chip in the same way
(`_placed_sensors`, `missing_hwmons`). One that is not on the host is not written to,
so nothing is refused: hddfancontrol is started without it (`Supervisor._measured`),
and whatever reads a sample counts the sensors of `Supervisor.sensors`, never those of
the settings. The sensor of an NVMe drive is found on its drive whatever number the
kernel gave the controller (`nvme0`, `nvme1`), which can change at any boot.
[Fan control](fan-control.md#extra-sensors) has the rest. A drive that is gone is left out
of what hddfancontrol gets in the same way (`_away`, `missing_drives`).

## Start and stop

With anything on the command line the core does not start (`_answer_arguments`): it answers
`--version` and `--help`, and refuses the rest.

Nothing about `/config` keeps the core from starting ([why](decisions.md#fan-control)).
Settings that cannot be read give way to the environment, names and bays to none, the
history to a later try. The gateway goes on with its folder of the runs before when
`/config` is read only, or gets a temporary one when it has no credentials there. When not
even that can be made, nor the folder of the socket (`_temp_dir`: the usual temporary
folder, then `MEMORY_PLACES`, in memory), there is no gateway, and the core controls the fans
alone.

Start, in the background so the web UI answers at once (`startup` in `__main__.py`).
The checks of step 2 run beside steps 3 to 5, which never wait for them: they open
every drive and fan file, and an `open()` that hangs on a dying drive must never keep
the fans from being controlled. They run in a daemon thread of their own
(`in_daemon_thread`, so a hung one does not hold the exit either), as `checks_task`,
cancelled at the stop; `checks` in the status is empty until they end.

1. The BMC, if any: a Dell gets its fans back before anything may take them.
2. The startup checks (`checks.py`, `run_checks`): what the host or the container keeps
   the web UI from doing, each logged as a WARNING with what to do and shown as a banner
   (`checks` in the status; the page can hide one while it says the same, `localStorage`
   `checksHidden`): the core not root (`not_root`), `/config` not writable
   (`config_unsaved`: a temporary file of `CONFIG_ROOM`, 64 KB, is written and removed,
   since an empty one can often still be made on a full disk; `config_not_writable` when the
   temperature log is there too, because then the fans are at full speed), `/config` that the
   gateway can write too, on a file system without permissions (`config_open`,
   [security.md](security.md#the-trust-boundary)), no drive in `/dev/disk/by-id`
   (`no_drives`: its names are links that udev makes on the host, and a container has them
   only from the volume `/dev`, privileged or not), a drive of the settings that is here
   but does not open (`drive_not_readable`, an open with `O_NONBLOCK`, nothing read), a
   chosen PWM file not writable (`pwm_not_writable`) or that its driver only shows
   (`pwm_read_only`, [why](decisions.md#fan-control)), root without `CAP_SYS_RAWIO`,
   `CAP_SYS_ADMIN` or, with `LOAD_SENSOR_MODULES`, `CAP_SYS_MODULE`
   (`missing_capabilities`, from `CapEff` of `/proc/self/status`), a program not in
   `PATH` (`program_missing`), a `TZ` that is no time zone (`time_zone_unknown`: the
   system takes it for UTC). It changes nothing, and a check that breaks is logged, never
   raised. `/sys` read only is left to its own mode and banner, a drive that is gone to
   the `drive_missing` alert. They run once: a fix needs a restart anyway. Only `/config`
   is tried again (`watch_config`), every `CONFIG_CHECK_S` (10 min) and every
   `CONFIG_RETRY_S` (60 s) while it cannot be written: its disk can fill up at any time,
   and have room again without a restart. Before that, what older releases logged in
   `/config/templog` is deleted (`tidy`).
3. The sensor modules (`scan_sensor_modules`), unless `LOAD_SENSOR_MODULES=false`:
   `sensors-detect --auto` names the drivers of the chips, and the missing ones are loaded.
   On a Gigabyte motherboard it can block the second fan chip, so the driver `it87` is
   loaded first (`_found_by_it87`), and sensors-detect runs only when the driver finds no
   chip it knows. Whatever the maker, it does not run once such a second chip is in hwmon.
   `skipped` in the report says why it was not run. sensors-detect gives up at once when
   `/dev/i2c-0` is missing (`i2c-dev` cannot be loaded) and nothing tells of udev, so the
   image has the folder `/run/udev`. A failure never keeps the fans from being controlled.
   A scan always ends as `done`, at start and when the page asks for one again
   (`POST /api/sensors/scan`), so a later one is never refused as `busy`: a program that
   hangs is killed at `RUN_TIMEOUT` (300 s), and `detect_error` says why sensors-detect
   failed (it cannot run, hangs, or ends with an error, as when it gives up), or has an
   unexpected error. The page's scan answers 202 at once and runs in the background (longer
   than the gateway's `CORE_TIMEOUT_S`); the page follows `sensors.state` in the status and
   reads the hardware again when it is `done`. The same output names the chips of the board
   (`detected_chips`): the Super I/O chips with their address and the driver
   sensors-detect knows, and those newer than its table by their ID alone, but for a few
   that Linux knows (`_NEWER_CHIPS`, such as the Nuvoton NCT6799D).
   `without_driver` tells which of them no driver of this kernel reads, by what is in
   hwmon now: a chip whose driver is `to-be-written` when no hwmon device is at its
   address (`it87.2624` is 0xa40), an unknown ITE chip when no hwmon chip has the name of
   its ID (`it8688`), one of `_NEWER_CHIPS` when its driver has no device, an embedded
   controller of `_CONTROLLERS` (IT5570, IT5571, IT8528) while the host has no fan output.
   For these, but the controllers, the scan loads the driver that may know them
   (`_try_drivers`): `it87` for an ITE chip, the one of `_NEWER_CHIPS` for the others.
   Those that are left the scan logs once;
   `GET /api/hardware` gives them as `no_driver`, looked at again for every snapshot, for
   the note of the Fans tab.
4. `Supervisor.start`: hddfancontrol, hd-idle, the fan controller. The page answers since
   before step 3, so a save, a restart or manual control may have started them already:
   it stops what runs first. During a PWM test it starts nothing, the end of the test
   does. A start that fails is logged and tried again after `START_RETRY_S` (5 s),
   doubling up to `START_RETRY_MAX_S` (60 s), until it works; step 5 does not wait. A
   new try leaves alone what a save, Restart or manual control got to work meanwhile,
   and does nothing once the fans were given back at the stop. Later the supervisor also
   restarts by itself: when a chip is back, when the last page of manual control is
   closed, at the end of a PWM test. When such a restart fails, or that of a save, the
   look of every `PLACE_PERIOD` (60 s) starts everything again (`_up`, `recheck_fans`).
5. `Monitor.start`: recording, SMART, alerts.

Stop (one of `STOP_SIGNALS`: SIGTERM, SIGINT, SIGQUIT, or SIGHUP, which comes when the
terminal that it runs in is closed, unless nohup has it ignored):

1. `Supervisor.release_fans`: cancels a PWM test, ends manual control, gives every fan
   back (`fans.stop(final=True)`), and those that a killed run left too when the start,
   which does it, has not come yet; from then on nothing starts and changes answer `Busy`.
   An error of the test or of a watch is raised only after that, and a change under way,
   which may be waiting for a disk that does not answer, is given `RELEASE_WAIT_S` (5 s).
2. The BMC gets its fans back.
3. The gateway stops, then the daemons. The temporary folders of this run go (`Core.temporary`):
   those of the socket and of the temperature log.

## Read only

When `/sys` is mounted read only (a container that is not privileged), nothing starts:
the mode is `read_only`, temperatures and SMART still show, and manual control and the
PWM test are refused.
