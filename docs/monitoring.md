# History, SMART and alerts

What the web UI records, how it reads SMART data without waking drives, when it raises
and sends an alert, and how it helps you ask for support for new hardware. The setup, from
a user's point of view, is in the [README](../README.md#alerts).

## History

`monitor.py` records into `/config/history.db` (SQLite in WAL mode, `history.py`):

- every new temperature sample, once per sample, each drive under a stable
  `/dev/disk/by-id` name (`wwn-` first, never `sdX`, which can change at a reboot);
- the PWM value and RPM of every output every `RECORD_PERIOD` (30 s), but for those of a
  card on PCI that sleeps, such as a graphics card: a read could wake it up
  ([why](decisions.md#data)).

**Written together.** `History.record` keeps the samples in memory, and `flush` writes those
that wait in one transaction, every `history_write_s` seconds of the settings: 30 as a rule,
up to an hour (**Write history every** in the page, `HISTORY_WRITE_S`;
[why](decisions.md#data)). Whoever reads the samples has those that wait written first
(`_up_to_date`): the charts, the CSV, the summary, the wear of the fans and the purge never
see a history that is behind, and the page has it written every minute while it shows a chart
or the arrows of the overview. So does the stop; a power cut or a kill loses what waited. A
write that fails is tried again at the next look, with the samples taken meanwhile, up to
`WAITING_MAX` calls of `record`: two hours, then the oldest are lost. What is in the database
can be read all the same. Each write changes a page
of every series, however few samples it brings. On ext4, 8 drives and 6 fans come to 400 MB of
writes a day every 30 s, 69 MB every 5 minutes, 34 MB every 15 and 22 MB every hour. The
temperature log of hddfancontrol, which is written at every measure, is in memory
([Measuring](fan-control.md#measuring)); where it is in `/config`, 56 MB a day come on top with
8 drives and the usual 20 s.

The tables are `series(kind, name)` and `samples(series, ts, value)`. A query averages
into at most `HISTORY_MAX_POINTS` (600) buckets per series, so a chart of a year is as
light for the page as one of an hour. It reads one series at a time and goes from bucket
to bucket along the key (`_BUCKETS`), without a sort: a year of 8 drives and 6 fans, 21
million samples, takes about 1 s on a fast processor, and the recorder waits only for
the series being read. `GET /api/history.csv` averages into at most `CSV_MAX_POINTS`
(20,000) buckets and is sent while it is read, one series at a time (`read_series`), so
that it never takes more memory than one series. A day of 8 drives and 6 fans takes about
1.6 MB of disk: 50 MB with the default 30 days, 600 MB with a year.

Every hour `purge` drops samples older than `history_days` and empty series, and
`forget_smart` drops the SMART data of drives no longer monitored; while `settings.json`
is broken (the environment stands in) neither runs, and the log says so once. With months
to drop, because `history_days` was made shorter, `purge` takes a day of samples at a
time, and nobody waits for the end of it. In the first hour of the host nothing is deleted:
after a boot the date may be wrong until the network sets it (an empty battery on the
motherboard), and with one that is far ahead the whole history would be too old. A host that
is never on for an hour keeps its old samples, but it records few.

At the start a file that is no history (damaged, no database, or with other tables:
`_NOT_A_HISTORY`) is set aside as `history.db.corrupt-<time>`, and a new one is started, with
what can still be read of it.
One that only cannot be opened then stays where it is: its disk is full or read only, or
another program has it. The web UI starts without the history, and each use tries to open
it again (`History._db`). The notes on alerts and the starts of the runs before are read as
soon as they can be (`Alerts._recall`); until then what was taken note of shows again.

A part of the file may be damaged and the rest be fine: a block that the disk lost, a power cut.
One such page out of hundreds was enough for every chart that reaches it to fail, and for the
purge, so that the file grew for ever. Whoever comes upon it now (`_is_damage`: SQLite finds no
sense in a page, or the disk cannot read it, which is what ZFS and Btrfs say of a block with a
wrong checksum) has the database mended (`_mend`). The file is set aside as above, a new one
goes on at once with the small tables, among them the notes on the alerts, and the next `flush`
brings the samples, as far as they can be read (`_take_over`): past a damaged page it goes on a
little later, then twice as far each time. A damaged page costs a few hours of one series, or of
the two that it holds; one of the few pages that only lead to others costs the weeks that it
leads to, and the top one of these every sample ([how many](decisions.md#data)).
The samples of a year take a minute or so, more on a slow disk, during which the page says that
the history cannot be read; a stop in the middle is made up for by the next run (`ASIDE_KEY` in
`meta`). Not more than once a day (`MEND_PAUSE_S`), since each time leaves a copy, and not
without room for one: then the history stays as it is, with the error in the log.

While the web UI runs, a database that cannot be used (its disk does not answer or is
full, the file is damaged and cannot be mended) takes only the history away. The error is logged once,
until it works again. The alerts go by the temperature log, by the fans as they are read
at that moment and by the SMART data read last (`Monitor.smart`), and so does
`GET /metrics`; the page says that the history cannot be read. The drives are read at the
runs of `smart_schedule` all the same: a reading that cannot be saved stays in memory
until the next one (`_save_smart`), and the alerts and the page go by it.

The same database keeps the last SMART summary per drive, the notes on alerts and a
small `meta` table (last summary sent, fan wear baselines, fans seen turning, self-test times).

A `[temps]` line goes to the log when the temperatures change, and at least every
`TEMPS_HEARTBEAT` (10 min). The drives that are only monitored are in it with the
temperature of their last SMART reading, `?` without one, or `gone` when they are not on
the host any more. When the sample of the others is too old (`FRESH_SAMPLE_SECONDS`, 10 min) it
says since when they are not measured. hddfancontrol says the same at every measure, a line for each
extra sensor and one for the speed of its fan, which is only a command that does nothing
(`FAN_CMD_NOOP`): those stay out of the log (`_EVERY_MEASURE` of `supervisor.py`;
[why](decisions.md#page)).

`GET /metrics` gives the same values in the Prometheus text format, behind the login. The page
says when the temperatures were measured, and these lines cannot: a sample that the fans do not
trust any more (`FanController.blind`) is left out, or a dashboard would go on drawing it as the
temperature of now.

## SMART

`smart.py` runs `smartctl --json=o -a -l scttemp -n standby` on each monitored drive
(`monitor_drives`, which can differ from the drives that drive the fans) at the runs
of `smart_schedule` (every 6 hours by default), and on demand from the **Drives** tab.
One drive that fails keeps none of the others from being read. A reading that fails as a
whole (no thread for it, in a container at its limit) is tried again after a minute: its
next run may be a week away.

On demand, `POST /api/smart` answers 202 at once and the reading goes on in the
background (`Monitor.refresh_smart_soon`; a reading under way is not started twice).
The drives are read one after the other and each may take `SMARTCTL_TIMEOUT`
(120 s), longer than the gateway waits for the core (`CORE_TIMEOUT_S`, 120 s). The
status carries `smart_refreshing` (also during a scheduled reading), and the page keeps
the button off meanwhile. It asks for `GET /api/smart` again when `smart_readings`, the
count of the readings since the start, changes: that of one drive may begin and end
between two answers of the status.

A monitored drive without any SMART data, as one just added, is read within a minute
(`read_new_drives`), and not at the next run of the schedule: until then it was not even in
the **Drives** tab. Once only: one that sleeps, or does not answer, waits for its turn. With
an empty `smart_schedule` nothing is read but on demand, new drives included.

A drive that slept at a reading is read once it is awake, within a minute
(`read_woken_drives`, [why](decisions.md#data)). Nothing is asked of it meanwhile: the sectors
that it has read and written since the boot (`Hardware.sectors`, a counter of the kernel) tell
that it has been used, when they are `AWAKE_SECTORS` (64, 32 KiB) more than at that reading.

- A drive that is gone is not read: it keeps its last data (`Monitor.gone`). Its card says
  that it is not there, with no word on its risk, the summary leaves it out, and in
  `/metrics` its `smart_ok` is 0 with the status `missing`.
- `-n standby` never wakes a sleeping drive: it keeps its previous data, marked
  `asleep`, but not an error of the reading before, which is over when it answers that
  it sleeps. A SAS drive that was stopped, or a USB enclosure without ATA commands, is
  only "NOT READY" for smartctl, which says so in its text (`--json=o` adds it to the
  JSON) and says the same of one that cannot start any more. `sdparm -v --command=ready`
  tells which (`_not_ready`): "initializing command required" is a drive that was
  stopped, any other reason is an error, and the alert names it.
- `summarize` keeps what the page shows and the attribute table; warnings are codes
  translated by the page (`smart.warn.<code>`). An attribute counts for what smartctl says
  that it is (`_counted`, [why](decisions.md#data)): not when its name is of something else
  (`_OTHER_MEANING`), and with the number that smartctl prints, not the raw value, where
  some drives keep other numbers too.
- A SAS drive has no attributes. Its grown defects, the sectors that it has put aside since it
  left the factory, count as reallocated sectors; its uncorrected errors, of reads, writes and
  verifies together, as reported uncorrectable ones; the endurance indicator of an SSD as wear
  (`_scsi_counters`, [why](decisions.md#data)). So they have the same warnings, alerts, trend and
  failure rate. Only where smartctl names the transport of such a drive (`_SCSI_TRANSPORTS`, from
  its version 7.3): behind USB it is the enclosure that answers, and its zeros say nothing of the
  drive in it.
- `-l scttemp` gives the temperature limits the drive itself recommends, shown as a
  hint, never applied by itself (some drives report limits well under their
  datasheet).
- `drivedb.py` names the brand, product line, use and recording (CMR/SMR) from model
  numbers. Only unambiguous patterns go there, never temperature limits.

**Trend.** Each fresh reading (not asleep, not an error) keeps its counters
(`TREND_KEYS` of `smart.py`: reallocated, pending and uncorrectable sectors,
reallocation events, CRC errors, spin retries, NVMe media errors, wear, spare and
power-on hours) in the `smart_history` table of `history.db`, one reading per drive per
UTC day (the newest of the day wins). `history_days` does not purge it: a counter
growing over months is the point, and it costs a few rows a day. It goes with the
drive: `forget_smart` (neither monitored nor archived) and `forget_drive`. It is that of a
drive, and not of its name: with another serial number (`smart_serial:` in `meta`) it begins
again, since `/dev/sda`, which only the environment can name, may be another drive after a
boot, and the counters of two drives one after the other look like those of one that fails.
And it goes with the drive to another name of its own: with another stable name chosen in the
Settings tab, or the one that the guided setup gives to `/dev/sda`, `Monitor._take_over` finds
the data under the old name (among the by-id names of the drive; that of `/dev/sda` only if its
serial number is part of one of them) and `rename_smart` moves it, at the next look at the new
drives, and in any case before `forget_smart` deletes anything.
`GET /api/smart/history?device=` gives it to the **Trend** section of the card's
details, which draws the counters that were ever above 0 and the wear with the chart
of the History tab.

**Failure rate and the chance a drive still works** (`health.py`, `assess`, added to
each drive of `GET /api/smart` as `health`). Statistics of hundreds of thousands of
drives, not a forecast, and the Drives tab says so above the cards (`health.estimate`):

- **By age**, from Backblaze's Drive Stats of today's drives (the bathtub curve
  revisited with the 2025 fleet): `FLEET_AFR` (1.36 % a year) through most of a
  drive's life, rising from 8 years to 4.25 % at 10 years 3 months (`AGE_AFR`, linear
  in between). The start of the rise at 8 years is our reading of "a pretty even
  failure rate, then a steep spike"; past the last point the same slope goes on, never
  above `AGE_AFR_CAP` (10 %), since Backblaze has few drives that old.
- **By counter**: the raw count of reallocated sectors (5), spin retries (10), reported
  uncorrectable (187), reallocation events (196), pending (197) and offline
  uncorrectable (198) sectors, and CRC errors (199) is looked up in the annual failure
  rates Backblaze observed for drives with that count (the table as tabulated by the
  Scrutiny project, MIT License, rounded to four digits; a count past the last bucket
  takes the highest rate it passed). That table comes from an older fleet, whose clean
  drives failed at 2.5–5.5 % a year, so it is used only as a ratio: the rate at the
  count over the rate at 0 (`relative_risk`, at least 1). The drive takes its worst
  counter (counters move together, so they are not multiplied), and at least
  `GROWING_RATIO` (4) when a critical counter grew in the last `GROWTH_DAYS` (30) of
  the trend. A SAS drive goes by the same tables: the drives of Backblaze are SATA ones, but
  what is counted is the same.
- **The drive's rate** is the rate of its age times that ratio (`AFR_MAX` at most); a drive
  that does not say how fast it turns takes the rate of a young one. The page shows it as
  "1.4 % a year", like an average drive, or "13 % a year", 9.4× an average drive (`times`,
  the rate over `FLEET_AFR`).
- **An SSD has no rate** (`ssd` in the summary): both tables are of hard drives, and say nothing
  of one that puts blocks aside as it wears ([why](decisions.md#data)).
- **Colour**: seven bands from green to red (`band`, 0 to 6): the rate over
  `FLEET_AFR` moves up one band at each of `BAND_LIMITS` (1.5, 2.5, 4, 8, 16, 32). The
  card shows a scale of the seven with the drive's band lit, and each counter above 0
  takes the band of its own ratio, not always red. An SSD, NVMe or not, is in band 0, or
  `WARNING_BAND` (4) when it reports a warning; a drive SMART itself says
  is failing is in `FAILING_BAND` (6), "replace soon". `risk` (low for bands 0–2,
  medium 3–4, high 5–6) is kept in the answer for other readers.
- **Life**: a hard drive with its power-on hours gets the chance it still works in 1, 3
  and 5 years (`SURVIVAL_YEARS`), from the same rates rising with its age year by year
  (`survival`). SSD/NVMe: the years of wear left (`percentage_used`) at the pace of the
  drive's own hours, and of its trend when it covers `WEAR_PACE_DAYS` and moved; the two
  give the range. A SATA SSD gets no life (its wear is in vendor attributes).

**Self-tests.** Every minute the SMART loop starts the short or long tests that are due
(`selftest_short`, `selftest_long`, cron), with `smartctl -n standby -i -t short|long`
(without `-i` smartctl does not look whether a SAS drive is ready first), and keeps the
times in `meta` so a restart does not run them twice. They are kept in memory first
(`_note_runs`): one that cannot be saved (a full disk, no thread for it) stays there, or the
test would start again as soon as it was over, and `tidy` tries to save it every hour
(`_save_run`). A due test is tried for `SELFTEST_GRACE` (3 h): a sleeping drive, or one with
an answer that nobody expects, is tried again every minute while the others get their test,
and a web UI started late still runs it. No test starts on a drive whose long test began
less than a day ago (`LONG_TEST_GUARD`), since it would abort it.

A drive under test is not spun down: hd-idle sees no I/O of the test, and would stop the
drive after its idle time and so interrupt it. The monitor knows the drives under test
(`_under_test`): those whose test it started, those that any SMART reading finds with
`testing` (a test started by TrueNAS), and those whose long test began within
`LONG_TEST_GUARD` when it begins to monitor them: after a start of the web UI, and after a
drive was taken out of the settings and put back (`_recall_selftests`). They count until a
reading says otherwise. It reads each of them again every `SELFTEST_POLL` (5 min) until the
test is over (`follow_selftests`); that last reading has the result (`_selftest`, from the log
of an ATA, NVMe or SAS drive), so the page shows it at once. A reading that fails says
nothing, for up to `LONG_TEST_GUARD`. A test that still runs after `SELFTEST_MAX` (3 days)
does not count any more: some old drives say forever that one is running.
`Supervisor.keep_awake` takes the list and starts hd-idle again without those drives, and
nothing else.

**Drives that are gone.** A monitored drive no longer in `/dev` shows on its card as gone
(`GET /api/smart` marks it `missing`, by the same rule as the `drive_missing` alert:
without any drive listed, `/dev` is not readable and says nothing). The card offers:

- **Archive** (`POST /api/drives/archive`): the drive leaves `monitor_drives` (no
  SMART read, no self-test, no alert) and is marked in the `archived` table of
  `history.db`. Its last SMART data and its history are kept: the hourly `tidy` keeps
  the SMART data of every drive monitored or archived. The **Archived drives** section
  of the tab lists them (`GET /api/drives/archived`, with `present` when the drive is
  back) and can monitor one again (`POST /api/drives/restore`, checked by `from_dict`).
  A drive the settings monitor again (Settings → Save, or a reset to the environment)
  loses its mark too (`_unarchive_monitored`), so it is never monitored and archived
  at once; restoring one that is monitored already only takes the mark off.
- **Delete** (`POST /api/drives/delete`, the button asks twice), for a gone monitored
  drive or an archived one: everything it left goes, its SMART data, its series under
  every name it had, the notes on its alerts, its self-test times, its labels and its
  bay.

A drive that drives the fans (under any of its names) is refused (`drive_controlled`):
it leaves fan control in the settings first. A drive still on the host is refused too
(`drive_present`), and so is any drive while `/dev` lists none (`dev_unreadable`: `/dev`
is not readable, and every drive would look gone). Changing `monitor_drives` this way saves the
settings and restarts nothing (`Supervisor.set_monitor_drives`): only the monitor reads it. These
requests and those that save, import or reset the settings wait for each other (`_one_at_a_time`
of `web.py`, [why](decisions.md#data)): each begins with what the one before left. While
`settings.json` is broken it is refused (409 `settings_broken`): the settings in force are then
the environment's, and saving them would overwrite the file.

The history keeps a drive under one of its by-id names (`wwn-` first), maybe not the one
of the settings, and once the drive is gone `/dev` no longer says which they were: the
hourly `tidy` keeps the names of each monitored drive that is here in `meta`
(`drive_ids:<path>`, `Monitor.remember_ids`), and deleting uses them.

## Alerts

`Monitor.conditions()` returns what is wrong now as `{key: (kind, params)}`.
`Alerts.update` compares it with what was wrong before: each start and end is logged
(`[alerts]`) and sent. A change of kind is a new start: a drive with a SMART warning that
now fails is sent as failing, and shows even if the warning was taken note of.

| Kind | When |
| --- | --- |
| `drive_hot` | A drive at its maximum, or at the 65/80 °C ceiling; it ends 2 °C lower. A null reading keeps the last one for `NULL_HOLD_INTERVALS` intervals (`DriveTemps`, as for the fans), so a failed probe does not end it. Nor does a new start of hddfancontrol (settings saved, a restart, a PWM test), which hides the samples so far, or a host that slept or whose clock was set, whose last sample looks old: the alert waits for the next sample, until the last one is `FRESH_SAMPLE_SECONDS` (600 s) and `FRESH_SAMPLE_INTERVALS` (3) intervals old |
| `fan_stalled` | 0 RPM for `FAN_STALL_SECONDS` (120 s) at a speed where the fan surely turns (halfway between stop and start), for a chosen fan seen turning before: without a speed sensor a fan always reads 0 RPM. The fans seen turning are kept in `meta` (`SPUN_KEY`), by chip and output, so a fan that stopped while the web UI was off is reported after the start. A fan taken out of the settings is forgotten. A path that is another chip's now (`_reading`) says nothing about the chosen fan |
| `fan_wear` | At the same PWM, the RPM of a chosen fan over the last week dropped by `WEAR_DROP` (15 %) from its baseline (the first week of its history, taken once that history is two weeks old (`WEAR_BASELINE_AGE`) and then kept, so a slow drop over months still shows); checked daily. The history is kept by path: `_fan_since` keeps in `meta` the chip found at each one (`fan_at_<path>`), and another chip there (two swapped their hwmon numbers at a boot) starts a new baseline. With `history_days` under 14 the purge never lets a history get that old, so the check never starts: the settings page says so under the field |
| `smart_failing`, `smart_warning`, `smart_error` | The SMART verdict, worrying attributes, or SMART that cannot be read |
| `drive_missing` | A monitored drive gone from `/dev` |
| `fan_drive_missing` | The same for a drive that the fans follow, monitored or not: they are at full speed ([fan control](fan-control.md#a-drive-that-is-gone)), and it has to be taken out of their drives before it can be archived. Not with `/sys` read only, where nobody drives them |
| `fan_drive_left_out` | The same with `LEAVE_OUT_DEAD_DRIVES`: the fans go on with the other drives. Also of a drive that is there and does not answer any more, which nobody can tell without that option ([fan control](fan-control.md#a-drive-that-is-gone)) |
| `drive_no_temp` | A drive that the fans follow has said 0 °C at every reading since the start, for `ZERO_SECONDS` (120 s) or more: its controller hides its temperature, as for the volume of a RAID card or in some USB enclosures, or it has no sensor. The fans take it for cold, however hot it gets ([why it is only told](decisions.md#data)). A drive that has said anything else once has a sensor, and is never named; a null says nothing. Not urgent: it has been so since the drive was chosen |
| `fans_missing` | The chip of a chosen fan is gone (often a kernel update) |
| `sensors_missing` | An extra temperature sensor of the settings is not on the host, or gives no temperature that can be read (`missing_hwmons`): it is not measured, and while it has a range the fans run at full speed. Not urgent: nothing is left without cooling |
| `fan_unwritable` | The PWM file of a chosen fan could not be written for `FAN_WRITE_SECONDS` (120 s), with no write that worked: the driver refuses it. A chip that went away, or changed its hwmon number, fails too, but the supervisor looks for it within a minute (`recheck_fans`): the fan is then followed, or reported by `fans_missing`. The time is counted between failed writes (`unwritable` in the status of the fan controller), so one failed write never raises it |
| `safety` | A safety rule of the fan controller holds the fans at full speed, or the control loop failed |

Nothing is called missing in the first `LATE_SECONDS` (2 min) after a start (`drive_missing`,
`fan_drive_missing`, `fan_drive_left_out`, `fans_missing`, `sensors_missing`): at a boot it may
only be late, and the supervisor finds it at one of its looks
([why](decisions.md#data)).

**Taking note.** A user can take note of an alert (`Alerts.ack`). The note stores the
alert's parameters without the ones that move all the time (temperature, percent),
and SMART parameters carry the error counts: an alert taken note of shows again when it
gets worse. The name of a drive known by its by-id path is left out too: it can hold the
kernel name (`sda`), which can change at every boot. The hot alert is kept under the
by-id path for the same reason, so a note never passes to another drive that took the
letter. A note ends with its alert. After a restart the notes wait `NOTE_GRACE_S`
(600 s, but for those that the host sleeps) for their alert to come back, because the
first look does not know yet of a hot drive (there is no sample) or of fan wear (checked
just after); an alert that does not come back in that time is over, and so is its note.

## Notifications

`notify.send` POSTs to `notify_url` in the ntfy, Gotify or plain JSON format, with 10 s
to connect and 10 s for the answer (`NOTIFY_TIMEOUT`), and no redirects followed. Texts
are the `alert.<kind>` keys of the page's translations, in `notify_language`. The log
names the server by host and port only (`_where`): the user, password, path and query of
the address (a Gotify token, an ntfy topic) never reach it, nor an error's copy of the
address (`_without_query`).

A message never goes to the NAS itself or the cloud's metadata service: `forbidden_ip`
refuses loopback, link-local (`169.254.0.0/16`, `fe80::/10`), unspecified
(`0.0.0.0/8`, `::`) and multicast addresses, and IPv4 addresses mapped on them.
`settings.from_dict` refuses such a host written as an IP (or `localhost`) at once
(`notify_address_forbidden`). At each send, a literal is checked again, and a name is
resolved by `_GuardedResolver`, the resolver of the connection itself, which drops the
forbidden addresses: the check and the connection use the same DNS answer, so DNS
rebinding cannot slip past it. A send refused this way raises `NotifyError` with the
code `NOTIFY_FORBIDDEN`, and `POST /api/notify/test` answers 400 with it. Private
networks (`10/8`, `192.168/16`, `fc00::/7`…) stay allowed.

- `Alerts` queues the messages (at most `QUEUE_SIZE`, 100) for one sender task, so the
  monitor never waits for the notification server. A failed message is logged, never
  raised, and so is a test message that fails (`Alerts.test`): the page points to its Logs
  tab. The reason is short there, without the address; a certificate that is not trusted, as
  that of a server of the LAN often is, is told from a wrong address.
- **New tries** ([why](decisions.md#data)): a message that did not leave, or that the server
  cannot take now (`NotifyError.again`: no connection, HTTP 408, 425, 429, 502 or 503, and
  what Cloudflare says when the server behind it is not there: `_LATER`), is tried again
  after `RETRY_S` (15 s), then after twice as long each time up to `RETRY_MAX_S` (30 min),
  until it is `GIVE_UP_S` (a day) old. The others wait behind it, in order. The next
  message, or a change of the address, is a reason to try at once, and puts off none of
  those tries; each one takes the address in force.
  One that is delivered more than `LATE_S` (5 min) after it was written begins with that day
  and time; one that is not urgent waits for the end of the quiet hours if they have begun
  meanwhile. No reminders are sent meanwhile: those of a day would arrive together.
- **One that may have arrived** is not sent again: the server took it, and gave no answer
  within `NOTIFY_TIMEOUT`, or one that does not tell (HTTP 500 or 504, no HTTP at all). When
  the server closes the connection without an answer (`NotifyError.unsure`), the message is
  sent `UNSURE_TRIES` times (3) at most.
- **Long messages** go out in parts of `MESSAGE_BYTES` (4000 bytes) at most, cut between two
  lines (`parts`). ntfy takes 4096 bytes in a message: a longer one arrives as a file, or is
  refused (HTTP 400) by a server of one's own that takes no files, as it does unless told
  otherwise. The messages held in a night, or a summary of many drives, can be longer, above
  all in the languages whose letters take two or three bytes.
- **Reminders:** an alert that is still active is sent again every `notify_repeat_h` hours, unless
  someone took note of it. The hours, like the age of a message, are those of a clock that nobody
  sets and that goes on while the host sleeps (`since_boot`).
- **Restart:** the alerts that are on are sent again at a start, because the list of
  alerts is not kept, only the notes are. One taken note of, and no worse, is sent again
  only when its kind is urgent (the kinds below).
- **Quiet hours** (`notify_quiet`, local time): only the urgent kinds (`drive_hot`,
  `safety`, `smart_failing`, `fans_missing`, `fan_unwritable`, `drive_missing`,
  `fan_drive_missing`, `fan_drive_left_out`) go out;
  the rest is held and sent as one message when the quiet hours end.
- **Summary** (`notify_summary`): the drives and fans in one message. The time of the
  last one is kept in `meta`, and in memory while it cannot be saved, like those of the
  self-tests; it is never sent at the very first look. It counts the
  alerts started in its period from the starts kept in `meta` (`RAISED_KEEP_S`, 32
  days), at most the newest `RAISED_MAX` (1000): an alert that comes and goes would
  otherwise grow that list, rewritten at every start, by over a megabyte a month.

## Schedules

Every schedule (`smart_schedule`, `selftest_short`, `selftest_long`, `notify_summary`,
`notify_quiet`) is a five-field cron expression in local time, empty for never.
`cron.py` parses them without a dependency (Alpine packages no `croniter`), raising
errors with a code and parameters like the other settings. `GET /api/cron?expr=` gives
the next runs as the server's clock sees them, for the preview under each field; the
**Compose** button of each field builds the expression from a small form.

What ran last is kept in `history.db`, as a time of the host's clock. One saved more than
`AHEAD_MAX_S` (a day) ahead is not trusted: the host started with a wrong date, which was
set since, and nothing would run again before that date. Within a day it is, so that a
clock an hour or two ahead (local time taken for UTC) starts no self-test twice, nor a
short one over a long one.

In a container the local time is that of `TZ`, UTC without it. The image carries
`tzdata` for this: without it a zone such as `Europe/Rome` is silently UTC (so it was
until 0.14.3). `build.yml` starts the image with a `TZ` and reads the zone back from
`/api/cron`. A `TZ` that is no time zone is UTC as well, for every program: `Europe/rome`,
or `CEST`, which even shows its own name. The startup check `time_zone_unknown` names it in
the log and in a banner.

## The simulated host

`tests/alert_simulation.py` puts the monitor, the alerts and the history on the simulated host
of the fan control ([how it works](fan-control.md#the-simulated-host)), built as `__main__`
does, with drives that answer SMART and a server for the messages. More happens there: drives
count errors, fail, are replaced or answer something that the code does not expect, self-tests
run, fans get stuck, an output takes no value any more, the server is down for a while,
refuses the messages or takes them without a word, and somebody takes note of an alert. Some
lives go over a change of the hour.

The rules of the fan control hold there too. Those of the alerts (`ALERT_RULES`) are checked in
the same way, from what the simulation knows of its host:

- What is wrong has its alert within minutes, and what is over has none: a hot drive, one
  that is gone, a fan that stands still or that cannot be written, what SMART says, full speed
  for safety, a chip or a sensor that is missing.
- The drives are read, tested and summed up at the runs of their schedules, once each, and a
  drive under a self-test is not spun down.
- Every message arrives: at once, after the quiet hours, or soon after the server is back. It
  arrives once, or at most `UNSURE_TRIES` times when the answer is lost, and an alert that lasts
  is told again.
- What was taken note of stays so while its alert lasts, over every restart.
- The temperatures get to the history, and no job of the monitor fails for a reason that the
  simulation did not make.

Fan wear and the drives that only say 0 °C are not in it.

The tests live the same six half days at every run, and for each rule one more with a mistake
put in the code (`BREAKS`). After a change to the alerts, the monitor or the history, look
further with new seeds:

```bash
python -m tests.alert_simulation 1000-1200    # some minutes, on every processor
```

`tests/stop_simulation.py` stops the same web UI over and over, each time one turn of the event
loop later (`TURNS`), counted from the moment when a look of the monitor and a round of its SMART
loop begin. From the stop on all goes well, or no thread can be started, or the disk of `/config`
does not answer. Why: a stop comes in at an await, every step of the monitor has one, and at a
random time hardly any is under way. A loop that went on after its stop
([decisions.md](decisions.md#fan-control)) showed there in one life of some thousand; here it does
in every one.

## Hardware support request

Support for hardware we do not own (a fan chip, a server whose fans belong to its BMC)
can only be built from what its owner sends. The issue form
[`hardware_support.yml`](../.github/ISSUE_TEMPLATE/hardware_support.yml) walks them
through it: what is missing and the machine, one shell block to paste, `ipmitool` for
servers (in a throw-away privileged `alpine` container on TrueNAS SCALE and other
systems where nothing is installed, or from a live Linux), `smartctl` for drives
without a temperature.

The web UI fills the same form in by itself (**Fans → Hardware not supported?**, and a
button in the "No PWM output" banner):

- `Hardware.report()` prints the lines of the form's shell block: board and BIOS names
  (only the DMI fields named in `_REPORT_DMI`, never a `*_serial` or `product_uuid`),
  the kernel, every hwmon chip with its `pwm`, `fan` and `temp` files, the usual sensor
  modules, the drives (name, bus, model) and whether `/dev/ipmi0` is there.
- `GET /api/support` puts before them the codes of what is wrong at that moment
  (`== problems now`, `_codes_now`: the checks of the start, the alerts and what the
  banners say, each explained in [errors.md](errors.md)) and the chips of the last sensor
  scan (`== sensors-detect`: every Super I/O chip with its address and the driver that
  sensors-detect or `_NEWER_CHIPS` names, the unknown ones by their ID, or why there are
  none), which the shell block of the form does not have. They come first because a long
  link is cut from the end of the host part. It adds the system (Docker image or bare
  metal, version, kernel) and the last `SUPPORT_LOG_LINES` (30) log lines of
  `SUPPORT_SOURCES` (sensors, hddfancontrol, fan-control, webui; never the gateway's or
  the audit's, which name users and addresses, nor what is said of a certificate, whose
  path often has the name of the host). Addresses are masked anyway (`mask_addresses`),
  and so are the `/dev/disk/by-id` names of the drives, which hold their serial numbers
  (the `hddfancontrol` command line, the own limits of the fan control): each becomes its
  kernel name (`sda`), or `<drive>` when it is not on the host (`mask_drives`).
- EXPERIMENTAL ([bmc.md](bmc.md)): with a BMC, `Bmc.report()` fills the form's
  `ipmitool` field (`bmc`): the BMC and its firmware, the server's product name (never
  a serial number), the model in use and the one found, `bmc.json`, who drives the
  fans now and why, and every sensor with its status and limit. It is not masked: it
  holds no address, and an iDRAC firmware (`2.83.83.83`) would look like one.
- The page shows it all first. **Open on GitHub** opens the form with its `system`,
  `host`, `bmc` and `logs` fields filled in by their ids; past `SUPPORT_MAX_URL` (7500
  characters) the link drops the oldest log lines, then the end of the host part, then
  the last BMC sensors, and the page says so. **Copy** copies the whole report.

Nothing leaves the host until the user opens the link.
