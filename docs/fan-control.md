# Fan control

How the temperatures are measured, how the fan speeds are chosen and which safety
rules always hold. The modes as a user sees them are in the
[README](../README.md#fan-control-modes); the reasons are in
[decisions.md](decisions.md).

## Measuring

hddfancontrol does the measuring and only that. The web UI starts it as

```
hddfancontrol -v INFO daemon --drives … --fan-cmd /bin/true --interval 20s
              --temp-log /tmp/hddfancontrol-temps-…/temps.jsonl --temp-log-max-files 1 …
```

`--fan-cmd /bin/true` keeps it away from the fans; it still probes the drives the way
it always has, without waking a sleeping drive, and writes one JSON line per interval
to the temperature log. It runs whenever drives are chosen, even with no fan chosen yet
or with the chip of every fan missing: the alerts and the history need the
temperatures, and a fan that comes back finds them.

The log is in memory, so that the control of the fans needs no disk
([why](decisions.md#data)). `storage.memory_dir` makes a new folder for each run of the core,
open to root only, in the first of these places that is a tmpfs with 1 MB free
(`MEMORY_ROOM`), as the kernel says and not the name: the runtime directory of the systemd
service, the usual folder for temporary files, `/dev/shm`, `/run`. It goes at the stop. Once
the log has 256 KB (`TEMP_LOG_ROOM`, about three hours with 8 drives) the core empties it,
after it has read the last line (`TempLog._empty`): hddfancontrol, which only appends, goes on
at its beginning. The logs that releases up to 0.18.0 left in `/config/templog` are deleted
after the checks of the start (`forget_logs`). Where there is no such place in memory, the log
is still in that folder.

At the first sample of a day hddfancontrol compresses its log (`temps_00000001.jsonl.gz`) and
begins another. It keeps that one alone (`TEMP_LOG_KEPT`, [why](decisions.md#data)); in
`/config`, the ones that releases up to 0.16.0 left are deleted at the next start
(`drop_old_logs`). When it cannot write its log (it is in `/config`, which is full or read
only) it ends, and is started again until it can; the folder of the log, when it could not be
made, is made by the look of every `PLACE_PERIOD` (`_temp_log`, `recheck_fans`).

`templog.py` reads only the last line of that log, and only when its size or mtime
changed; it keeps the last sample when the log is emptied or begins again. It reads in a
thread of its own, which nobody waits for longer than `READ_PATIENCE_S` (1 s): when the log is
on a disk that does not answer, the sample is the one read before, and gets old. A line with a
temperature that is no finite number (`NaN`, an infinity) is no sample at all (`parse_line`):
`NaN` would pass every comparison with a maximum, so the line ends in the stale failsafe
rather than in a drive left out. In a line hddfancontrol writes every drive first, then every
extra hwmon input; an interface name such as `ata` gives one entry per drive, so the drives are
every measure but the last ones, as many as the sensors hddfancontrol was started with
(`Supervisor.sensors`: those of the settings, without the ones that are not on the
host, see [Extra sensors](#extra-sensors)). `split_sample` is the only place that
tells the two apart, and it counts the measures of the line, not their names: a sensor
listed twice has one name (`parse_line` then keeps the `measures`), and a drive would
be taken for the second.

Since that split depends on the settings a line was written with, the samples of an
earlier run are never read with new ones: before each start of hddfancontrol the
supervisor calls `TempLog.fence`, and `latest()` gives nothing until another sample
comes. Fan control treats that as waiting (full speed), and the alerts, the `[temps]`
line, `/metrics` and the page see no sample either. Without the fence, dropping an
extra sensor made the processor a drive (full speed, a false "drive hot" alert), and
adding one made the last drive a sensor for up to an interval. The fence is a place in
the file, never a time: hddfancontrol only appends to it (at the first sample of a day it
compresses the file and starts another; when the core empties it, the fence goes back to its
beginning), while by a clock that was set back, or is behind after a boot, every new sample is
older than the last one of the run before.

The count changes at the fence, not when the settings do. New settings are in force
while hddfancontrol is still being stopped, and its last sample is readable until the
fence: `Supervisor.sensors` is what hddfancontrol was last started with
(`_start_measuring` sets it right after the fence), so that sample is counted as its
own run wrote it. For the same reason whoever counts a sample (the alerts, the
`[temps]` line, the status, `/metrics`) asks for the count first and reads the sample
after: a restart between the two then leaves no sample, never an old one counted with
the sensors of the new run.

hddfancontrol writes `null` for a sleeping drive and for a probe that failed alike (it
accepts 4 failed probes in a row, common during a scrub, and exits at the 5th). So
`DriveTemps` keeps the last temperature of a drive that turns `null` for
`NULL_HOLD_INTERVALS` (5) intervals: a failed probe of a hot drive never lets its fans
slow down, and a drive that really sleeps drops out afterwards. It also averages the
last `average` samples of each drive (the `--average` of hddfancontrol has no effect,
since hddfancontrol drives no fan).

When hddfancontrol stops (it crashed, or it is being restarted), the `on_exit` hook of
its `Daemon` tells the fan controller (`measuring_lost`): full speed until another
sample arrives. In manual control too: `_manual_step` takes it as stale temperatures
(`safety_reason` "stale"), so every fan goes to full speed at once instead of after the
stale limit, and stays there until manual control ends, like any safety of manual
control.

### A drive that is gone

hddfancontrol (2.1.2, `setup_drives` in its `main.rs`) does not start when one of its
drives is not there, and ends when one has not answered five probes in a row. So a drive
whose path leads nowhere (`Supervisor._away`: unplugged, dead, or dropped by its controller)
is listed in `missing_drives` and left out of the command line (`_measured`), and the others
are measured, with their ceiling, their alerts and their history. Meanwhile curve and auto
run every fan at full speed (`start_control(drive_lost=True)`): one that was dropped may go
on turning, and nobody knows how hot it gets ([why](decisions.md#fan-control)). The look of
every `PLACE_PERIOD` finds both, a drive that went and one that is back (`_astray`), and
starts again: left to itself hddfancontrol says that one is gone five intervals later, hours
with a long one. The settings keep the drive, and the alert `fan_drive_missing` says to take
it out if it is gone for good. With every drive gone hddfancontrol gets them all: it needs
one, and ends until one is there. A drive given by the name of an interface (`ata`) is not
looked for: hddfancontrol takes those that are there.

One that is back before a look finds it gone can have another kernel name: fallen off its cable
for a moment, it is `sdh` and no longer `sdc` when something, such as a pool, still has the old
one open. hddfancontrol and hd-idle look at the names that they are given only when they start.
So the look also compares the disk that each drive is with the one that it was at that start
(`Supervisor._relettered`: its kernel name, and the number that Linux gives each disk that comes,
`diskseq`), and starts both again when the drive is elsewhere ([why](decisions.md#fan-control)).

A dead drive that is still in `/dev` is not left out. hddfancontrol ends with it, and at each
new start too, so no drive is measured, every fan is at full speed and the alert is `safety`.
Its last words in the log name the drive as a rule (`Unable to get drive "/dev/sdb" model
name`), and so does the alert `smart_error` after the next SMART reading, if it is monitored.
Tried with 2.1.2 and a drive of `scsi_debug` set offline.

Or it hangs with the drive, in the kernel, where no signal reaches it. Whoever stops it (a save
without that drive, **Restart**) waits `STOP_TIMEOUT` (15 s), kills it and goes on after
`KILL_WAIT_S` (5 s) more, with a line in the log (`aio.killed`): it runs no code of its own any
more, and dies when its I/O returns ([why](decisions.md#fan-control)).

**With `LEAVE_OUT_DEAD_DRIVES=true`** (off by default, [why](decisions.md#fan-control)) the fans
go on without a drive that is gone, and one that is there and does not answer is left out in the
same way. A fan that follows none of the drives that are left stays at full speed
(`start_control(unguided=…)`), and so does every fan when none is left (`Supervisor._goes_on`).
The alert is `fan_drive_left_out`, as urgent as the other.

`_watch_answers` looks for a drive that does not answer when hddfancontrol ended by itself
twice, or when there was no fresh temperature at `BLIND_LOOKS` (3) looks of `PLACE_PERIOD` in a
row (`FanController.blind`): a drive may make it hang, too. The program does not say in a sure way
which drive it was, so each one is asked alone (`answers.ask`): hddfancontrol is started with
that drive only and an interval of 1 s, and what it does tells. It measures the drive, or finds
it asleep: that one answers. It has said nothing after `ANSWER_LIMIT_S` (60 s): that one does not.
When it ends, something else may have ended it: the drives with which it did are asked again, and
once more as long as another one of them answers, since what was wrong may have been over only
just before that one was asked. Or it may have begun only then: so one of those that answered is
asked again at the same time. Those with which it still ends do not answer, if that one does. A
drive is left out only if another one answers. When all of them do, or none, something else is
wrong, such as the program or an extra sensor: the log says so, none is left out, and the drives
are asked again after `ASK_AGAIN_S` (10 min) if it goes on.

Once hddfancontrol has ended it takes one or two minutes until the fans follow the others. With a
drive that makes it hang it takes about five from the last temperature. They are at full speed
meanwhile, as ever. A drive that was left out is asked again after 10 minutes, then after twice
as long each time, up to an hour (`ASK_AGAIN_MAX_S`), and measured again once it answers. It is
tried at once when it was unplugged and is back, or taken out of the settings and put back, and
after **Restart**. A drive given by the name of an interface (`ata`) cannot be left out.

## Writing the PWM files

`fancontrol.PwmWriter` is the only code that writes a PWM file.

- The first time it writes an output, it saves the output's `pwmN_enable` and value, in
  memory and in `/config/pwm-state.json` together with the boot id and the chip of the
  output. A run after a SIGKILL of the same boot then takes the chip's real state from
  the file, not its own leftovers ("manual, 255"). Only entries that are PWM outputs
  (`is_pwm_path`) with a mode and a value of 0 to 255 are read back; the rest is logged
  and ignored, and `_give_back` checks the path again. At start, before anything is
  taken, `restore_leftovers` gives every output of that file back its mode (logged): one
  this run no longer drives (a fan taken out of the settings, one moved by a slider in
  manual control) would otherwise stay in manual mode at the killed run's last value
  until a reboot. The outputs this run drives are taken again right after. The start
  comes after the first sensor scan, which can take minutes: a run that is stopped before
  it gives them back at its stop (`release_fans`), since nobody would drive them any more.
  With `RESTORE_FAN_SETTINGS=false` an output at full speed then stays there: the stop of
  the run before may have left it so.
- It sets `pwmN_enable` to 1 (manual), then the value. It writes only paths that pass
  `is_pwm_path` (`/sys/class/hwmon/hwmonN/pwmN`, and `…/hwmonN/device/pwmN` of an
  [old driver](decisions.md#fan-control)) and that are there: nothing is saved
  for an output that is not. An output that is always in manual mode, whose `pwmN_enable`
  says 1 and can only be read (`pwm5` and `pwm6` of `dme1737`), gets the value alone.
- An output is one of a chip, not a path. The hwmon numbers can change while the web UI
  runs: a module loaded again, a USB fan controller plugged in again. So every write
  first checks that the path is still on the chip the output was taken on
  (`Hardware.locate`), and the first one that it is on the chip of the settings
  (`Pwm.chip`). When it is not, nothing is written there, full speed included, since the
  output may be another chip's; the write counts as failed, and the supervisor looks for
  the chip at its next look, within `PLACE_PERIOD` (60 s). That look also checks where the
  chips are (`_chip_moved`), since the next write may be far off: with a long interval, or
  in manual control, where it may be the one for a hot drive. Full speed for safety follows
  the chip at once (`place`): in manual control nothing else looks for an output that is
  not in the settings. When two chips have changed places, one path can stand for two
  outputs, the one that was taken there (`taken_on`) and the fan that the settings have
  there: both get full speed.
- The saved mode is given back by chip as well (`_where`): wherever the output is by then,
  and never to the chip that has its old path. When the chip is gone at that moment, or
  refuses every write, the output is owed its mode (`PwmWriter.owed`): nobody drives it
  any more, and it comes back with its chip in manual mode, at its last value, which can
  be 0. `restore_owed` tries again at every stop of the control and at every look of the
  supervisor (`recheck_fans`, which runs every `PLACE_PERIOD` while something is owed).
  When another chip is taken at its old path meanwhile, its state waits under a hwmon
  number that nothing has (`_recall`).
- A write that fails (the driver answers an error) leaves the other fans alone and is
  tried again at every step. `pwmN_enable` is then written again too (the state saved
  first is kept): a chip that took its output back, such as one whose module was loaded
  again, may refuse every value until it is in manual mode. The failure is logged once,
  until the error changes or a write works; `FanController` keeps how long it has
  lasted, over a save or a restart too, and after 120 s the alert `fan_unwritable` is
  raised ([monitoring](monitoring.md#alerts)).
- A chip on an I2C bus, such as the SMBus of the board, shares it, above all with the BMC of a
  server. What is asked of it just while something else has the bus is lost, and works a moment
  later: some drivers answer an error (nct7904), and many say nothing (w83795, dme1737, lm85).
  So a write that fails for a reason that can pass is tried again at once, whatever the chip
  (`_put`: `TRIES`, 3, with `PAUSE_S`, 0.02 s, between them). On such a bus (`on_i2c`) a value is
  also written `BUS_WRITES` (2) times, and all the `TRIES` what no next step writes again: the
  mode, and what is given back at the end. The mode and the value of an output before it was
  taken are asked again too when they cannot be read (`_ask`), and so is an extra sensor
  (`Hardware.measurable`) ([why](decisions.md#fan-control)).
- Before every value it reads `pwmN_enable`. An output that is not in manual mode any
  more was taken back by its chip (its module was loaded again) or by another program
  (fancontrol gives the fans back when it stops). Many drivers then take a value without
  an error and ignore it, full speed included; others, such as nct6775, refuse it. So the
  mode is written again first, at every step if needed, and the log says it once
  ([why](decisions.md#fan-control)). Mode 0 is another thing: full speed without control,
  and also what nct6775 and some it87 chips answer for an output in manual mode at full
  speed. Next to a value of `PWM_FULL` (254, all that is left of 255 on the it87 chips that
  keep 7 bits of it) or more, the output is still ours; before a lower one the mode is
  written again, in case.
- `restore()` gives every output its mode back. An output that was already in manual
  mode gets 255: its old value may be one a killed run left, and full speed is the safe
  one. So does an output whose `pwmN_enable` exists but cannot be read: its mode is
  unknown, and its old value alone would leave it in manual mode at the speed of that
  moment. And so does one whose chip refuses the old mode: nobody would drive it at its
  last value. adt7475 refuses the automatic one when its module was loaded again with the
  output in manual mode, w83795 does in every kernel built without its experimental fan
  control (`SENSORS_W83795_FANCTRL`), and adt7462 always: there the fan stays at full speed
  until the next start of the web UI, or of the host. But a mode that can only ever be written (no read bit in its
  permissions) is that of `dell_smm`, on some Dell laptops: 2 gives the fans back to the
  BIOS, as the documentation of the driver says.
- At the final stop with `RESTORE_FAN_SETTINGS=false`, the fans stay at full speed
  instead. Every other stop (apply, a mode change) always restores; otherwise the next
  run would save "manual, 255" as the chip's own state and the fans would never go back
  to the chip.

A fan speed (0–1) becomes a PWM value like in hddfancontrol: from the stop value to 255,
and at least the start value for a fan that stands still (`speed_to_pwm`).

## Modes

Every `interval` seconds, `FanController._control_step` works out a speed per fan.

**Fan groups.** Each fan follows the drives of its group (`Pwm.drives`), or every
drive when its group is empty. A drive outside every group belongs to every fan.

**Limits.** Each drive has the common minimum, target and maximum, or its own
(`Settings.limits_of`).

### Curve

For each drive, `curve_speed`: the minimum speed up to the minimum temperature, full
speed from the maximum, a straight line in between. A fan takes the highest speed its
drives ask. Two margins keep it calm:

- a drive asks for less only once it is `CURVE_COOLDOWN` (2 °C) cooler than the
  temperature it last asked for; warming counts at once;
- a fan slows down by at most `MAX_DECREASE_PER_STEP` (10 %) per step, and speeds up
  without a limit.

### Auto

One PI controller per fan, on the largest error among its drives (temperature minus
target). `KP` 0.08 adds 8 % of speed per °C above the target; `KI` 0.0015 adds about
9 % a minute for each °C that stays above it. Drive temperatures move over minutes, so
these gains stay calm. While the speed is at a limit the controller does not add up the
error any further: after hours of cool drives the fan speeds up as soon as they warm.
Slowing down is limited to 10 % per step, speeding up is not. A drive at its maximum
puts its fans at full speed whatever the controller says.

### Extra sensors

An hwmon input of **Settings** with a range asks for a speed in proportion between its
minimum and maximum; a fan runs at the higher of that and what its drives ask. Without
a range it is only shown and recorded. hddfancontrol gets a range all the same, 0 to 120 °C
(`hddfancontrol_args`): without one it takes that of the chip (`Hwmon::default_range`), and
ends when there is no `tempN_crit`, which k10temp and many sensors of a motherboard do not
have. It drives no fan, so the range changes nothing.

The path must hold no `:`. hddfancontrol (2.1.2, `HwmonSettings::from_str` in its
`cl.rs`) cuts `--hwmons` at the first `:` (`splitn(3, ':')`), so a PCI path such as
`/sys/devices/pci0000:00/0000:00:18.3/hwmon/hwmon2/temp1_input` would reach it
broken; `from_dict` refuses it (`temp_path_colon`). The same input is under
`/sys/class/hwmon/hwmonN/tempN_input`, which is what the page offers. In `HWMONS`
the range is read from the end, and only when it is numbers, so such a path is
reported as itself rather than cut into a wrong path and a wrong range.

A sensor is kept with the `/sys/devices/…` path of its chip (`Hwmon.chip`), like a fan.
`Supervisor._placed_sensors` runs with `_placed` at every start of hddfancontrol and of
the fan controller (`_look_again`, and before a save): when the hwmon number of the chip
changed, it corrects the path (`Hardware.locate`) and the settings are saved. Its old
path may be the input of another chip by then, which hddfancontrol would read with this
sensor's range. While hddfancontrol runs, the look of every `PLACE_PERIOD` notices such a
change (`_chip_moved`): a path that another chip has got gives a temperature all the same.
The chip is recorded only from a file that is there: the folder of a missing one may belong
to any chip.

The fans and the sensors of the environment (`PWM`, `HWMONS`) are kept with their chips too,
from the first start on, in `environment-places.json` (`SettingsStore.keep_places`): each path
of the variable stands for what was there then, wherever it is now. Another path in the
variable is another fan, taken where it is at that start; other numbers after the same path
are for the same fan. When that file cannot be used, the paths are taken as they are.

The chip of an NVMe drive's sensor is its controller (`…/0000:01:00.0/nvme/nvme0`),
whose number the kernel gives in the order in which the drives answer: with two drives,
`nvme0` and `nvme1` can change places at a boot. So `Hardware.locate` also takes a
controller with another number, on the same device and only when it is the only one
there with that input; the chip recorded stays as it was.

A fan controller on USB (Corsair Commander Pro, NZXT, Aquacomputer) is an HID device, whose
path ends with a number that the kernel counts up for each one that it meets, keyboards
too: `…/usb1/1-9/1-9:1.0/0003:1B1C:0C10.0005`. It is another one at many boots, and each
time the device is plugged in or reset. So the chip is kept without it (`stable_chip`): the
port, the vendor and the product say which one it is ([why](decisions.md#fan-control)).

A chip on an I2C bus (the fan chip of some server boards, the sensors of the memory modules)
has the number of the bus in its path, `…/0000:00:1f.4/i2c-1/1-002e`, which the kernel gives in
the order in which the drivers are loaded. Under another number it is looked for on the same
device at the same address, but only when that device has a single bus; the chip recorded stays as
it was. On a device with several, as the SMBus controller of AMD processors, the same address on
another bus is another chip's. So the chip is kept with the name of its bus in place of the
number, `…/0000:00:14.0/i2c-SMBus_PIIX4_adapter_port_0_at_0b00/002e`, which the driver of the bus
gives it, the same at every boot ([why](decisions.md#fan-control)).

Every other chip is found by its whole path only.

A sensor is missing when its chip is gone, or when its file is not there and no chip is
known to find it by (its hwmon folder had no `device` link, or the chip has a name
`is_chip_path` refuses). One that is there counts as missing as long as it gives no
temperature that hddfancontrol can read (`Hardware.measurable`: a whole number of
thousandths, not under zero, or `read_sysfs_temp_milli` ends the program): an error, as
from a graphics card that sleeps, or a sensor out in the cold. It is listed in
`missing_hwmons` and left out of the command line of hddfancontrol (`_measured`), which
exits when it cannot read one input and would measure no drive either. When another input
has its old path, it is kept under a hwmon number that no temperature input has
(`_aside`), as a missing fan is. While a missing sensor has a range, curve and auto run
every fan at full speed (`start_control(sensor_lost=True)`): what it would ask for is
unknown. One without a range moves no fan, so only its line is gone. The supervisor looks
for it every `PLACE_PERIOD` (60 s) and after a sensor scan (`recheck_fans`), and restarts
with it when it is back; the alert is `sensors_missing`. A sensor whose chip goes away
while hddfancontrol runs makes it exit, and again at each new try: the same look finds it
missing, and the drives are measured without it. Saving the settings meanwhile keeps it,
with its chip.

### Manual

A slider per PWM output, for finding out which fan is which. Any output of the host can
be set, not only the configured ones. Manual control is never saved, and it ends by
itself after `MANUAL_IDLE_TIMEOUT` (120 s) without a sign of the page: every open page
asks for the status every few seconds, also from a background tab while manual control
is on. A program that reads the status, Home Assistant for one, is no page and keeps nothing
alive ([why](decisions.md#fan-control)); one that means to hold the fans asks as the page does,
with `X-Requested-With: fetch` and the password. A safety loop watches the drives meanwhile: once it has put the fans at full
speed, it writes 255 again at every check until manual control ends, so a fan whose
write failed the first time does not stay slow next to a hot drive. With no drive chosen
nothing is measured, so there is nothing to watch (`drive_danger`): a hot drive in the
last line of the log is of a time when drives were chosen, and does not hold the sliders.
However long the interval of the settings is, the drives are measured at least every
`WATCH_INTERVAL_S` (60 s) in manual control, and during a PWM test
([why](decisions.md#fan-control)).

## Safety rules

These hold in every mode, whatever the settings. They must never be weakened.

| Rule | What happens |
| --- | --- |
| A drive at its maximum (its last reading, never the average) | Its fans at 255; in manual control, every fan |
| A drive at `DRIVE_CEILING` 65 °C (`NVME_CEILING` 80 °C for NVMe), whatever its maximum | The same; the hot alert uses the same ceiling, and a [PWM test](#the-pwm-test) stops at it, not at the maximum |
| No sample newer than `max(3 × interval, 120 s)`, by its own time (one more than `FUTURE_TOLERANCE_S`, 60 s, ahead is no sample either) and by how long it has been the newest | Every fan at 255 (manual control: only when drives are chosen). In the curve and auto modes the log warns of it, and an alert goes out, once no sample has come for that long: one that is old by its own time alone means that the host slept, or that its clock was set, and the next one is on its way |
| hddfancontrol stops | Full speed until another sample; in manual control, every fan at 255 until it ends |
| An unexpected error in the control or manual loop | Every fan at 255, `error` in the status, the loop goes on |
| The core itself stands still: its event loop, for `PATIENCE_S` (30 s) | Every output that it has taken at 255, written by a thread that does nothing else (`watchdog.py`) and again every `BEAT_S` (5 s) until the loop goes on. The log says so |
| Control ends (stop, apply, exit) | Every output gets its previous mode back, later if its chip is gone at that moment |
| The disk of `/config` does not answer | The control goes on without it, and so do the alerts ([monitoring.md](monitoring.md#history)) and a stop, which gives the fans back. Only where the temperature log is there too, for want of a place in memory ([Measuring](#measuring)), hddfancontrol hangs and no sample comes: every fan at 255, as above |
| `/config` is full or read only, also at the start | The same: the fans follow the drives, and a banner says that nothing is saved. Only where the temperature log is there, hddfancontrol ends when it cannot write it, and every fan is at 255 until it can |
| Control cannot start again: after a save, manual control or a PWM test, or when a chip is back | It is tried again every `PLACE_PERIOD` (60 s) until it works; meanwhile the fans have the mode of their chips |
| The chip of a chosen fan is missing, also while the web UI runs | Only that fan is left alone (its old path may belong to another chip); the others are controlled and the drives watched |
| The path of an output is another chip's now | It is not written there, not even for full speed, which goes where its chip is now; the chip is looked for within a minute, and at every start |
| A fan under control is not in manual mode any more: its chip, or another program, took it back | It is taken again before the next value, which its driver might ignore otherwise |
| An extra sensor with a range is not on the host | Curve and auto: every fan at 255 until it is back or taken out of the settings; the drives are measured all the same |
| A drive that the fans follow is not on the host | The same; the other drives are measured. With `LEAVE_OUT_DEAD_DRIVES` only the fans that follow no other drive ([A drive that is gone](#a-drive-that-is-gone)) |

The fans are always written before the line that says so is logged, and a log that
fails is dropped (`FanController._log`): a full or broken stdout must never come
between a failure and full speed. `stop()` gives the outputs back in a `finally`, even
when the loop it cancels ended with an error, and so do the parts of the supervisor that
lead to it (`_stop_daemons`, `release_fans`) after an error of a daemon, of a watch or of
the PWM test. `LogBuffer` echoes to stdout from a
thread of its own, through a queue of `ECHO_QUEUE` (1000) lines that drops what does
not fit, so `add()` never waits on the event loop. What the modules log goes to stderr in
the same way (`LogHandler`, `echo.py`), with its tracebacks put together in that thread, and
as a line without its traceback to the log of the page ([why](decisions.md#page)).

The settings themselves are capped: drive temperatures up to 80 °C, the limits of one
SATA/SAS drive up to 70 °C.

## The simulated host

`tests/simulation.py` puts these rules to the test on a host that does not exist: the real
`Supervisor`, `FanController`, `PwmWriter` and `TempLog`, on a fake `/sys` and `/dev`,
with fake programs and a clock that jumps from one timer to the next, so that half a day
lasts a few seconds. The fan chips do what the drivers of Linux do with a value and with a
mode: one is an nct6775, the other an it87 of the older ones, which ignores a value in
automatic mode and keeps 7 bits of the others (`DriverFile`). Random events follow one
another: drives that warm up, fall asleep, are not read, go and come back, or stay without an
answer (with `LEAVE_OUT_DEAD_DRIVES` in half of the lives), chips that go, come back and change
hwmon number (one is on USB, where the kernel gives it another number of its own too), outputs
that refuse a value or a mode or that another program takes back, hddfancontrol that ends or hangs with a drive (half of the times in the
kernel, where not even SIGKILL ends it before the drive answers), a clock set to another time,
a host that sleeps for hours, a `/config` that is full or whose disk does not answer (with the
temperature log there in half of the lives, and in memory in the others), fans that the environment names (in one life of five), a
`settings.json` that cannot be read, threads that cannot be started, an error in the
control loop, an event loop that stands still, settings saved, also from a page opened
before a chip moved, sliders, PWM tests, some without an end and some cancelled as they
begin, SMART self-tests, backups, stops, kills and reboots. Half of those that end a run come in
the middle of something else, at any turn of the event loop (`SimulatedLoop.turns`): the places
where a stop can come in are the awaits, and at a random time hardly anything is under way.

Every 5 seconds of that clock (`LOOK_PERIOD`) the rules are checked on the files of the
fans, from what the simulation knows of its host and not from what the code believes:
those of the table, those of the PWM test, and some that are not about safety. The fans
do not stay at full speed once all is well, manual control ends with the page, a slider
moves its fan, a save is for the fans that the page showed, the log says that a fan was
taken back only when it was, and that no temperature comes only when none does, hd-idle
has the right drives, also once they have another name, an extra sensor is read from its own
chip, and no change keeps the others waiting for more than `BUSY_MAX_S` (180 s), unless
`/config` does not answer.

The tests live the same eight half days at every run, and for each rule one more with a
mistake put in the code (`BREAKS`), which the rule must notice. After a change to the fan
control, look further with new seeds:

```bash
python -m tests.simulation 1000-1200    # some minutes, on every processor
```

A rule that does not hold is printed with what happened before it. Its seed gives the
same life again, line by line and on any machine, and `-v` shows it whole (as root the
lives are others: no file refuses a write).

The monitor and the alerts live on the same host in a simulation of their own, where these
rules are checked as well ([monitoring.md](monitoring.md#the-simulated-host)).

## The PWM test

`hddfancontrol pwm-test` finds the start and stop values of each fan. The supervisor
runs it per output, with the outputs taken in manual mode first (`PwmWriter.take`:
some drivers, such as nct6775, refuse a value while the chip drives the output), and
reads the result from its output (`_THRESHOLDS`). Many fans cannot be measured: one without
a speed wire, one that never stops, a connector without a speed sensor. What hddfancontrol
says of them has a code (`_TEST_REASONS`, `reason` of the result), and the page explains it,
with the values that such a fan can be used with. Where the chip has more than one speed sensor,
as on nearly every motherboard, it looks for the one that stops and starts with the output, and
of all these fans it says only that none does: then the speed of the fan itself tells which it is
(`_why_none_fits`, by the sensor of the same number). Any other error shows with its last words,
which are the cause. Meanwhile hddfancontrol keeps
measuring and `_watch_test` cancels the test when a drive reaches its ceiling (65 °C, 80 °C for
NVMe) or the temperatures stop coming (`test.stopped_by`: `hot`, `stale`). The maximum of the
settings does not count: with drives that are warm because nothing controls the fans yet, no fan
could be measured ([why](decisions.md#fan-control)). The drives are those of the settings, or the
ones that the start of the test names (`drives` of `POST /api/pwm-test`):
the guided setup names those that are ticked in it, since at a first setup none is saved
yet ([why](decisions.md#fan-control)). With none at all nobody watches: the page and the
log say so, and only the limit of time holds. An unexpected error of the
watch itself stops the test too (`error`, `PWM_TEST_STOPPED_ERROR`): without the watch a
hot drive would go unseen. Whatever ends the test, `_after_test` always runs: an error of
the watch is logged in the `finally` of `_run_pwm_test`, never raised past it, and a
second cancel that comes while the watch is being stopped does not skip it, so the
outputs are given back, the test stops counting as running and the daemons start again.
An error in `_after_test` itself is logged, and the test is over all the same: still
running, it would refuse every change for good. The next look (`recheck_fans`) gives back
what is left and starts the daemons. Each output is cut at `PWM_TEST_MAX_S` (600 s). One
that is cut, or whose test meets an error that nobody expects, counts as failed, and the
next one is tested. An output is taken on the event loop, as at every start of the
control: a thread would go on after a cancel of the test, and could take the output once
it was given back. Other changes answer `Busy` during a test.

## Spin-down

hd-idle gets `-i 0` (it watches every disk of the system, so its default must be "never")
and one `-a <drive> -i <seconds> -c ata|scsi` per chosen drive with a spin-down time; a
drive with 0 never spins down. The command type is that of the settings; with `auto` each
drive gets the one it knows, `scsi` a drive that speaks SCSI itself and `ata` any other
([why](decisions.md#fan-control)). The guided setup chooses `auto` when one of the drives
is such a one (`scsi` of the drive in the hardware snapshot). Drives given as an interface
name are no files, and hd-idle cannot use them. While a drive runs a SMART self-test,
hd-idle runs without it (`Supervisor.keep_awake`, [monitoring.md](monitoring.md)).

With the command `scsi`, a drive that speaks SCSI itself, as a SAS drive does, gets
`-p 3` too (`SCSI_STANDBY`): the power condition STANDBY, from which it wakes up by itself
when it is read or written. Without it hd-idle stops the drive, and most controllers leave
it so: every access is an I/O error until somebody starts it
([why](decisions.md#fan-control)). `Hardware.sas_drives` finds these drives in `/sys`: not
those with the vendor `ATA`, which are SATA drives whatever they hang on, nor those behind
USB or FireWire, whose bridge takes the command. These are stopped, and started again when
they are used. A SAS drive that refuses the standby goes on spinning, and hd-idle logs it.

hddfancontrol asks `hdparm` whether a drive sleeps, and `sdparm` where that does not work: a
SAS drive, or a USB enclosure without ATA commands. The one in the image and in the bare
metal tarball is 2.1.2 with one change
([`packaging/hddfancontrol.patch`](../packaging/hddfancontrol.patch), applied by the
Dockerfile). 2.1.2 takes the "Not ready" of a stopped drive for a failure, since `sdparm`
exits with 2 then: it ended at the fifth in a row, and could not start again until the drive
was awake, so no drive was measured and every fan ran at full speed. Changed, it goes on, and
asks for the sense data first, the only thing that tells a drive in standby without waking it
up.

hd-idle tells whether a drive is in use from the counters of `/proc/diskstats`. The one in
the image and in the bare metal tarball is 1.21 with one change
([`packaging/hd-idle.patch`](../packaging/hd-idle.patch), applied by the Dockerfile): it
reads the counters of the drive itself, which have all its I/O. 1.21 reads those of its
partitions, or of the first device mapper volume on it, and so misses a drive with
partitions that a virtual machine uses whole and any other LVM volume on a whole drive: it
spins the drive down once, even while it is read, and never again after it wakes up. From
Linux 5.5 to 5.17 the counters of a drive move with SMART commands too, and a drive that is
measured would never sleep: there the changed program does what 1.21 does.

## Server fans through a BMC

EXPERIMENTAL: the fans of a Dell server show as one output, `ipmi:fans`, written
through the iDRAC instead of a file, with a CPU curve of their own. See
[bmc.md](bmc.md).
