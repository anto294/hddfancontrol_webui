# Error codes

Every problem that the web UI tells of has a code, such as **HFC-201**. It is the same in the
page, where it is a link to this one, in the notifications, in the log and in the answers of the
API (`ref`). This page says for each code what has happened and what to do.

- **In the log:** the **Logs** tab shows the lines about a problem with **Only problems**. In the
  log of the container: `docker logs hddfancontrol 2>&1 | grep HFC-201`, or on bare metal
  `sudo journalctl -u hddfancontrol-webui | grep HFC-201`. The line often has the reason that the
  system gave, which the page does not repeat.
- **The first digit is the area:** [1 the host and the container](#the-host-and-the-container),
  [2 the fans](#the-fans), [3 the drives and the temperatures](#the-drives-and-the-temperatures),
  [4 SMART](#smart), [5 a value that is not accepted](#a-value-that-is-not-accepted),
  [6 the files in the settings folder](#the-files-in-the-settings-folder),
  [7 the login and the network](#the-login-and-the-network), [8 the notifications](#the-notifications),
  [9 the web UI itself](#the-web-ui-itself).
- **A code never changes its meaning**, and its number is never given to another problem: it
  holds for an older release, and in an old log.

Not enough? [Open an issue](https://github.com/anto294/hddfancontrol_webui/issues/new?template=bug_report.yml)
with the code and the lines of the log around it.

For contributors: the codes of the texts are in `hddfancontrol_webui/static/codes.json`, the
others are written in the lines of the log, and `tests/test_codes.py` fails when a problem has no
code or a code is not explained here ([why](decisions.md#page)).

## The host and the container

### HFC-101

The core does not run as root, so it cannot control the fans or read SMART data.

**What to do:** Take `user:` out of the container. On bare metal leave the service as `install.sh`
made it.

### HFC-102

`/config` cannot be written, and the temperatures are logged there too: the fans run at full
speed.

**What to do:** Free some space on its disk, or mount a volume that can be written. With a `tmpfs`
on `/tmp`, as in the [example](../docker-compose.yml), the temperatures stay in memory and the
fans do not depend on `/config`.

### HFC-103

Something could not be saved in `/config`: the settings, a name, the login. What was there before
still holds, and the fans are controlled as usual.

**What to do:** Its disk is full or read only: make room, or mount a volume that can be written.
The log names the file and the reason. Then save again; no restart is needed.

### HFC-104

`/config` is on a file system without permissions (a Windows share, FAT, exFAT): the gateway, the
part that is open to the network, could write files there that only root should.

**What to do:** Move `/config` to ext4, XFS, Btrfs or ZFS. The web UI works meanwhile.

### HFC-105

`/dev/disk/by-id` lists no drive, so none can be chosen, nor told that it is gone.

**What to do:** Give the container the `/dev` of the host, with the volume `/dev:/dev:ro`:
`privileged: true` alone is not enough. In a virtual machine give each drive a serial number, or
it has no name there.

### HFC-106

A drive is there and cannot be opened: no temperature and no SMART data.

**What to do:** Run the container with `privileged: true`. If it has it, the drive itself may not
answer: look at `dmesg`.

### HFC-107

The PWM file of a fan cannot be written, so the fan cannot be controlled.

**What to do:** Run the container with `privileged: true`.

### HFC-108

The container lacks a capability: `CAP_SYS_RAWIO` for SMART, `CAP_SYS_ADMIN` for the SMART data of
NVMe drives, `CAP_SYS_MODULE` to load the sensor modules.

**What to do:** Run the container with `privileged: true`.

### HFC-109

A program is missing or cannot start: hddfancontrol (temperatures), hd-idle (spin-down), smartctl
(SMART), sensors-detect or modprobe (sensor modules).

**What to do:** The image has them all: pull it again, and look whether the container is out of
memory. On bare metal run `install.sh` again, and install the packages that it names.

### HFC-110

The time zone of `TZ` is not known: the schedules and the quiet hours follow UTC.

**What to do:** Write it like `Europe/Rome`, capital letters included.

### HFC-111

`/sys` is mounted read only, as in a container that is not privileged: nothing can be controlled,
and the web UI only shows data.

**What to do:** Set `privileged: true` (on TrueNAS SCALE tick **Privileged** in the app settings)
and restart the container.

### HFC-112

A kernel module for a fan or temperature chip could not be loaded from the container.

**What to do:** Load it on the host with `sudo modprobe NAME`, then press **Scan again**. To have
it at every boot: on TrueNAS an Init Script, elsewhere a line in `/etc/modules-load.d/`. “Not
found” means that the container lacks the volume `/lib/modules:/lib/modules:ro`; “Device or
resource busy”, that ACPI keeps the chip: see [Troubleshooting](../README.md#troubleshooting).

### HFC-113

No fan output was found at all.

**What to do:** The module of the fan chip is not loaded ([HFC-112](#hfc-112)), nobody looked for it
([HFC-116](#hfc-116), or [HFC-117](#hfc-117) in the log), the kernel does not know the chip
([HFC-114](#hfc-114)), or the fans belong to a BMC: see
[Troubleshooting](../README.md#troubleshooting), or press **Prepare a support request**.

### HFC-114

The motherboard has a fan chip that the kernel has no driver for. Its fans do not show, and the
BIOS keeps running them.

**What to do:** A newer kernel may know it, or a driver from outside the kernel: see
[Troubleshooting](../README.md#troubleshooting). If the log says that `it87` cannot be loaded
here, try it on the host ([HFC-112](#hfc-112)). Until then set their curve in the BIOS.

### HFC-115

The driver of the chip shows a fan and cannot set its speed (`nct6683` up to Linux 7.4, some
graphics cards).

**What to do:** Take the fan out of the settings. For an MSI or ASRock motherboard see
[Troubleshooting](../README.md#troubleshooting).

### HFC-116

The sensor scan is off: `LOAD_SENSOR_MODULES=false`.

**What to do:** Load the modules on the host, or set the variable to `true` and restart.

### HFC-117

The sensor scan failed: `sensors-detect` could not run, gave up, or did not end in 5 minutes. The
line of the log says why. The fans that are there are controlled.

**What to do:** Press **Scan again**, or load the module of the fan chip on the host
([HFC-112](#hfc-112)).

### HFC-118

A variable of the container has a value that is not valid, and the usual one is used in its place.
The line of the log says which.

**What to do:** Correct it and restart the container. In a list of the YAML the quotes around a
value are part of it: write `- WEBUI_PASSWORD=…` without them.

### HFC-119

The checks made at the start failed, so the web UI cannot say what the container lacks. All the
rest works.

**What to do:** Open an issue with the line of the log.

### HFC-120

The folder of the login data, `/config/web`, cannot be used: the web UI keeps them in a temporary
one, and forgets them at the next start, when it asks for the setup code again.

**What to do:** The line of the log has the reason. `/config` has to be writable, and on a file
system with owners (not FAT, exFAT or a Windows share). Or set `WEBUI_USERNAME` and
`WEBUI_PASSWORD`.

### HFC-121

`/config`, or a file in it, was open to other users than root. The web UI closes it at the start.
When the host does not let it close the folder, the page is not served, and the fans are still
controlled.

**What to do:** Make root the owner of the folder, with no write permission for the group and the
others (`chown root:root`, `chmod go-w`; on TrueNAS the permissions of the dataset), and restart.
A file of `/config/web` that “has more than one name”, a hard link, is left as it was: put a copy
in its place.

## The fans

### HFC-201

The chip of some chosen fans is not on the host, so nobody controls them. It happens after an
update of the system, when the module of the chip is not loaded any more.

**What to do:** Load the module ([HFC-112](#hfc-112)): the web UI looks for the chip every minute,
and takes the fans again by itself. If the chip is gone for good, choose the fans again in
**Settings**.

### HFC-202

The driver of the chip refuses the speed of a fan: it may stay at its last one. The web UI tries
again at every step.

**What to do:** The reason is in the alert and in the log. Look whether another program drives the
fans, and at `dmesg`. A fan that can never be set has to be taken out of the settings.

### HFC-203

A fan that used to turn has been at 0 RPM for two minutes, at a speed where it should turn.

**What to do:** Look at the fan: dust, a cable, its connector. If it only needs more power to
turn, run the **PWM test** again, or raise its stop value in **Settings**. If you took it out,
untick it there.

### HFC-204

A fan turns at least 15 % slower than it did in its first week at the same PWM: its bearings may
be wearing out.

**What to do:** Clean it, or replace it. After a replacement press **Noted, hide**.

### HFC-205

A fan was not in manual mode any more: its chip took it back (the module was loaded again, the
host slept), or another program did. The web UI takes it again each time.

**What to do:** Once, or after the host slept: nothing to do. Again and again: another program
drives the same fans, such as `fancontrol`, CoolerControl or a plug-in for the fans. Turn it off.

### HFC-206

In manual control a drive is at its maximum temperature: every fan runs at full speed until you
leave manual control.

**What to do:** Leave manual control. Then look at why the drive is so warm: see
[HFC-304](#hfc-304).

### HFC-207

No drive temperature has come in lately, so every fan runs at full speed until one does.

**What to do:** hddfancontrol, which measures the drives, does not run or does not answer: its
last words are in the **Logs** tab. Often a drive does not answer any more, or has no temperature
(a memory stick, a volume of a RAID card): take it out in **Settings**. With
`LEAVE_OUT_DEAD_DRIVES=true` the fans go on without such a drive.

### HFC-208

The control of the fans met an error that nobody expected: every fan runs at full speed, and it
tries again at every step.

**What to do:** Open an issue: the error is in the log of the container, with the lines of code
that led to it.

### HFC-209

Every fan runs at full speed for safety. The notification does not say why: it is
[HFC-206](#hfc-206), [207](#hfc-207) or [208](#hfc-208).

**What to do:** Open the web UI to see which.

### HFC-210

The control of the fans could not start, or not start again after a change. The web UI tries until
it works.

**What to do:** The line of the log has the reason. If it stays, restart the container, and open
an issue with the line.

### HFC-211

A fan could not be given back to its chip at the stop: it stays at full speed, or at its last one
when that could not be written either.

**What to do:** The web UI tries again every minute while it runs, and at every stop. A reboot
gives the fan back to the BIOS.

### HFC-212

The run before was killed and did not give the fans back: this one has done it, or will at its
end.

**What to do:** Nothing. If it comes at every restart, the container is killed too early: keep
`stop_grace_period: 60s`.

### HFC-213

The file with the modes that the fans had before the web UI took them (`/config/pwm-state.json`)
cannot be read, or has lines that make no sense. It is made again.

**What to do:** Nothing. At worst a fan stays at full speed after the stop, until the next reboot.

### HFC-214

The web UI has been hanging for 30 seconds or more, as a rule because of a disk that does not
answer. The fans that it controls are at full speed until it goes on.

**What to do:** Look at the disk or the pool that has the containers and `/config`, and at
`dmesg`.

### HFC-215

The fan output asked for is not on the host.

**What to do:** Load the page again: the chip may have another number now.

### HFC-216

A slider was moved when manual control was over: it ends by itself two minutes after the last page
was closed.

**What to do:** Turn manual control on again.

### HFC-217

A PWM test or a sensor scan is under way, and this has to wait for its end.

**What to do:** Wait, or cancel the test.

### HFC-218

No drive is chosen, so nobody watches the temperatures in manual control or during a PWM test.

**What to do:** Choose the drives in **Settings** first.

### HFC-221

PWM test: 0 RPM at full speed. Nothing is connected there, or the fan has no speed wire.

**What to do:** If nothing is connected, leave that output out. A fan that turns can be used with
the safe values: start 200, stop 110.

### HFC-222

PWM test: the fan still turns at PWM 0. Some models never stop, and a connector in DC mode does
not react to PWM.

**What to do:** Move its slider in manual control. If it slows down, 0 is right for its start and
its stop. If nothing changes, set the connector to PWM in the BIOS.

### HFC-223

PWM test: the connector has no speed sensor, so nobody can tell whether the fan turns.

**What to do:** The fan can be used with the safe values: start 200, stop 110.

### HFC-224

PWM test: it took more than 10 minutes, and was stopped.

**What to do:** The fan can be used with the safe values: start 200, stop 110.

### HFC-225

PWM test: stopped because a drive reached 65 °C (80 °C for NVMe). The fans are under control
again.

**What to do:** Let the drives cool down, and test fewer fans at a time.

### HFC-226

PWM test: stopped because no drive temperature came in. The fans are under control again.

**What to do:** See [HFC-207](#hfc-207).

### HFC-227

PWM test: stopped because the drive temperatures could not be watched. The fans are under control
again.

**What to do:** Try again. If it stays, open an issue with the line of the log.

### HFC-228

PWM test: the test of a fan failed for another reason, which is in its result and in the log.

**What to do:** Look whether another program drives the fan. It can be used with the safe values:
start 200, stop 110.

## The fans of a server, through its BMC

Only in the `experimental` image: see
[what it does](https://github.com/anto294/hddfancontrol_webui/blob/experimental/docs/bmc.md).

### HFC-241

The host has no BMC that the web UI can talk to: `/dev/ipmi0` is not there, or nothing answers
behind it.

**What to do:** Load its modules on the host (`sudo modprobe ipmi_si`, then `ipmi_devintf`) and
restart the container, which has to be privileged. If it is there and does not answer, restart the
BMC from its own page.

### HFC-242

The sensors of the BMC cannot be read. After 90 seconds the fans go back to the BMC.

**What to do:** It is tried again by itself. If it stays, look whether `ipmitool sensor` works on
the host.

### HFC-243

A temperature of the BMC is near its limit, so the fans went back to the BMC, which cools as it
needs.

**What to do:** Nothing: the web UI takes them again 3 °C lower. If it happens often, choose a CPU
profile that reaches full speed earlier, or a higher minimum speed.

### HFC-244

No processor temperature can be read, so the fans are with the BMC.

**What to do:** Load the module that reads it on the host: `coretemp` for Intel, `k10temp` for
AMD.

### HFC-245

The BMC refused a command of the web UI, or did not answer it.

**What to do:** The line of the log has its answer. Some firmware of the iDRAC takes no speed any
more (iDRAC 8 from 3.30.30.30, iDRAC 9 from 3.34.34.34): leave the fans to it in the IPMI tab.

### HFC-246

The fans could not be given back to the BMC: they stay at their last speed.

**What to do:** It is tried again while the web UI runs. By hand, on the host of a Dell:
`ipmitool raw 0x30 0x30 0x01 0x01`.

### HFC-247

The control of the fans of the BMC met an error that nobody expected: they went back to the BMC,
and it is tried again.

**What to do:** Open an issue: the error is in the log.

### HFC-248

`bmc.json`, with the choices of the IPMI tab, cannot be read: the BMC keeps its fans.

**What to do:** Choose again in the IPMI tab and save.

### HFC-249

A value of the IPMI tab is not accepted: a model of another maker, or the points of the curve.

**What to do:** Write what the message asks for: each point warmer than the one before, and no
slower.

### HFC-250

The fans of a BMC never stop, so they get no PWM test.

**What to do:** Nothing: their start and their stop are 38 (15 %).

## The drives and the temperatures

### HFC-301

A monitored drive is not on the host any more: unplugged, dead, or dropped by its controller.

**What to do:** Look at its cables, its power and `dmesg`. If it is gone for good, **Archive** or
**Delete** it in the **Drives** tab.

### HFC-302

A drive that the fans follow is not on the host any more. The others are measured, and the fans
run at full speed.

**What to do:** As for [HFC-301](#hfc-301). If it is gone for good, take it out of the drives that
control the fans, in **Settings**. With `LEAVE_OUT_DEAD_DRIVES=true` the fans go on with the other
drives.

### HFC-303

With `LEAVE_OUT_DEAD_DRIVES=true`: a drive that the fans follow is gone or does not answer, and
was left out. A fan that follows only such drives runs at full speed.

**What to do:** Look at the drive. It is asked again from time to time, and measured as soon as it
answers.

### HFC-304

A drive is at its maximum temperature or over it.

**What to do:** Its fans are at full speed: look whether they turn, and for dust and blocked
vents. If the drive is made for more, as its card in the **Drives** tab may say, raise its maximum
in **Settings**.

### HFC-305

A drive that the fans follow says 0 °C and nothing else: a RAID card or a USB enclosure hides its
temperature, or it has no sensor. The fans take it for cold, however hot it gets.

**What to do:** Take it out of the drives that control the fans. Or also choose a temperature sensor
near it, with a range, and press **Noted, hide**.

### HFC-306

An extra temperature sensor of the settings is gone, or gives no temperature that can be read. If
it has a range, the fans run at full speed until it is back.

**What to do:** Load the module of its chip ([HFC-112](#hfc-112)): it is looked for every minute.
Or choose the sensors again in **Settings**.

### HFC-307

An extra sensor has no range, so it is measured and shown, and does not drive the fans.

**What to do:** Give it a minimum and a maximum in **Settings** if the fans should follow it.

### HFC-308

hddfancontrol, hd-idle or the gateway ended by itself. It starts again after 5 seconds, then after
longer pauses, up to a minute.

**What to do:** Its last words are in the lines before. Once is no harm. Again and again, as a
rule a drive does not answer, or a value of the settings is refused: see [HFC-207](#hfc-207).

### HFC-309

A program was killed and does not end: it waits in the kernel for a drive or a disk that does not
answer. The web UI goes on without it.

**What to do:** Look at the drives and at `dmesg`: it ends when the drive answers, or at a reboot.

### HFC-310

The log of the temperatures cannot be made, read or emptied. Without it the temperatures are not
known, and the fans run at full speed.

**What to do:** It is in `/config` when the container has no place in memory: see
[HFC-102](#hfc-102).

### HFC-311

hddfancontrol does not measure the drives, and with `LEAVE_OUT_DEAD_DRIVES=true` the web UI asks
each one alone, to find the one that does not answer.

**What to do:** The next lines say what came of it. When none is left out, look at the last words
of hddfancontrol.

### HFC-312

Only a drive that is gone can be archived or deleted, and this one is on the host.

**What to do:** To stop monitoring it, untick it in **Settings**.

### HFC-313

This drive controls the fans, so it cannot be archived or deleted.

**What to do:** First take it out of the drives that control the fans, in **Settings**.

### HFC-314

The drive is not one of those chosen: the settings have changed since the page was opened.

**What to do:** Load the page again.

### HFC-315

The maximum temperature of the settings is over the highest that this drive recommends.

**What to do:** Lower the maximum, or give the drive limits of its own, in **Settings**.

## SMART

### HFC-410

The drive itself says that it is failing.

**What to do:** Back up its data now, and replace it.

### HFC-411

The SMART data of a drive cannot be read. The reason comes with it.

**What to do:** “Permission denied” or “Operation not permitted”: [HFC-106](#hfc-106) and
[HFC-108](#hfc-108). “Unknown USB bridge”: its enclosure does not pass SMART on, so untick it from
the monitored drives. “Did not answer”: the drive may be failing.

### HFC-412

A self-test could not start. It is tried again at the next time of its schedule.

**What to do:** The line of the log has the reason. Some drives, and most USB enclosures, do not
do self-tests.

### HFC-421

The drive has put some bad sectors aside, and uses spare ones in their place (on a SAS drive:
grown defects).

**What to do:** A few that do not grow are no reason to worry: press **Noted, hide**, and the
alert comes back only if there are more. If the count grows, back up the data and replace the
drive.

### HFC-422

Some sectors could not be read, and wait to be written again or put aside.

**What to do:** Back up the data. Then scrub the pool, or write those files again: the count goes
back to 0, or becomes [HFC-421](#hfc-421). If it grows, replace the drive.

### HFC-423

Some sectors could not be read nor corrected when the drive looked at itself.

**What to do:** As for [HFC-422](#hfc-422).

### HFC-424

The drive has reported errors that it could not correct (on a SAS drive: uncorrected errors). Some
data may not have been read.

**What to do:** Back up the data, scrub the pool, and watch the count: if it grows, replace the
drive.

### HFC-425

The drive has tried to put sectors aside. It comes with [HFC-421](#hfc-421).

**What to do:** As for [HFC-421](#hfc-421).

### HFC-426

The motor of the drive needed more than one try to start.

**What to do:** Look at the power supply and its cables. If it happens again, replace the drive.

### HFC-427

Data arrived damaged between the drive and its controller, and was sent again.

**What to do:** Change the data cable, or the port. The count never goes down: if it stays the
same, the problem is over, and you can press **Noted, hide**.

### HFC-428

An attribute is under the limit that its maker gave it. The details of the drive, in the
**Drives** tab, show it in red.

**What to do:** Back up the data, and plan to replace the drive.

### HFC-430

The SSD has used 90 % or more of the writes that it is made for.

**What to do:** It may work on for long, but plan to replace it, and keep backups.

### HFC-431

The NVMe drive could not give back some data as it was written.

**What to do:** Back up the data, scrub the pool, and watch the count: if it grows, replace the
drive.

### HFC-432

The NVMe drive has raised a warning of its own: little spare room, too warm, not reliable any
more, or read only.

**What to do:** `smartctl -a` says which, under “Critical Warning”. Back up the data.

### HFC-433

The last self-test of the drive failed.

**What to do:** Back up the data. Run a long test: if it fails too, replace the drive.

## A value that is not accepted

### HFC-510

Some values are not valid, and nothing was saved.

**What to do:** Each field at fault says what is wrong with it.

### HFC-511

The request is not valid JSON, or not what the API expects.

**What to do:** For whoever writes a program: compare it with what the page sends. In the page:
load it again.

### HFC-512

A value is missing, or of another kind: a number, `true` or `false`, a list, or one of a few
words.

**What to do:** Write what the message asks for.

### HFC-513

A number is out of its range, a minimum is not under its maximum, or only one of the two is there.

**What to do:** Write a number between the two that the message gives; of a range, both or
neither.

### HFC-514

The same drive, fan or sensor is there twice.

**What to do:** Take one out.

### HFC-515

The path is not one of a drive.

**What to do:** Use a stable name such as `/dev/disk/by-id/ata-…`, or `/dev/sdX`, `/dev/nvmeNnN`.
A partition (`-part1`) is no drive.

### HFC-516

The path is not one of a fan output, of a temperature sensor or of a chip.

**What to do:** A fan is `/sys/class/hwmon/hwmonN/pwmN`, with some drivers
`/sys/class/hwmon/hwmonN/device/pwmN`; a sensor ends in `/tempN_input`; a chip is under
`/sys/devices/`. Better choose them from the lists of **Settings**.

### HFC-517

The schedule is no cron expression, or one that never comes.

**What to do:** Write five fields, `minute hour day month weekday`, or press **Compose**
([examples](../README.md#schedules)).

### HFC-518

The name is not accepted: it is longer than 40 characters, has one that cannot be printed, or is
for something else than a drive or a fan. Or there are 500 names already.

**What to do:** Write a shorter one, or empty those that you do not need any more.

### HFC-519

The file is not a backup made by this web UI.

**What to do:** Choose the file that **Export** saved.

## The files in the settings folder

### HFC-601

`settings.json` cannot be read, or has values that are not valid. The variables of the container
are used in its place, and the file is left as it is.

**What to do:** The log says which value. Correct the file and restart the container: it is read only
at the start. Or import a backup, save, or reset the settings in the page, which needs no restart.

### HFC-602

The variables of the container are not valid, so the web UI starts with its defaults and controls
no fan.

**What to do:** The log says which one. Correct it and restart the container, or choose everything
in the page.

### HFC-603

A change was refused, or a cleaning put off, because `settings.json` cannot be used: it would have
been written over.

**What to do:** See [HFC-601](#hfc-601).

### HFC-604

`labels.json` (the names), `bays.json` (the bay map) or `environment-places.json` (the chips of
the fans of the variables) cannot be read, and the web UI goes on without it. A file of names or
bays is kept as `….unreadable-…` before a new one is written.

**What to do:** Give the names again, or put the file right and restart. `environment-places.json` is
made again by itself: look whether the fans of the page are still those that you meant.

### HFC-605

The history (`history.db`) cannot be read or written: no charts, no SMART data. The fans and the
alerts go on, and it is tried again by itself.

**What to do:** Its disk is full, read only, or does not answer. On a Windows share there is no
history, since SQLite cannot lock its file there.

### HFC-606

The history was damaged. It was set aside as `history.db.corrupt-…`, and what could be read is in
a new one.

**What to do:** Nothing. If it happens again, look at the disk of `/config`. The file set aside
can be deleted.

### HFC-607

The temperature logs that older releases left in `/config` cannot be deleted. They only take room.

**What to do:** Delete the folder `/config/templog` by hand.

## The login and the network

### HFC-701

Wrong username or password.

**What to do:** Forgotten? Press **Forgot the password, or lost the phone?** in the login page
([how](../README.md#two-factor-login)). Again and again in the log: a program still has an old
password, and the line has its address.

### HFC-702

Ten wrong passwords in 15 minutes came from this address. In the log: a hundred from all of them,
which slows down the next ones.

**What to do:** Wait 15 minutes, or reset the login with a code from the log. Behind a reverse
proxy, where every browser has one address, set `WEBUI_TRUSTED_PROXIES`.

### HFC-703

The current password, asked for to change something of the login, is wrong.

**What to do:** Type the one that you log in with.

### HFC-704

The new username or password is not accepted.

**What to do:** A username without `:`, a password of at least 8 characters, and the same one
twice.

### HFC-705

There is no session, or it is over: after 7 days, after 12 hours without use, or because the
password was changed.

**What to do:** Log in again. A program has to send the username and password, or better an access
token, which is made in the **Security** tab.

### HFC-706

No username and password are set yet.

**What to do:** Open the web UI and enter the setup code of the log.

### HFC-707

The setup code is wrong: there is a new one at every start.

**What to do:** Copy it from the last line with `FIRST SETUP` in the log of the container
(`docker logs hddfancontrol`).

### HFC-708

The username and password are set already.

**What to do:** Log in. If it was not you who set them, reset the login with a code from the log.

### HFC-709

The credentials come from the variables of the container, and cannot be changed in the page.

**What to do:** Change `WEBUI_USERNAME` and `WEBUI_PASSWORD` and restart the container, or take
them out to set them in the page.

### HFC-711

The code of the two-factor login is missing or wrong, or was used already. The login page says the
same of a wrong username or password, so as not to tell which of them it is.

**What to do:** Wait for the next one. If all are refused, the clock of the NAS or of the phone is
wrong: use a recovery code. In the log, with the right password: if it was not you, change the
password.

### HFC-712

A hundred wrong codes in a row with the right password: somebody may know it. Only a recovery code
is taken now.

**What to do:** Use a recovery code, then change the password.

### HFC-713

The code to reset the login is wrong, or older than 15 minutes.

**What to do:** Ask for another one: it is in the last line with `LOGIN RESET` in the log of the
container.

### HFC-714

Too much time has passed since the step before.

**What to do:** Start again.

### HFC-715

The two-factor login is already on, or already off: another page changed it.

**What to do:** Load the page again.

### HFC-716

With the two-factor login a program cannot use the password.

**What to do:** Make an access token in the **Security** tab and give it to the program.

### HFC-717

The access token can only read.

**What to do:** Make the change in the page.

### HFC-718

The access token of a program is wrong: it was replaced or deleted, or its file cannot be read.

**What to do:** Make a new one in the **Security** tab. The line of the log has the address of the
program.

### HFC-719

The file of the credentials (`auth.json`) or of the two-factor login (`two-factor.json`) cannot be
read. In the first case the web UI asks for the setup code again, in the second nobody can log in.

**What to do:** In the first case open the web UI and enter the setup code of the log
([HFC-707](#hfc-707)). In the second reset the login with a code from the log
([how](../README.md#two-factor-login)).

### HFC-721

A change was refused because it did not come from a page of this web UI.

**What to do:** Behind a reverse proxy: let it pass on the `Host` of the browser, or write its
name in `WEBUI_HOSTS` ([how](../README.md#behind-a-reverse-proxy)).

### HFC-722

The address is not in a network that may connect.

**What to do:** If it is yours, add its network to `WEBUI_ALLOW`, such as `private 2a02:…::/64`.

### HFC-723

This works over HTTPS only (`FORCE_HTTPS=true`).

**What to do:** Use `https://`. A reverse proxy has to say that the browser uses it
(`X-Forwarded-Proto`).

### HFC-724

HTTPS is off because its certificate cannot be read or made, and the web UI answers over plain
HTTP; or an old copy of one could not be removed.

**What to do:** The line of the log has the reason. Check `TLS_CERT` and `TLS_KEY`: both, as PEM
files that the container sees ([how](../README.md#https)).

### HFC-725

A connection was dropped: it was not valid HTTP, or there was no room for it.

**What to do:** Nothing, as a rule: another program tried the port. If the page does not open,
look at who connects so often.

### HFC-726

The name that the browser asked for is not one of this web UI.

**What to do:** If it is yours, write it in `WEBUI_HOSTS`
([how](../README.md#behind-a-reverse-proxy)).

### HFC-727

A trusted proxy does not say whose requests it passes on, so they all count as its own.

**What to do:** Let it write the address of the browser in `X-Forwarded-For`
([how](../README.md#behind-a-reverse-proxy)).

### HFC-728

The port of the web UI cannot be opened. The fans are controlled, and it is tried again.

**What to do:** Another program has it: set `WEBUI_PORT` to a free one, and change `ports:` in the
same way.

## The notifications

### HFC-801

A message could not be sent, or the server did not take it. One that may work later is tried again
for a day.

**What to do:** The line of the log has the reason: a wrong address or token, a certificate that
is not trusted, a server that is off. Correct it in **Settings → Notifications** and press **Send
a test message**.

### HFC-802

No address is saved.

**What to do:** Enter it in **Settings → Notifications** and save.

### HFC-803

The address is not a web address.

**What to do:** Write it with `http://` or `https://`.

### HFC-804

The address leads to the NAS itself (`localhost`), or is one that is never allowed.

**What to do:** For a server on this NAS use the address that the NAS has on the LAN, such as
`http://192.168.1.10:2586/…`.

### HFC-805

The address still has the hidden parts (•••) of the saved one.

**What to do:** Type it whole, or leave it as it was.

### HFC-806

100 messages wait for a server that does not answer, and a new one was dropped.

**What to do:** See [HFC-801](#hfc-801).

### HFC-807

The web UI could not ask GitHub whether there is a newer release. It tries again the next day.

**What to do:** Nothing. Without Internet, turn the check off with `CHECK_UPDATES=false`.

## The web UI itself

### HFC-901

The browser cannot reach the web UI: it is starting again, or it is off, or the network is.

**What to do:** Wait a moment. If it stays, look whether the container runs.

### HFC-902

The gateway, which serves the page, got no answer from the core, which controls the fans.

**What to do:** Wait a moment: the core may be starting. If it stays, look at the log of the
container, and at [HFC-214](#hfc-214).

### HFC-903

The gateway cannot run, so there is no page. The fans are controlled.

**What to do:** The lines before say why: `WEBUI_USER` does not exist or is root, or there is no
room for its folders.

### HFC-904

A job in the background failed, and is tried again: recording the history, reading SMART, a
self-test.

**What to do:** The line says which and why: often the disk of `/config`. If it stays, open an
issue with it.

### HFC-905

The alert was over before the click.

**What to do:** Nothing.

### HFC-906

The core takes requests from the gateway and from root alone, on a socket of its own, and refused
another program.

**What to do:** Ask the web UI on its port, with an access token of the **Security** tab.
