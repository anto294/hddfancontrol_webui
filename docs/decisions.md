# Decisions

The choices that shape the program, each with its reason. Before undoing one, read why
it was made. A new decision gets an entry here in the same change that makes it.

Each entry: the decision, then **Why**, and the date when it was taken.

## Purpose and scope

**A web UI and supervisor around hddfancontrol and hd-idle, written from scratch.**
Why: the existing image (fightforlife/docker_hddfancontrol) has no web UI and no
license; only the names of its environment variables are kept, so a container set up
for it keeps working (`env_document`). (2026-11-16)

**For any Linux host, not one system.** TrueNAS SCALE, Proxmox VE, Unraid,
OpenMediaVault and any distribution with systemd: a Docker image and bare metal
tarballs, both for x86_64 and arm64. What is specific to one system (the TrueNAS Init
Script for a kernel module, its Custom App) is a note in the README, never a
requirement. Why: the fans and drives are Linux's (hwmon, `/dev`), whatever runs on top;
TrueNAS SCALE came first only because it is where the project started. It must run on
the host itself: a VM does not see the fan chip. (2026-11-16, widened 2026-11-19)

**Low resource use.** No polling of a hidden tab, no full read of growing files (the
temperature log is read from its tail), no long-running process without a reason, no
build step. Why: it runs on a NAS all the time. (2026-11-16)

**No dependency that Alpine does not package.** The image uses Alpine's `python3` and
`py3-aiohttp`. Why: a small image built from the distribution's packages, updated with
it. Consequence: own cron parser (no `croniter`), and the image waits for Alpine to
ship a fixed aiohttp: from 0.9.0 it carried Alpine 3.24's 3.13.5, affected by advisories
fixed in 3.14.4, until 0.14.1 moved it to Alpine 3.25 and its aiohttp 3.14.5.
(2026-11-17)

## Fan control

**hddfancontrol only measures; the web UI writes the PWM files in every mode.** It
runs with `--fan-cmd /bin/true`. Why: one place decides the fans, so fan groups, limits
per drive, the auto mode, manual control and the safety rules all apply the same way,
and switching modes never leaves two writers. hddfancontrol still does what it is best
at: probing drives without waking them. (curve mode moved over in 0.7.0, 2026-11-17)

**Auto mode is a PI controller, and is described as such.** Why: honest naming
(feedback control, not "AI"); drive temperatures move over minutes, so small gains are
calm without tuning. (2026-11-16)

**Slow down gently, speed up at once.** At most 10 % less speed per step; the curve
asks for less only 2 °C under the temperature it last asked for. Why: fans that keep
speeding up and slowing down are louder and wear faster than steady ones; heat must
never wait. (2026-11-16)

**Hard ceilings: 65 °C for SATA/SAS, 80 °C for NVMe, whatever the settings.** Settings
are capped too (80 °C, 70 °C for one SATA drive). Why: a typo or a careless limit must
not cook a drive. (2026-11-17)

**No temperatures means full speed.** Stale samples, hddfancontrol stopping, an error
in the control loop: every fan at 255. A drive whose reading turns null keeps its last
temperature for five intervals. Why: when the web UI cannot see, the only safe guess is
the loud one; and hddfancontrol writes null for a failed probe too, which must not let
a hot drive's fans slow down. (0.6.0, 2026-11-16)

**`RESTORE_FAN_SETTINGS` defaults to true.** When control ends the fans get the mode
they had before, not full speed (hddfancontrol's own default is off). Why: a stop
happens at every settings change, container stop and update, and leaving a NAS loud
after each one is not what most users expect. `RESTORE_FAN_SETTINGS=false` keeps full
speed for those who prefer it. (2026-11-16)

**Curve and auto write only the fans chosen in Settings; manual control can move any
PWM output.** Why: manual control is how a user finds out which fan is which before
choosing them. Each output is restored when manual control ends, and manual control
ends by itself 2 minutes after the last page closes. (2026-11-16)

**Only the page keeps manual control alive, not whoever reads the status.** It ends by itself two
minutes after the last page closes, and a page is known by its asking for the status. So is a
program, and one with the username and password, as Home Assistant reads it every 30 seconds,
counted as a page that is never closed: a fan set at 20 % stayed there for days, with the safety
rules alone to watch over it. A request with the access token did not count already. Now none does
without the header that the page sends with everything it asks for (`X-Requested-With`), which a
program has no reason to send when it only reads. (2027-01-01)

**Drives have two separate choices: the ones that drive the fans and the monitored
ones.** Why: an SSD or a boot drive may deserve SMART alerts without having a say on
the case fans. (2026-11-16)

**The extra hwmon sensors with a range raise the speed too.** Why: an HBA or a chipset
can be the hottest thing in a NAS case. (2026-11-16)

**Fans are kept with the path of their chip and found again when the hwmon number
changes.** Why: `hwmonN` numbers can change at every boot, and writing to the wrong
output is worse than writing to none. Two chips can also swap their numbers: the labels
are then moved all at once, and what the history of a path says of wear counts only from
when its chip is the one there now. (2026-11-16, 2026-12-17)

**A missing fan whose path is another fan's now gets a path of its own.** Why: fans are
told apart by path everywhere (settings, labels, `missing_pwms`, the page). When a fan
moved to the old path of a missing one, both were taken for missing, so the one that was
there was not controlled; and the settings saved with the same path twice were refused at
the next start, which fell back to the environment, often with no drive and no fan. A
file already saved so is read: two fans at one path are accepted when their chips differ,
and put right at once. `apply` still refuses them. (2026-12-17)

**The extra sensors are kept with their chip, like the fans.** `Hwmon.chip` is recorded
at start and at each save, and the input is found again under the new hwmon number.
Why: a sensor was only a path. After a boot that numbered the chips otherwise, that
path could be the input of another chip, which hddfancontrol read with the range of
the sensor that was chosen, a processor at 70 °C against the 40 to 60 °C meant for an
HBA, with no sign of it anywhere; or it was no file at all, and hddfancontrol, which
exits when one input cannot be read, measured no drive: full speed and an empty page
until the sensor was chosen again. (2026-12-18)

**A sensor that is not on the host is left out, and counts as full speed when it has
a range.** hddfancontrol is started without it, the drives are measured, and curve and
auto run every fan at full speed while a missing sensor has a range. Why: reading
whatever is at its old path is the error above, and starting hddfancontrol with it
measures nothing. Full speed is what the fans did before in that case (the stale
failsafe), and what a sensor nobody can read may be asking for; now the ceiling and
the hot alert of the drives keep working, and an alert names the sensor. A sensor
without a range never moved a fan, so losing it slows nothing down and speeds nothing
up. The drives and the sensors of a sample are told apart by counting the sensors, so
every reader counts those of `Supervisor.sensors`: counted on the settings, the last
drive of each sample would be taken for the missing sensor, and its hot alert missed.
(2026-12-18) So is one that is there and gives nothing hddfancontrol can read: it ended at an
error of the sensor or at a temperature under zero just as at a missing file, again and
again, with no drive measured and nothing that named the sensor. (2026-12-26)

**The sensor of an NVMe drive is found by the address of the drive, not by the number
of its controller.** When the chip recorded is not there, `Hardware.locate` takes
another NVMe controller on the same device, and only when it is the only one there with
that input. Why: the chip of such a sensor is the controller,
`…/0000:01:00.0/nvme/nvme0`, and the kernel numbers the controllers in the order in
which the drives answer. On a host with two NVMe drives they changed places at 4 boots
of 128 (its kernel log): found by its whole path, the sensor was missing at those boots
(an alert, and full speed when it has a range), and choosing it again then made it
missing at all the others. The PCI address before the controller stays. No other chip, but
one on USB or on an I2C bus (below), is matched by less than its whole path. (2026-12-18)

**A fan controller on USB is known by its port, not by the number of its HID device.**
`stable_chip` leaves the number out wherever the path of a chip comes in: from `/sys`, from the
settings, from `pwm-state.json`, from a backup. Why: it was taken to last, without a look at a
USB device. In the kernel log of 136 boots of one host, a
device that never changed port had four different numbers, and at 30 boots not its usual one;
another got a new one in the middle of 55, when its hub was reset. A Corsair Commander Pro, an
NZXT or an Aquacomputer controller whose number changes was gone for the web UI: its fans stayed
at their last speed, with an urgent alert, until somebody chose them again, and then once more
at the next such boot. What is left of the path, the port with the vendor and the product, is
one device: each interface of a USB device has one. Tried with the kernel's own driver
(`corsair-cpro`) on a pretended Commander Pro made with `uhid`: plugged in again, 0.19.1 leaves
its fans alone, and this version goes on. One of the chips of the simulated host has such a
number: with the number kept, every one of its eight half days breaks a rule. (2027-01-01)

**A chip on an I2C bus is found under another number of the bus, when its device has only one.**
When the chip recorded is not there, `Hardware.locate` takes the one at the same address on the
bus of the same device (`…/0000:00:1f.4/i2c-1/1-002e`), whatever number that bus has now. Why:
some motherboards, such as older ones of Supermicro, have their fan chip there, and so are the
temperature sensors of the memory modules. The number was taken to last, because one host kept it
at 128 boots. But adapter numbers, the kernel's documentation says, ["can even change from one
boot to the next"](https://docs.kernel.org/i2c/dev-interface.html): a graphics card has buses
too, and its driver may be loaded first or last. At such a boot the fans were missing, with an
urgent alert, until somebody chose them again. Only when that device has a single bus, as the
SMBus controllers of Intel: that of AMD has several (the next entry), where the same address may
be another chip's, and taking one chip for another is worse than reporting it missing. Rejected:
to leave the number out of what is kept, as for USB, since two such chips would be one. Tried on
Linux 7.3 with a chip made by the kernel (`i2c-stub` and amc6821) whose bus got another number:
0.19.1 reports its fan missing, this version goes on. The first chip of the simulated host has
such a number: without this, every one of its half days breaks a rule. (2027-01-01)

**A chip on one of several I2C buses of a device is kept with the name of its bus.** The SMBus
controller of AMD processors has a bus for each of its ports. A chip there is kept as
`…/0000:00:14.0/i2c-SMBus_PIIX4_adapter_port_0_at_0b00/002e` (`Hardware.chip_of`): the name that
the driver gives the bus is in the place of its number, with a `_` for what no release allows in
a path. Why: the number can change there as anywhere, the address does not tell which chip it is,
and the name does, since it says which port the bus is; `i2c-piix4` has written it in the same way
since Linux 4.5. Settings that have the number get the name at the first start, when the chip is
found under that number (`Hardware.kept_as`). Two buses with one name, or one without, keep their
numbers, and so does the only bus of a device: an older release finds those chips as before,
while one with a name has to be chosen again there. Rejected: to take the chip at that address
when there is only one, since the one that was meant may be the one that is gone; and a field for
the bus beside that of the chip, which every comparison of two chips would have to carry along.
In a third of the lives of the simulated host two chips have one address on two buses of a
controller: known by the number, or by the address alone, they break a rule in every one of these
lives. Tried on the `/sys` of a host with such a controller, only reading, and on Linux 7.3 with
two chips made by the kernel at one address, on two buses that got other numbers. (2027-01-01)

**The fans that the environment names are kept with their chips, in a file of their own.**
(`environment-places.json`.) Why: a variable has only a path, and after the next boot its hwmon
number may be another chip's. A fan chosen in the page was found again on its chip, one of `PWM`
was not: whatever was at `/sys/class/hwmon/hwmon3/pwm1` at that boot was driven, without a word,
were it the fan of the processor or a pump, and nobody drove the one that was meant. Not in
`settings.json`, which would win over the variables from then on: whoever changes one would see
nothing happen. Each path for itself, and not the variable as a whole: one more fan in it, or
other numbers after a path, moves none of the others. Rejected: a warning alone, since the
variables are those of the image that many come from, and so are their paths. The simulated host
has its fans in the environment in one life of five, with a rule about them (`named`). It found
at once that **Back to environment variables**, when it failed halfway, left in force the fans of
the page as if they were those of the environment: the file is deleted last now. (2027-01-01)

**The chip of a sensor, and of a fan, is recorded only from a file that is there.** One
with no chip recorded whose file is missing stays without one, and is found at its path
when a file is there again. Why: the chip is read from the hwmon folder of the path, and
that folder may be another chip's after a boot that numbered them otherwise (the first
start after an update from a version that recorded no chip, or fans and sensors set in
the environment). Recorded then, the wrong chip would be the one looked for from then
on, and the sensor or the fan never found on its own until it was chosen again. For a
fan it also undid a check: `apply` refuses a fan that is no PWM output of the host
(`unknown_pwm`), and tells one by its having no chip, so a path that was never an
output, in the folder of a real chip (`hwmon2/pwm9`), got that chip and was saved as a
missing fan of it. It was never written, but nothing should be saved that the host
does not have. (2026-12-18)

**A save keeps a fan whose chip is missing.** `apply` gives a fan that is missing at
that moment the chip the host recorded for it, drops any other chip sent, and saves:
the fan stays missing, with the values saved, until its chip is back. A fan with no
chip recorded that is no PWM output is still refused (`unknown_pwm`). Why: since the
chips sent through the API are dropped (2026-11-20), a missing fan reached the check
without its chip and was refused as a fan the host never had. Every save failed, for
whatever setting, until the module of the chip was loaded or the fan was taken out,
with its start and stop values; the page lists that fan as not found, still chosen, so
it failed without the user having touched it. That was never meant: the check of
2026-11-17 let through a fan "whose chip is recorded but gone". The chip kept is the
host's own, for a fan that is already not controlled, so a client can still hide no fan
from control. (2026-12-18)

**Every fan and sensor in force keeps its chip at a save, not only a missing one.**
`apply` gives each path of the settings in force the chip recorded for it, then looks
for that chip. Why: a chip that had gone, or changed its hwmon number, since the last
look was forgotten by the next save, whatever was changed. The fan became the output of
the chip that had its path by then, or was refused (`unknown_pwm`); the sensor was saved
without its chip, so it was never found again. During the first sensor scan after a boot
the paths in force are still those of the last boot, and a save then could take another
chip's output. (2026-12-24)

**A save names the settings it was made from, and their paths are followed.** The
settings have a revision; the page sends back the one its form was drawn from, and
`apply` translates the paths of the fans and sensors that moved since (`_renamed`).
Why: the page read the settings only when it was loaded. Opened while a chip was
missing, it kept the path of that moment; the chip came back (a click on **Scan again**
is enough) under another number, and the next save sent the old path. The sensor was
saved there, missing for good, with the fans at full speed for its range; the fan made
the save fail until the page was loaded again. The page now reads the settings again
when they change, but between its last look and a click there is always a moment, and a
form with something typed in it is not drawn again: only the server, under the lock that
moves the fans, can tell what an old path stands for. Rejected: a chip sent by the page
for each fan, since the chip is the host's to say (2026-11-20); and refusing a save made
from older settings, which would throw away what was typed for a change the user did not
make. (2026-12-24)

**An imported backup is looked for on the chips it was made with.** A backup has its own
endpoint, `/api/backup`, and there the chip saved with each fan and sensor says whose path
it was; the names of the fans follow them. Why: the page sent a backup as a normal save,
which drops the chips and takes each path as it is now. After a boot that had changed the
hwmon numbers, or on another machine, a fan of the backup became the output of the chip
that had its number by then, driven with the start and stop values of the first, and
nothing said so. The rule that the chip is the host's to say (2026-11-20) stays for a
save, whose paths are of today. A fan whose chip is not there is missing, with its banner
and its alert, rather than refused: the rest of the backup is worth having, and the module
of the chip may only have to be loaded. (2026-12-24)

**Saving never refuses a missing sensor, and keeps its chip.** A fan that was never a
PWM output of the host is refused by `apply` (`unknown_pwm`); a sensor that is not
there is saved and stays missing. The chip of a sensor is the host's to say, as for a fan, so
`apply` drops one sent through the API; a sensor of the settings in force keeps the one
recorded. Why: nothing is ever written to a sensor, so there is nothing
to protect by refusing, and a refusal would make the user take a sensor out of the
settings, with its range, before anything else could be saved, for a module that is
only loaded late. Without its chip the sensor could never be found again: the page
does not send it, and its path is one that no input has. (2026-12-18)

**A chip is recorded only when the settings can be read back with it.** `_placed` keeps
the chip that `Hardware.chip_of` finds only if `is_chip_path` accepts it, the check
`from_dict` makes when the file is loaded; otherwise the fan stays at its path, like one
whose hwmon folder has no `device` link. Why: the chip is the name the kernel gives a
device, and the settings accept only the characters of `_COMPONENT` in a path. A chip
named otherwise would be saved at the first start and refused at the second, which
would fall back to the environment, often with no drive and no fan. No such chip is
known; the cost of being wrong is a NAS without fan control. (2026-12-18)

**Writing `/config` is never a condition for controlling the fans.** When a fan is found
at a new hwmon number, saving the corrected settings at start and moving its label are
logged as errors when they fail, and the start goes on; an apply fails only when the
settings themselves cannot be saved. Why: after a reboot with a full or read-only
`/config`, an `OSError` used to stop the whole start (no fan control, no hddfancontrol,
mode "stopped") with no retry; the next start finds the chip again anyway. (2026-11-20)
The core itself did not start then, all the same, up to 0.17.0: `History` could not open its
database and ended it, in a container again and again, and the gateway's folder did so when
`/tmp` had no room either. Tried with the image of 0.17.0 and a `/config` of 4 MB filled to
the end. Whatever the start needs of `/config` or of a temporary folder now has a way to go
on without, and `tests/test_core.py` starts the whole core on a `/config` that cannot be
written. The fans were at full speed meanwhile: hddfancontrol ends when it cannot write its
log, and without a sample nobody knows how hot the drives are. (2026-12-26) That log is in
memory now, and they follow the drives ([Data](#data)). (2026-12-27)

**A start of fan control that fails is tried again until it works.** `startup` waits 5 s,
then twice as long up to a minute. Why: an error there was logged once and the fans
stayed with the chip, mode "stopped", until somebody opened the page and pressed
Restart. On a NAS that boots by itself nobody may look for weeks. No limit on the number
of tries: one a minute costs nothing, and giving up is the failure this is about. A try
never stops fans that Restart or a save got going since: it could fail again, and leave
them without control. (2026-12-17) The restarts that come later are tried again too, by
the look of every `PLACE_PERIOD` (60 s). Why: the web UI also restarts by itself, when a
chip is back, when the page of manual control is closed or at the end of a PWM test, and
an error there left the fans with their chips until somebody pressed Restart. After a PWM
test it was worse: the test counted as running for good, which refuses every change, with
the fan maybe stopped. No such error was seen on a real host; the simulated one makes them
up (no thread for a while, as in a container at its limit of processes). (2026-12-25)

**The control of the fans waits for no disk.** Its loops, the watch of a PWM test and
the word that hddfancontrol has ended need no thread of `asyncio.to_thread`, and what
they need of `/config` they ask a `storage.DiskThread`, which they wait for only so
long; at the stop, `release_fans` gives a change under way `RELEASE_WAIT_S` (5 s). Why:
when the disk of `/config` does not answer (its ZFS pool is suspended, its NFS server is
gone), that lasts for as long as nobody repairs it, and it is when drives are in
trouble. The newest sample was read on the event loop, and even a read of what is in
memory waits then, because ext4 writes the time of the access. And the names of the
drives were read once a minute in a thread that the control shared with every request of
the page: with all of them waiting for the disk, there was none. Either way the fans
stayed at their last speed, neither the maximum of a drive nor the stale failsafe could
act, and at the stop nothing gave them back. Seen in a VM, with two real fan drivers and
a `/config` on ext4 that was made to hang: 0.17.0 left its fan at 43 % for as long as
the disk hung, also after SIGTERM; now it goes to full speed when the temperatures are
too old, and back to its chip at the stop. The names of the drives are read on the event
loop again (they were moved to a thread on 2026-11-17, should `/dev` hang): `/dev` is in
memory, and they take less than a millisecond. (2026-12-25)

**Programs are started from a thread.** `aio.start_program` stands in for
`asyncio.create_subprocess_exec`: a daemon thread for each program starts it and waits
for its end. Why: asyncio starts a program on the event loop, and that call returns only
once the kernel has read the program from its disk. The image of a container is often on
the pool of `/config` or of the drives. When that one did not answer, the next SMART
reading, or the next start of hddfancontrol or hd-idle, stopped all that the core does,
with the fans at their last speed. Seen in a VM: a drive at 61 °C with a maximum of 50,
and a fan that stayed at 43 % until the disk was back; now it goes to full speed at the
next look, and the page goes on. Whoever gives up meanwhile (a restart, a stop) leaves
no program behind: it is killed as soon as it has started. With Python 3.11 programs are
started without `vfork`, because its first releases (Debian 12 has 3.11.2) hold every
thread for that long. (2026-12-25)

**A wait is limited with `asyncio.timeout`, never with `asyncio.wait_for`.** Why: with
Python 3.11 `wait_for` drops a cancellation that comes just as what it waits for ends.
The task goes on as if nobody had cancelled it, and whoever did waits for its end. A PWM
test cancelled in that moment (a drive too hot, the stop) went on with the next fan.
Python 3.12 made `wait_for` out of `asyncio.timeout`, so the image never had this;
Debian 12, and with it Proxmox VE 8 and OpenMediaVault 7, has Python 3.11. (2026-12-25)

**What the alerts say is read at the start.** `Alerts` loads the texts of the messages
in all the languages (90 KB, the rest of the files is the page's). Why: they were read
when the first alert was raised, on the event loop, and they are in the image of the
container. A drive that disappears from a pool that does not answer raises an alert: the
web UI stopped right there, with the fans at the speed of that moment, and told nobody.
Found by listing every file that the event loop opens (`strace`) while the web UI works.
(2026-12-25)

**A thread watches the event loop, and puts the fans at full speed when it stands
still.** (`watchdog.py`, after 30 s.) Why: every safety rule runs on the event loop, so
none of them can act when something holds it up, and the fans keep their last speed. In
one day four such things were found (the newest sample, the start of a program, the
texts of the alerts, the source lines of a traceback): each has its own remedy, but
there may be a fifth, or a driver that hangs. A thread and not another process, which
could also outlive a kill: it would need to know the fans, their chips and when they are
given back, and what kills the core (the container, systemd) starts it again, which
finds the fans as the run before left them (`pwm-state.json`). It writes full speed
only, never a mode, and only to the outputs that this run has taken. What it cannot see
is a process that is stopped whole: `docker pause`, or every thread waiting for the
disk. The simulated host has the event loop stand still too, and there it was seen that
the log then blamed another program on an nct6775, which reads as in another mode at
full speed. (2026-12-25)

**The temperature samples of an earlier run of hddfancontrol are fenced off.** Before
each start of hddfancontrol, `TempLog.fence` records where the file ends, and nothing
reads what comes before again. Why: drives and extra sensors are told apart by
their place in the line, which depends on the settings; and after a restart fan control
counted the old sample as fresh. A few seconds without a sample cost full speed; a
sensor read as a drive costs a false alarm, a drive read as a sensor a missed one.
(2026-11-20) The fence used to be the time of the newest sample. With a clock set back,
or behind after a boot (an empty battery on the motherboard, no network), every new
sample was older than that and was hidden, and the fans ran at full speed until the clock
caught up, for good without a network. For the same reason a hddfancontrol that ended is
back when its last sample is another one, not a newer one, and the time given to the first
sample is measured on the monotonic clock. The age of a sample is measured on both clocks:
one taken just before the clock went back is in the future, thus stale, but was fresh again
when the clock reached it, with a hddfancontrol that had hung meanwhile. (2026-12-25)

**A host that slept raises no alarm.** Unraid and OpenMediaVault have plugins that suspend
the NAS when nobody uses it. When it wakes up, the last sample is hours old by its own
time, though none is late: hddfancontrol does not count the hours that it slept either. The
control of the fans looks before the next measure more often than not, and it warned that no
temperature came: an urgent notification about every other time, and one that all was well
right after it. The same happened on a board without a battery for its clock, when the
network set the time after the start. Now that is a failure, for the log and the alerts,
only once no sample has come for as long as at a start (`waiting` in `_control_step`). The
fans are at full speed until then as before: nobody knows how warm the drives are.
Rejected: to look at the time asleep that Linux counts (`CLOCK_BOOTTIME`), which says
nothing of a clock that was set; and a delay for the alert, which would delay the true one
too. (2026-12-26)

**A sample is counted with the sensors of the run that wrote it.** `Supervisor.sensors`
is what hddfancontrol was last started with, and it changes right after the fence, not
when new settings come into force. Why: `apply` puts the settings in force, then stops
the daemons, then starts them, which is when the fence is set. In between, for as long
as hddfancontrol takes to stop, its last sample was read with the new number of
sensors: with one sensor fewer, a processor at 70 °C was a drive for the monitor and
the page, enough for a "drive hot" notification if the alerts were checked just then.
Rare, since the stop is short, but it is the false alarm the fence was made for.
(2026-12-18) Whoever counts a sample asks for the count before it reads the sample: read
after it, the count could already be that of the next run. (2026-12-24)

**Work that can outlast the gateway's wait runs in the background.** A SMART reading
asked by the page and a sensor scan answer 202 at once, and the page follows them in the
status it asks for every few seconds anyway. Why: one drive may take
`SMARTCTL_TIMEOUT`, several drives are read one after the other and sensors-detect may
take `RUN_TIMEOUT`, all at or past `CORE_TIMEOUT_S`; the page got 502
`core_unavailable` while the core worked normally. A longer timeout for some routes
would only move the limit, and keep a connection open for minutes. (2026-11-20)

**The starts of alerts kept for the summary are capped.** At most `RAISED_MAX` (1000),
the newest. Why: the list is rewritten in `meta` at every new start; an alert that comes
and goes once a minute grew it to 20 000 entries (560 KB per write) in two weeks, on the
flash many NAS boot from. Beyond a thousand starts the summary's count is only a floor,
and the alert itself has long been noticed. (2026-11-20)

**A missing fan chip leaves only its fans alone.** The other fans are controlled,
hddfancontrol measures the drives, and the supervisor looks for the chip every
`PLACE_PERIOD` (60 s) and after a sensor scan, starting the fan when it is back. The
chip of a fan sent through the API is ignored: the host's (`Hardware.chip_of`) counts.
Why: before, one missing chip stopped everything: every fan stayed where the BIOS left
it and, with no sample, neither the ceiling nor the stale failsafe nor the hot alert
could act, until a restart. That happens after a reboot when a module is loaded late
(the TrueNAS Init Script runs after the app), on the hosts that need the most care.
Writing the missing fan's old path is still never done: it may belong to another chip.
(2026-11-20)

**An output is written only on its chip, checked at every write.** `PwmWriter` keeps the
chip each output was taken on and writes nothing, not even full speed, when the path is
not there any more; the first write checks the chip of the settings. The saved mode goes
back to the chip it was read from, wherever it is. Why: the hwmon numbers can change
while the web UI runs (a module loaded again, a USB fan controller plugged in again),
and a fan was only a path once control had started. The loop then went on writing the
output of whichever chip had the number, maybe a pump or the processor's fan, while the
fan of the drives stayed at its last speed, and nothing said so; at the end that chip got
the mode of the other. Refusing full speed too is the rule of a missing fan: writing to
the wrong output is worse than writing to none. The check only follows links of `/sys`,
well under a millisecond, and a fan is written once per interval. (2026-12-24)

**A fan that something else takes back is taken again, and the log says so.**
`PwmWriter.write` reads the mode before every value. Why: the web UI wrote the mode
once, and again only after a value that was refused. Many drivers take a value in
automatic mode without an error and ignore it: of those tried on Linux 7.3 with chips
made by the kernel (`i2c-stub`), all that have such a mode but lm63 (adt7475, amc6821,
lm85, nct7802 and others). So when fancontrol was stopped (it restores the mode it
found) or a module was loaded again, the page went on showing speeds that no fan had,
and full speed for a hot drive reached none of them. Mode 0 at full speed is not a fan
taken back: nct6775, the driver of most motherboards, answers it for manual mode at 255,
and the log would say at nearly every start that something else drives the fans.
Rejected: writing the mode at every step, which might reset the value on some chips
(fancontrol avoids it for that reason); comparing the value read back, since amc6821
reads back the one that it ignores. (2026-12-25)

**The safety rules are also tried on a simulated host, with random events.**
`tests/simulation.py` ([how it works](fan-control.md#the-simulated-host)). Why: the
tests check the cases that somebody thought of, and what was still wrong in the fan
control were combinations of them: a chip that goes while its fan leaves the settings, a
clock set back after a start, a run stopped while it was still starting after a crash. A
first version, written for the review before 0.17.0, found the first two there; this one
found the third and seven more, all in releases that passed every test. Its chips behave
as the drivers do, read in the source of Linux: with chips that took whatever was
written, two mistakes in the corrections themselves went unseen. The seeds of the tests
are fixed, so that a change never fails for a defect that was there before it; a search
with new ones is for whoever changes the fan control. Every rule has a mistake that it
must notice, since a rule that never applies holds whatever the code does. It does not
stand for a real host: that a read of `/config` could hold up the event loop was seen
only in a VM. Rejected: real time, since half a day would last half a day; `hypothesis`,
one more dependency, which looks for the shortest failure by running the case again and
again, too slow for lives this long. (2026-12-25)

**The alerts live on the simulated host too, in a simulation of their own.**
`tests/alert_simulation.py` ([what it checks](monitoring.md#the-simulated-host)). Why: an alert
that never comes is noticed by nobody, and it is the end of a longer chain than a fan: loops,
threads, a database, a server, schedules by a clock that may be set. On its first day it found
six defects that were in the releases and that no test had seen: a self-test was forgotten when
its drive left the monitored ones for a while; each new alert put off the messages that waited
for their server; an error of the alerts just at a stop kept the web UI from ending; a clock set
after the start sent every alert again; settings saved while a summary was made lost it; a drive
that works was taken for dead (`LEAVE_OUT_DEAD_DRIVES`). Why not one simulation for both: the
monitor makes a life twice as slow, and what alerts are about lasts for hours, while a fan has to
follow in seconds. They share the host, its events and the rules of the fan control, which are
checked in both. (2026-12-31)

**A stop is tried at every turn of the event loop.** (`tests/stop_simulation.py`.) Why: the stop
that did not end showed in one life of some thousand. It needs a stop while a thread works, and
none to be had just then. Half of the runs of the random lives now end in the middle of something,
and still 180 of them did not notice that mistake when it was put back. Here every run ends one
turn later than the one before, so that nothing is left to chance: the mistake shows in every life
without threads. (2026-12-31)

**An output whose chip refuses its old mode gets full speed.** Why: `restore()` logged the
error and left the output in manual mode at its last value, however low, with nobody to
drive it. A chip can refuse: tried with two chips made by the kernel (`i2c-stub` in a
VM), the adt7475 driver takes no automatic mode for an output it finds in manual mode
when it is loaded. The mode is kept and tried again at the next start. (2026-12-24)

**A fan that could not be given back is given back later.** The chip of a fan can be gone
just when control lets the fan go: its module is loaded again, a USB fan controller is
unplugged, during a PWM test or manual control, or before a save without that fan. Its
state was kept, but looked at again only at the next start of the web UI, after a PWM test,
or if the fan was driven again; and it was dropped when another chip was driven at its old
path. The chip came back in manual mode, and its fan stayed at its last value, stopped if
that was 0, with nobody to drive it. Now such an output is owed its mode, and every look of
the supervisor and every stop try again. One left at full speed, because its chip refuses
only the mode, is not tried every minute: it is safe, and its chip would refuse again. Found,
like the clock of the samples above, by running the supervisor with a clock of its own
through random faults, for days of its time. (2026-12-25)

**A terminal that is closed stops the core in order.** SIGHUP and SIGQUIT give the fans back
like SIGTERM. Why: a web UI started by hand, or with `docker run` without `-d`, has a
terminal that can be closed, or an SSH connection that can drop. The core ended at once then,
with the fans in manual mode at their last speed and nobody to change it, however hot the
drives got. With `nohup` SIGHUP is ignored, and stays so: whoever uses it wants the program to
go on. (2026-12-26)

**With anything on the command line the program does not start.** It answers `--version` and
`--help`, and refuses the rest. Why: it ignored them. `docker exec` with `--version` started a
second copy next to the one that runs, with the same settings, and the two drove the same fans.
Its settings are environment variables and the page's: there is nothing else to say to it there.
(2026-12-26)

**Every start looks for the chips first, and so does the watch when one seems gone.**
`_start_daemons` calls `_look_again` before it starts anything; and the watch of the
missing chips (`PLACE_PERIOD`) also looks while a fan cannot be written, or while
hddfancontrol, which exits when it cannot read an extra sensor (`probe_hwmon_temps` in
its `main.rs`), does not stay up. Why: only the start of the web UI, a save and the
watch of a missing chip did. **Restart**, manual control and the end of a PWM test took
the outputs at the paths of the last look: after a change of number while running,
another chip's; during the first sensor scan, those of the last boot. And a chip that
changed number while running was found again only at a new start of the container; a
sensor that went away left the drives without a temperature, and the fans at full speed,
until then. Now a chip is found within a minute, and one that goes away is reported missing.
(2026-12-24)

**A drive that is gone is left out of the measuring, and counts as full speed.** Why:
hddfancontrol does not start with a drive that is not there, so when one of eight died the
other seven had no temperature either: no hot alert, no history, an empty page, just when a
drive had failed. It took somebody to take the dead one out of the settings. The fans went to
full speed, for want of any temperature, and they still do: what a drive that nobody can
measure would ask for is unknown, as for a sensor that is not there (2026-12-18), and one
that its controller dropped may go on turning. Rejected: letting the fans follow the drives
that are left. It would be quieter until the new drive arrives, but it slows the fans down
when less is known than before; whoever takes the drive out in **Settings** says so. The
simulated host had no drive that goes: two rules more look at it now. (2026-12-26) The
supervisor looks for the drives itself, every `PLACE_PERIOD`. It waited for hddfancontrol to
end, at the fifth probe that failed: with an interval of ten minutes the fans went on for
most of an hour by the last temperature of a drive that was gone, while the alert said from
the first minute that they were at full speed. (2026-12-26)

**hddfancontrol and hd-idle start again for a drive that came back under another letter.** Why:
both look at `/dev/disk/by-id/…` only when they start, and keep the `/dev/sdX` that they find. A
drive that loses its connection for a moment (a cable, a reset of its controller) and is back
before the next look was found neither gone nor elsewhere. hddfancontrol ends without it at the
fifth probe, and starts again. hd-idle went on with the old letter: the drive never slept again
until the next start of the web UI, and both took a disk that had got the old letter for it. Seen
on Linux 7.3 with a drive of `scsi_debug` that came back as `sdc`: with an idle time of 20 s no
spin-down was tried any more in 200 s, and now it is. That the name leads elsewhere is not
enough: udev gives a name that two disks have, cheap ones with one serial number, to the one that
it has looked at last (`udev-node.c`), which may be at every measure, and the programs would start
again each time. So the disk of the start must be gone from its letter, or another one be there
(`diskseq`, since Linux 5.15). Rejected: the option `-s 1` of hd-idle, which looks again only for
the names that led nowhere ([its pull request 141](https://github.com/adelolmo/hd-idle/pull/141)).
The drives of the simulated host can come back so: without this, hd-idle loses one in several of
its half days. (2027-01-01)

**`LEAVE_OUT_DEAD_DRIVES` lets the fans go on without a dead drive.** Off by default, and read
from the environment alone. Why: until a new drive arrives, which takes days, a NAS at home is as
loud as it can be, and whoever is away cannot take the dead one out of the settings. Why not the
default: the reasons above still hold, since less is known than before; and why not in the page:
it weakens a safety rule, so it is a choice of whoever sets the container up, made once and
knowingly. It covers a drive that is there and does not answer as well as one that is gone,
because a dying drive goes through both, and full speed would come back with the second. A fan
that follows no other drive stays at full speed: nothing says what it needs. The alert goes out
all the same. (2026-12-27)

**Which drive does not answer is found by asking each one alone.** (`answers.py`.) hddfancontrol
is started with one drive at a time, and what it does tells. Why: it is the program that has to
measure them, with six ways to do so and its own idea of what is an error. Rejected: its error
messages, which are for people, change with a version, and do not always name the drive (`Unable
to probe for drive state`); `smartctl`, which may read a drive that hddfancontrol cannot, or the
other way round; a change to hddfancontrol that makes it go on, since its log has the same null
for a drive that sleeps and for one that is dead, and the fans would slow down for either. None
is left out unless another drive answers: otherwise the cause is not a drive. (2026-12-27)
And one with which the program ended counts as dead only if it ends again once the others have
answered. Each one was asked twice, and when hddfancontrol, broken for another reason, began to
work again between the second time of one drive and that of the next, the first was left out for
ten minutes, though nothing was wrong with it. Found by the simulation of the alerts. (2026-12-31)
So was one that was asked when the program had just stopped working for another reason: now one of
those that answered is asked again together with the last ones, and when it does not answer any
more either, none is left out. (2027-01-01)

**A program that not even SIGKILL ends is left behind.** One that waits in the kernel for a drive
that does not answer dies only when its I/O returns: after the kernel gives up, which takes
minutes, or never. The stop of hddfancontrol waited for that with the lock of the supervisor, so
whoever wanted to take the dead drive out of the settings could not: the save never came to its
end, and every later one waited behind it. (The fans were at full speed, and a stop of the web UI
gave them back: neither waits for the lock.) Why it is safe to go on: a process that was killed
runs no code of its own any more, so it writes no sample and no fan, whenever it wakes up. A write
to the log that was under way may still end, and its time says that it is old. Tried on a VM with a
drive of `scsi_debug` that times out: with the old code the save was still waiting after 50 s, now
the other drives are measured after 20. Found by letting two things happen at once at every step
of each other in the simulated host, which now has such programs, and the rule `free`: no change
keeps the others waiting for more than some minutes. (2026-12-31)

**The look of every minute checks where the chips are, not only what failed.** Why: a chip that
changed number was found when a write to one of its fans failed. In manual control the next
write may be the one for a drive at its maximum: that fan stayed slow until the look after
it. And hddfancontrol went on reading the old path of an extra sensor, which may be another
chip's. It costs a few links read in `/sys`. Found by the simulated host, which has a rule for
the sensors too now. (2026-12-26)

**hddfancontrol gets a range for every extra sensor.** One without a minimum and a maximum is
only shown and recorded, and hddfancontrol, which only measures, was given its path alone. It
then works a range out from `tempN_crit`, and ends when the chip has none: the drives were not
measured either, for a sensor that should have changed nothing. Why it went unnoticed since
the first version: the fake hddfancontrol of the tests took any sensor. Read in its source and
tried with 2.1.2 (an `lm75`, which has no critical temperature). (2026-12-26)

**Whether the fans stay at full speed at the stop is up to the settings in force.** The
supervisor tells the fan controller (`stop(leave=…)`), which went by the settings it had been
started with. Why: `RESTORE_FAN_SETTINGS` saved while hddfancontrol was slow to end, and a
stop right after it, did the opposite of what had just been chosen, and of what the log said.
Found by the simulated host. (2026-12-26)

**In manual control and during a PWM test the drives are measured at least every minute.**
(`WATCH_INTERVAL_S`.) Why: the interval of the settings, which may be an hour, is meant for
fans that follow the drives. Meanwhile they do not: a fan can stand still by hand for as long
as the page is open, and a PWM test stops each one, for `PWM_TEST_MAX_S` (10 minutes) at
most. With an interval as long as that the watch of the test had not looked once before it
was over. It costs a start of hddfancontrol that was due anyway. (2026-12-26)

**What is asked of a chip on a busy bus is asked again.** On an I2C bus the fan chip is not alone:
the BMC of a server asks things there all the time, and what Linux asks just then fails. `i2c-i801`
says "SMBus is busy, can't use it!", and the driver of the chip gets `err -16`, again and again in
[the log of an Unraid server](https://forums.unraid.net/topic/74362-logs-spammed-with-errors-for-w83795-and-i801_smbus).
nct7904 hands the error over to whoever asked. Most drivers of such chips (13 of the 17 looked at
in Linux 7.3) say nothing of some of the writes that are lost, or of any: w83795, dme1737, lm85.
One such moment was enough. While the mode of a fan was read to take it, the fan stayed at full
speed after every stop of the web UI, until the host started again. While it was given back, it
stayed in manual mode: at full speed, or without a word at its last one, with nobody to drive it.
A value for a hot drive waited for the next measure, and an extra sensor counted as gone for a
minute, with every fan at full speed. Now a write that fails is tried again at once, and on such a
bus it is made more than once (`PwmWriter._put`). Elsewhere one that worked is done: nobody else
is on the way to the chip. Rejected: to read back what was written, since w83795 answers what it
was told and not what the chip has; and more tries, since a chip that is gone would keep the
control of the others waiting at every step. The simulated host has chips on a bus that is busy
now and then: with the code of before, ten of twelve half days break a rule. (2027-01-01)

**Only the ceiling stops a PWM test, never the maximum of the settings.** (`_watch_test`:
`DRIVE_CEILING`, 65 °C, and `NVME_CEILING`, 80 °C.) Why: the maximum is the temperature for full
speed, 50 °C unless somebody changes it, and the test stopped at once with a drive over it. So
whoever has warm drives, which is why they look for a control of the fans, could not find the
values that it needs. In the guided setup the temperatures are even chosen after the test. A
test takes a few minutes per fan and never more than `PWM_TEST_MAX_S`, the motherboard drives
the other fans meanwhile, and a drive of hundreds of grams gains a few degrees in that time.
Rejected: to look at no temperature at all, since a drive at its ceiling needs its fans at once,
whoever asks for the test; and to wait for the drives to cool down, which they may never do
without the fans. (2027-01-01)

**The PWM test of a first setup watches the drives that are ticked in it.** The test stops when
a drive gets too hot, but the drives were those of the settings, and the guided setup saves its
own at its last step, after the test: in the first setup, when nearly everybody runs the test,
nobody watched, and only the log said it. Now the page names the drives with the start of the
test (`start_pwm_test(paths, drives)`), and hddfancontrol measures them meanwhile. Rejected: to
save the drives half way through the guided setup, which promises that nothing changes before
its last step. A drive that hddfancontrol cannot measure stops the test after
`PWM_TEST_STALE_MIN_S`, with the reason: better there than with every fan at full speed after
the last step. By hand, the README has the drives chosen first. (2027-01-01)

**An output that its driver only shows is told, and never offered.** `nct6683`, the driver of
the kernel for the Nuvoton chips of many MSI motherboards and some of ASRock, makes its `pwmN`
files with mode 0444 and no `pwmN_enable`, up to Linux 7.4 (7.5 can set them on many of those
boards); so does `amdgpu` for a card whose fan it cannot set. They stood in every list like any
other, and whoever chose one got "Permission denied" from the kernel, in a container with all its
privileges. `hwmons()` marks them (`PwmOutput.read_only`): the Fans tab shows them without a
slider and says why, one note per chip, and the guided setup, the PWM test and Settings leave
them out with the same note, but for one that is in the settings already, which must be there to
be taken out. Where no fan can be chosen, the banner that asks for one goes once the drives are
chosen: they are measured and spun down without fans too. Found by the modes of the files, not by
the name of the driver: an `nct6687` of a newer kernel, or of the driver from outside it, can be
written and is offered. Both files count: `dme1737` and `f71805f` let `pwmN` be written only once
`pwmN_enable` says manual mode, so while the motherboard drives the fan `pwmN` alone would say
that it cannot be set. And not by `os.access`, which says yes to root: it goes by the
capabilities, while sysfs goes by the mode (tried on Linux 7.3, in a privileged container too).
Read in the source: we have no such motherboard. (2027-01-01)

**The files of a chip are looked for where its driver leaves them.** Most are in
`/sys/class/hwmon/hwmonN`. But some 30 drivers still register in the old way of the kernel
(`hwmon_device_register`, which warns in its log that it is deprecated): their `hwmonN` has only
the link `device`, and all the rest, the name of the chip first, is in the folder that it leads
to. Of fan chips, these are w83795 (the HP MicroServer N36L, N40L and N54L, Supermicro boards),
f71882fg, f71805f, w83627hf, w83792d, dme1737 and a few more: for the web UI they were chips
without a name and without a fan, and it said that a module might be missing. The guide of
hddfancontrol has such a path as its example (`/sys/class/hwmon/hwmon1/device/pwm2`), and with one
in `PWM` every variable was refused. `Hardware._folder` tells the two by the file `name`, as
libsensors does, and the path is the one that hddfancontrol knows, with `device/` in it. The chip
is the same by either path, so when a newer kernel registers its driver in the new way the fan is
found at its new path, like after a change of number. Rejected: the path of the device itself
(`/sys/devices/…/pwm1`), since only names of this shape may be written (`is_pwm_path`). Found with
the kernel's own dme1737 on a chip made by `i2c-stub` (Linux 7.3), and tried there with the image:
the fan was driven, tested and given back. The first chip of the simulated host is of such a driver.
(2027-01-01)

**What is wrong with a fan that the PWM test cannot measure is read from its own sensor.** With a
single speed sensor hddfancontrol says what it is; with more, as on nearly every motherboard, it
looks for the one that stops and starts with the output, and ends with "Unable to resolve fan RPM
sysfs path" for a fan that never stops, for one without a speed wire and for a connector with
nothing on it. The page then had nothing but `exit code 1`. That error comes with the output just
at 0 or at full speed, and the sensor of the same number turns at both, or at neither: else it
would be the one. So its speed at that moment tells. Where a board has its sensors in another order
it may be another fan's, and the advice is then that of a fan without a speed wire, which does no
harm. Tried with hddfancontrol 2.1.2 on the same chip. (2027-01-01)

**Read only when `/sys` is read only.** Nothing starts, and a red banner says so. Why:
an unprivileged container cannot write the fans; pretending it controls them would be
dangerous. (2026-11-16)

**The startup checks never hold up the start.** They run beside the sensor scan and
`Supervisor.start()` (`startup`, `checks_task`), in a daemon thread of their own
(`in_daemon_thread`). Why: they open every drive of `/dev` and every chosen PWM file,
and an `open()` on a dying drive can hang in the kernel for good; the fans come first,
and the checks only report. A daemon thread rather than `asyncio.to_thread`: a call
that never returns would otherwise hold a thread of the shared pool, which
`asyncio.run` waits for at exit. (2026-11-22)

**The start stops what already runs, instead of refusing changes until it ran.** The
first sensor scan can take minutes, and the page works meanwhile: the guided setup may
well be saved in that time. `Supervisor.start` then replaces what the save started. Why: it
used to start everything a second time over the first, which left a second hddfancontrol
and a second control loop that no later stop could reach. (2026-12-17)

**A fan that cannot be written raises an urgent alert.** A failed write was a line in the
log at every step, and the page went on showing the fan as controlled while it stood at
its last speed, next to drives that may get hot. Full speed cannot help: that is a write
too. Urgent like a missing chip, since the fan is just as little controlled, and only
after 120 s of failures: a single failed write is repaired by the next step, and must
not wake anybody. (2026-12-17)

**hd-idle ships with a change that counts all the I/O of a drive.** `packaging/hd-idle.patch`,
applied and tested at each build of the image, so in the tarball too. Why: 1.21, the latest
stable release (October 2023), does not see that a drive with partitions is in use when a
virtual machine has it whole, a common setup on Proxmox VE, nor when the I/O goes to an LVM
volume that is not the first one of the drive: it stopped such a drive once, even while it
was read, and never again after it woke up (hd-idle's issue 131). 1.22, a pre-release since
January 2026, solves only the first case. The counters of the drive itself solve both, but
from Linux 5.5 to 5.17 they also move with SMART commands, and a measured drive would never
sleep: on those kernels nothing changes. Checked on Linux 6.12 and 7.3 with fake SCSI
drives (`scsi_debug`) in eight layouts, with partitions, LVM, thin volumes and LUKS. To
drop when a release of hd-idle has it. (2026-12-24)

**A SAS drive goes in standby, and is not stopped.** With the command type `scsi`
hd-idle sends START STOP UNIT, which stops a drive for good unless a power condition
comes with it. Linux starts a stopped drive again only where the driver of the
controller asks for it (`allow_restart`): for SATA drives, for USB ones (`usb-storage`),
and for SAS ones with `libsas` and `smartpqi`, but not with `mpt3sas` (LSI and Broadcom,
the usual controller of a NAS), `megaraid_sas`, `hpsa` and `aacraid` (read in Linux
6.12). There the first access after the idle time was an I/O error, and so was every one
after it, which can throw the drive out of its pool. The documentation of hd-idle says
so and advises `-p 3`, and its users found the same (issues 92 and 122, with LSI
controllers). Rejected: `-p 3` for every drive, since Linux refuses a power condition
for a SATA drive, and a USB bridge may not know it; `allow_restart` set by the web UI,
since that start is a repair of the kernel, which holds up every drive of the
controller, and goes on to resets when the drive has not started within 10 seconds,
twice; a command type of its own for SAS, since those who had chosen `scsi`, as the page
advised, would have kept the errors. Tried on Linux 7.3 with `scsi_debug`: a drive that
hd-idle stopped gives an I/O error, and one with `allow_restart` is read. A drive that
refuses the standby, as `scsi_debug` does, goes on spinning, and hd-idle says so in the
log. The standby itself was not tried, nor any real SAS drive. (2026-12-26)

**Only drives are listed, and the guided setup does not tick those on USB.** `Hardware.drives`
goes by the name of the kernel (`sda`, `nvme0n1`). Why: udev gives a name in `/dev/disk/by-id` to
arrays (`md0`), to LVM and encrypted volumes (`dm-0`) and to optical drives (`sr0`) too. All of
them were listed, and the guided setup ticked each one that the kernel calls rotational: the
volumes of Proxmox VE on a hard drive, an array of OpenMediaVault, a DVD drive, and the memory
stick that Unraid starts from, since a stick on USB is rotational for the kernel. None of them has a
temperature. hddfancontrol ends at the first drive without one, so whoever went through the
guided setup without a second look had every fan at full speed. A stick cannot be told from a
hard drive in an enclosure, which may give its temperature: both are listed, and the user ticks
what is right. So it is for the volumes of a RAID controller, those of another host (iSCSI) and the
drives of a virtual machine, which are hard drives for the kernel too. They are on no bus that it
names, and their vendor is not `ATA`, which it gives to every SATA drive, also to one that such a
controller only passes on. A SAS drive that it passes on looks like a volume: it is ticked by hand.
Rejected: to ask each drive for its temperature in that step, as `answers.py`
does: with many drives it takes a minute, and a drive that sleeps does not say whether it has
one; to go by what `smartctl` says, which is another program than the one that measures. A drive
under multipath has only names that lead to its `dm-` device, which hddfancontrol never could
read: it is no longer listed either. The name of the LVM volume on a whole drive
(`lvm-pv-uuid-…`) comes last among those of the drive, since it goes with the volume. Tried with
the real programs on Linux 7.3, with a volume on a drive of `scsi_debug` and a memory stick made
of the kernel's USB gadget. (2027-01-01)

**`auto` is a command type of its own, and `ata` stays the usual one.** Why `auto`: a SAS
drive knows no ATA command, so with `ata` it never slept, and the guided setup did not say
so. One command for all of the drives is no answer where there are SATA drives too: behind a
SAS controller, which translates for them, one that is stopped with a SCSI command can
answer "not ready" until somebody starts it (mpt2sas, on the [list of
Linux](https://lore.kernel.org/all/4FFB5A0F.30400@farcaster.org/T/), 2012). hd-idle takes a
command for each drive. Why `ata` does not simply do the same: after an update the SAS
drives of those who have `ata` now would begin to go to sleep, and nobody chose that. So
only the guided setup writes `auto`, and only when there is a SAS drive among the chosen
ones: a version up to 0.17.0 does not know the word, and would refuse the whole file after a
step back. (2026-12-27)

**hddfancontrol ships with a change that lets it go on while a SAS drive sleeps.**
`packaging/hddfancontrol.patch`, applied at each build of the image, so in the tarball
too. Why: `sdparm --command=ready` exits with 2 for a drive that is not ready (in 1.10
and in 1.12), and hddfancontrol 2.1.2 wants 0, also in its own test. A real SAS drive
answers in the same words as a fake one once it is stopped (hddfancontrol's issue 67,
where nobody looked at the exit status). With a SAS hard drive that hd-idle had stopped,
the image published until then measured nothing any more after five checks, and every
fan ran at full speed, with an alert, for as long as that drive slept. Rejected: to
leave a sleeping drive out of hddfancontrol, since each change of its drives restarts
it, and nobody would tell when the drive wakes up; a change to sdparm, whose exit status
is right. The tests of hddfancontrol, with the new cases, pass, but not in the image
build: under the emulation of arm64 they would take too long. Tried on a VM with two
hard drives of `scsi_debug`, one of them stopped: the other one is measured on, also by
a hddfancontrol that starts meanwhile, and the first one again when it is awake. To drop
when a release of hddfancontrol has it. (2026-12-26)

**A fan chip without a driver is a note in the Fans tab, shown only when nothing reads
the chip.** Why: a motherboard with two fan chips showed three outputs at 0 RPM and no
reason, while the BIOS showed every fan (issue 21); the scan had seen the other chip and
dropped it. It is a note and not a banner because whoever reads it cannot fix it: the
driver comes with the kernel. sensors-detect alone cannot tell, since its table is fixed
and says `to-be-written` also when a newer kernel, or a driver from elsewhere, reads the
chip. So a chip counts only when no hwmon device is at its address. A chip newer than the
table comes with an ID and no address: an ITE one is looked for by its hwmon name, which
follows the ID (`it8688`, with `it87952` for 0x8695; the driver from outside the kernel adds
the model of the motherboard, `it8689_90080909`), and the IT8883 (0x8883), a bridge
without sensors, is left out. Of the other families nothing is said, because the kernel
may read a chip that sensors-detect does not know: only the support request has them, but
for those of `_NEWER_CHIPS` (the next entry). A chip of the SMBus, told by a few registers,
and the interface of a BMC (`IPMI BMC KCS`, also `to-be-written`) are never named.
(2026-12-24)

**The driver that may know a chip is tried when sensors-detect names none.** Its version
3.6.2 is of January 2024, and does not know the Nuvoton NCT6799D and its sisters (NCT6796D-S,
NCT6701D), which many motherboards of ASUS and ASRock have since 2022: it prints `Found unknown
chip with ID 0xd806` and names no driver, while `nct6775` drives them since Linux 6.5
(lm-sensors [462](https://github.com/lm-sensors/lm-sensors/issues/462) and
[544](https://github.com/lm-sensors/lm-sensors/issues/544)). So nobody loaded that driver,
and the page said that there was no fan. It says `to-be-written` for the ITE IT8613E of many
small NAS (UGREEN DXP4800, TerraMaster F4-424 Pro), which `it87` drives since Linux 7.4, and
[outside the kernel](https://github.com/frankcrawford/it87) for longer; there the **Fans** tab
said that the kernel had no driver, whichever it was. Now, after sensors-detect, the scan loads
the driver that may know each chip that nothing in hwmon reads (`_try_drivers`):

- for any ITE chip, `it87`: it learns new ones in many releases, and the one from outside
  the kernel has the same name;
- for the others, the driver in `_NEWER_CHIPS`, by the ID: the NCT6799D and its sisters, the
  NCT6686D (`nct6683`, Linux 5.13), and the Fintek F71858AD (6.0), F81966 (5.17) and F81968
  (7.0), all of `f71882fg`.

These drivers read the ID of the chip before anything else, as sensors-detect did a moment
before. One that does not know it answers `No such device`, and then the kernel has no driver:
the note of the Fans tab says so. A module that cannot be loaded gets its banner like any
other, but not `it87`: most kernels do not know those chips, and a banner would ask for good to
load a module that does not help, so only the log says it. With `Device or resource busy` it
has found its chip, and ACPI keeps it: the banner is right. Rejected: to try `nct6775` and
`nct6683` for every unknown chip of their family, since nobody could tell which one to load on
the host when the container cannot; to wait for a newer sensors-detect, whose development
version has the NCT6799D since April 2026, but not the others. Tried with the real modprobe on a
VM, which has none of these chips, never with one of them. (2027-01-01)

That is the version of the image. A bare metal install, when its scan is turned on, runs the one of
its distribution, which is still 3.6.0, of 2019, in Debian 12 and so in Proxmox VE 8 and
OpenMediaVault 7, in Ubuntu 24.04, in Rocky Linux 9 and in Fedora 45. The tables of the two,
compared line by line, differ for two chips that matter here. 3.6.0 does not know the NCT6687D of
many MSI boards (`Found unknown chip with ID 0xd592`), which `nct6683` reads since Linux 5.11: it is
in `_NEWER_CHIPS` too. For the NCT6775F and its sisters, of the boards of 2010 to 2012, it names
`w83627ehf`, which gave them up in Linux 5.6: the module answered `No such device`, and a banner
asked for good to load it on the host. They have been in `nct6775` since 3.10, as 3.6.2 says, so
that name takes the place of the other (`_MOVED_CHIP`). Tried with the two real scripts, on a model
of the ports with each chip. (2027-01-02)

**The embedded controller of a NAS is named, as long as the host shows no fan output.**
(`_CONTROLLERS` in `sensors.py`.) On many QNAP NAS (ITE IT8528), on the Minisforum N5 (IT5571), on
the ZimaCube and on some mini PCs (IT5570) no fan chip drives the fans but a small computer with a
program of the maker. sensors-detect says `Found unknown chip with ID 0x5571`, and the page said
that there was no fan output, maybe for a module that was not loaded. No driver of Linux reads these
controllers, and none will read them all, since each maker keeps other things at other places: the
drivers that people write refuse, or should, every machine but one. So `it87` is not tried, and the
README names those drivers. Once one is loaded nothing tells that it reads the controller, since its
hwmon name is its own: so the note is there only while the host has no fan output at all. A board
with a fan chip too, as the UGREEN iDX6011 (IT8622E and IT5571), says nothing of its controller.
Their code takes the fans and gives them back as ours asks (1 in `pwmN_enable` for manual, 2 for
automatic): read, never tried. Rejected: every ID that looks like one of these, mostly of
laptops, whose fans nobody would drive from here. (2027-01-01)

**On a Gigabyte motherboard the driver `it87` looks for the fan chips, not sensors-detect.**
Is it safe to run `sensors-detect --auto` at every start there? No. Many of these
motherboards have a second Super I/O chip at 0x4e (IT8790E, IT8792E or IT8795E, IT87952E),
which the BIOS leaves in configuration mode. sensors-detect takes it out of that mode,
before and after its probe (`exit_superio`; the development version does too). The reasons:

- The kernel driver avoids that on purpose for these chips (`FEAT_NOCONF`; commits
  [4119693bd260](https://github.com/torvalds/linux/commit/4119693bd260),
  [ff9dedd2da87](https://github.com/torvalds/linux/commit/ff9dedd2da87) and
  [e58095cfc556](https://github.com/torvalds/linux/commit/e58095cfc556)): it can hang the
  system or cut off the chip, and make the accesses to the first chip fail.
- It happens. On the recent motherboards the chip is behind a bridge (IT8883), which answers
  in its place when somebody opens the configuration mode again: then no driver finds the
  chip, and its fans are gone. On an X670E AORUS MASTER the chip answered before a run of
  sensors-detect, and no longer after it (issue
  [15](https://github.com/frankcrawford/it87/issues/15) of `it87`, the driver outside the
  kernel). The state can outlive a reboot, and then the BIOS cannot set the chip up either,
  until the power is cut
  ([it87 100](https://github.com/frankcrawford/it87/pull/100)). The developers of the
  driver, the author of those commits among them, call it a known issue and tell people not
  to run sensors-detect ([it87 51](https://github.com/frankcrawford/it87/issues/51),
  [60](https://github.com/frankcrawford/it87/issues/60),
  [64](https://github.com/frankcrawford/it87/issues/64),
  [93](https://github.com/frankcrawford/it87/issues/93) and
  [149](https://github.com/frankcrawford/it87/issues/149)).
- One run is enough, and the worst moment is the first start after a boot. On a B650E AORUS
  MASTER a program that was already reading the chip went on
  ([LibreHardwareMonitor 2659](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/pull/2659));
  it is the driver loaded afterwards that does not find it, and since Linux 6.10 it does not
  put the chip back in its mode.

So on the motherboards of "Gigabyte Technology Co., Ltd." the scan loads `it87` first: their
fan chips are ITE's, and since Linux 6.10 that driver reads the ID without changing the
mode. When it has a chip in hwmon, sensors-detect has nothing to add: its table even lacks
chips that the driver reads, such as the IT87952E. When the module cannot be loaded, a banner
asks to load it on the host, and nothing is probed. When the driver finds no chip it knows,
there is no second chip left to block, since it knows all three: sensors-detect runs, and
names the chip without a driver. When only the second chip has a driver (issue 21), the note
of the Fans tab says that there is another, without its model. What is given up is that model,
and the sensors of the SMBus that sensors-detect could also name.

An older kernel gains less: up to Linux 6.9 the driver itself opens the configuration mode
before it reads the ID, which hides a chip behind the bridge
([it87 11](https://github.com/frankcrawford/it87/issues/11)), and up to 6.2 it also takes the
second chips of the older motherboards out of it.

For any other maker sensors-detect runs as before, but not once a second chip is in hwmon:
every report of these chips that names the maker is of a Gigabyte motherboard, and so is
every one that LibreHardwareMonitor lists with them, each next to a first chip. The same
bridge is on an AAEON ([it87 117](https://github.com/frankcrawford/it87/issues/117)), and on
some ASUS according to the driver's developers
([it87 153](https://github.com/frankcrawford/it87/pull/153)); nothing is known of a fan chip
behind it there, so nothing was done for them.

Rejected: leaving it as it was; running it once and remembering the result for the
motherboard and the kernel, since the first run does the harm already, and the driver tells
at every start which chips it reads; skipping it only when a second chip is in hwmon, since
the harm is done before the driver is loaded; reading the ID of the first chip ourselves, or
shipping a changed sensors-detect, since code that writes to the ports as root would have to
be tried on such a motherboard, and we have none. For the same reason the choice was checked
only by running the real sensors-detect 3.6.2 in front of a model of the two chips, made
from those reports: after it the driver no longer finds a chip behind the bridge, and
without it the driver always does. (2026-12-24)

## Data

**History and SMART summaries in SQLite.** Why: one file, no server, queries that
average into a fixed number of points, so a chart of a year is as light for the page as
one of an hour. (2026-11-16)

**The history is written as often as the user likes** (`history_write_s`, from 30 s, the
default, to an hour). The samples are taken every 30 s as before and wait in memory; then they
are written together. Why: a write changes a page of every series, so it costs the disk nearly
the same with one sample as with ten. With 8 drives and 6 fans that is 400 MB a day, and six
times less when written every 5 minutes. An SSD does not feel it, but a USB stick or an SD
card, from which many small servers run, wears out. Taking fewer samples would spare the disk
too, but the charts, the highest temperature of the summary and the wear of the fans would
lose by it. The samples that wait are not merged into the answers: whoever reads writes them
first, so that there is one place to read from, and nothing can tell them apart. (2026-12-27)

**A drive that always says 0 °C is told, and the fans are left alone** (alert `drive_no_temp`).
Why: that is what smartctl says of the volume of a RAID card (Dell PERC, LSI MegaRAID and HP
among them, in the outputs that their owners posted) and of some USB enclosures and sticks, and
hddfancontrol takes it as it is. For the fans that is a cold drive: when they follow no other,
they stay at their minimum for good, and nothing said so. Full speed, as for a drive that is
gone, would be safe but wrong: that drive never had a temperature, so the fans would run at full
speed for ever, in a machine that has worked like that for months, after an update. Only its
owner knows what else tells how hot that drive is: the alert says to take it out of the drives
that control the fans, or to add a sensor with a range. A reading of 0 alone proves nothing in a
cold garage, so one of any other value, ever since the start, rules it out. The alert waits 2
minutes and not longer, so that a note taken on it holds over a restart (`NOTE_GRACE_S`).
(2026-12-27)

**The CSV of the history is sent while it is read, one series at a time.** The gateway
passes it on in pieces too. Why: both processes built it whole. With 8 drives and 6 fans,
a month (27 MB of text) took the core from 51 to 255 MB and the gateway from 59 to 109,
past the 256 MB of `docker-compose.yml` and the 192 MB of the systemd unit: the kernel
killed the core, which drives the fans, because of a download. Now it takes 20 MB. An
error in the middle can only close the connection, since the answer has begun: the
browser then reports a download that failed. (2026-12-25)

**The alerts go out without the database.** Its calls are made in a thread of its own
(`storage.DiskThread`), for which nobody waits longer than `PATIENCE_S` (30 s), and an
error of the database leaves out only what needs it. Why: the disk of `/config` stops
answering when drives are in trouble, and that is when an alert matters most. The sample
that was being written then kept the lock of the history, and everything that reads or
writes it waited: the page, and the loop that raises the alerts. Seen in a VM whose
`/config` was made to hang: the fans went to full speed after two minutes, and the
message that says so left only once the disk was back; now it leaves at the next look. A
damaged table of SMART data kept every alert from being updated in the same way. It
takes the programs started from a thread, the texts read at the start and the log
written by a thread, all of the same day: as long as the monitor waited for the database
it never got to those, and with the image of the container on the same disk it would now
have stopped the event loop there. Tried with both on one disk that hangs. Why 30 s: the
drives of a sleeping pool may need 20 s to spin up. A call that is given up too early
costs a line in the log: what it had to write is written all the same. The longest one,
to delete a drive with a year of samples, takes under a second on a fast processor, and
may take `LONG_PATIENCE_S` (120 s). The write of a setting or a name waits for as long
as the disk does, instead: given up, and then done by the disk hours later, it would
come into force at the next start, after the page had said that it failed. (2026-12-25)

**Where memory cannot be shared, the history is the web UI's alone.** WAL keeps an index in a
file that each program with the database open maps in its memory. mergerfs without its cache
of files (`cache.files=off`, usual on OpenMediaVault) and others on FUSE cannot do that, and
SQLite gives an I/O error at every use: there was no history at all, nor anything else that
the database keeps. After such an error it is opened once more with `locking_mode=EXCLUSIVE`,
which keeps the index in the memory of the core. Only there, because nobody else can look
into the file meanwhile. (2026-12-26)

**Only a file that is no history is set aside.** SQLite says why it cannot open a file
(`sqlite_errorcode`). Damaged, no database, or with tables of something else: it never will be
one, and it is renamed. Anything else is about the disk or about somebody who has the file
open, and may be over a minute later. Why: every error at the start counted as corrupt. On a
disk that was full a healthy history was renamed, a new one could not be made, and the next
start renamed what was left of that. The files are still there for whoever looks for them,
but the page began from nothing, and so did the notes on the alerts. (2026-12-26)

**A damaged history is mended by copying what can be read of it.** Why: the web UI set aside a
file that SQLite could not open, and nothing else. With one damaged page further in, of 784 in
the trial, the file opened, and then every chart that reached that page failed, and the hourly
purge with it, for good: the answer was to delete the file by hand, with all of the history. Now
it is set aside and what can be read goes on in a new one. In 630 trials with damage at random
places one page cost 0.3 % of the samples as a rule and 4 % at most, and everything worked
again; of a file that was cut short little is left, unless only its end is missing. A page that
only leads to others costs more: in a month of 12 series, 17 of 6,800 pages cost two to four
weeks of one series or of two, and one costs every sample. Rejected: `VACUUM` and `REINDEX`,
which stop at the first page that they cannot read; the `.recover` of the program `sqlite3`,
which finds what such a page led to as well, but is not in Python, and would be one more program
to carry; `PRAGMA integrity_check` at each start, which reads the whole file, 600 MB for a year.
The new file takes the notes on the alerts at once, or those that were hidden would come back at
that start, and the samples later, because the fans must not wait for them. SQLite does not see
a few bytes that changed within a page: what cannot be a sample is left out, and a drive whose
SMART data makes no sense is read again. (2026-12-27)

**A SMART reading counts also when it cannot be saved.** It is kept in memory until the
next one. Why: the alerts and the page went by `history.db` alone. With a full `/config`
the first drive whose reading could not be saved ended the round: the others were not
read, and a drive that began to fail raised no alert, for as long as the disk was full.
(2026-12-25)

**A notification that cannot be delivered is tried again for a day.** Why: it was logged and
lost, and an alert is sent only once. After a power cut the NAS is up minutes before the
router and the line, and what did not survive the cut, a drive or a fan, is told in its first
minute. Why a day: the line may take hours, and a dead drive is still news then; what is over
by then goes out together with the message that says so. The time in front of a late one
tells the two apart. Why in order, one at a time: the server is down for all of them, and an
"over" before its alert would be read the wrong way round. (2026-12-26)

**A notification that may have arrived is not sent all day.** Only one that did not leave, or
that the server says it cannot take now, is. Why: some webhooks work, and never answer (a
Node-RED flow without its HTTP response node), or answer with an error after the message went
on (ntfy, when it cannot keep it on a full disk), and a server whose disk sleeps answers too
late. Tried again for a day, each message would come some fifty times, and the others would
wait behind it until the day after, a hot drive too; 0.17.0 sent each of them once. The
connection that is closed without an answer is in between, and gets three tries: a script may
do so after it took the message, and Docker does for a container whose program is not ready
yet, which after a power cut may well be that of ntfy on the same NAS. (2026-12-26)

**A drive that is gone keeps its last SMART data.** It is not read while it is not there. Why:
the reading failed, as it had to, and the error was saved over the data: what a drive that
died had said last was gone six hours later, and **Archive** kept the error. (2026-12-26)

**What has run counts as run, also when that cannot be saved.** The times of the last
summary and of the last self-tests are kept in memory until `history.db` takes them.
Why: they were only written there, after the summary was sent or the test started. With
a full `/config` the write failed, and at the next look the summary was due again: a
message every 30 seconds until somebody made room, and one short self-test after the
other for three hours. Not saved before, instead: then a full disk would mean no summary
at all, and a sleeping drive, which is tried again every minute, would lose its test. A
restart with the disk still full sends that summary once more. (2026-12-25)

**Drives are recorded under a stable `/dev/disk/by-id` name (`wwn-` first), never
`sdX`.** Why: `sdX` names can change at a reboot and would mix two drives' histories.
(2026-11-16)

**The temperature log is in memory.** (`storage.memory_dir`; in `/config` only on a host without
a tmpfs.) Why: hddfancontrol writes a line at every measure, for ever, and nobody needs one of
them after the next. In `/config` it was 56 MB of writes a day, which kept the disk awake and
wore out a USB stick whatever `HISTORY_WRITE_S` said; and it was the only thing that the control
of the fans needed of that disk. When it was full, hddfancontrol ended, and when it did not
answer, it hung: every fan went to full speed, with all the drives cool. Now they follow the
drives, and the page says that nothing is saved. It costs 256 KB of memory at most
(`TEMP_LOG_ROOM`), since the core empties the log once it has read the last line. The kernel is
asked what is in memory (`/proc/self/mountinfo`), because a name says nothing: without
`--tmpfs /tmp`, the `/tmp` of a container is on the disk of the images. Docker gives every
container `/dev/shm`, so there is a place nearly everywhere. Rejected: a pipe in the place of the
file, because at each change of day hddfancontrol reads its log to compress it, and would wait
for ever; the lines on its stdout, which are for people and have no fixed form. (2026-12-27)

**hddfancontrol keeps one old temperature log.** (`--temp-log-max-files 1`; the older ones
are deleted.) Why: without a limit it kept one file for each day, for ever, and nobody reads
them: the history is in SQLite. And it numbers them from the newest: at each change of day it
renames them all, one by one, and exits when a number is missing, because one was deleted by
hand or the power went out in the middle. It then exits at every new start too, before it
writes a sample, so the fans stay at full speed until somebody empties the folder (seen with
hddfancontrol 2.1.2). With one file it renames nothing. The option is as old as `--temp-log`
(2.1.0). (2026-12-25)

**A drive that slept at a SMART reading is read once it works.** (`read_woken_drives`.) The
readings are at fixed hours, every 6 by default, and leave a sleeping drive alone. One that is
used for an hour a night, as a backup drive, slept at all of them: it was never read again
after the start of the web UI, and would have failed unseen. Now what it has read and written,
which the kernel counts, tells that it woke up. Rejected: to wake it after some readings missed,
as smartd can, since nothing here may wake a drive; to ask every minute whether it sleeps,
which is a program each time for what a counter says. 32 KiB and not the first sector, since
Linux 5.5 to 5.17 counts also the commands that ask. (2027-01-01)

**SMART with `-n standby`.** Why: reading SMART must never be the reason a drive spins
up. A sleeping drive keeps its previous data. (2026-11-16)

**An attribute is what smartctl calls it, not its number.** (`_counted` of `smart.py`.) The
numbers of the SMART attributes have no standard, and the web UI went by them alone: 199 was
always the CRC errors. Read with the outputs of about 300 models of drives that other projects
publish, three kinds of drives got warnings for nothing. The OCZ Vector and Vertex 450 keep the
gigabytes that they have read and written in 198 and 199: thousands of errors, more at each
reading, so the alert came back every day. Old drives of Fujitsu and Hitachi keep other
numbers in the upper bytes of 5 and 196: smartctl prints `0 (2000 0)` and the page said
8589934592000 reallocated sectors. The Crucial MX500 shows one pending sector now and then, and
none a moment later: smartmontools knows (`MX500: May flip 0 <> 1` in its
[drive database](https://github.com/smartmontools/smartmontools/blob/v8.0/drivedb/drivedb.h)),
and has called the attribute `Current_Pending_ECC_Cnt`, or `Bogus_Current_Pend_Sect`. So the
name given by that database decides (`_OTHER_MEANING`, from every name that it gives to the
numbers we watch), and the count is the number that smartctl prints. A name that we do not
know still counts: a false alarm is better than a silence. Rejected: a list of models of our
own, since smartctl has one that grows. (2027-01-01)

**The errors of a SAS drive count as those of a SATA one.** (`_scsi_counters` of `smart.py`.) It
has no attributes, and the web UI went by them alone: a drive with 773 grown defects, or with 39
errors that it could not correct, was OK until the drive itself said that it was failing, which
comes late or never, and a self-test that failed was told nowhere. smartctl gives the numbers
with the command that we run already. They go under the names of the attributes that count the same
thing (reallocated sectors, reported uncorrectable errors, wear), so the page, the alerts, the
trend and the failure rate had them without a word more in eleven languages. Backblaze's tables
are of SATA drives, but a sector put aside is the same thing in both, and they are used as a
ratio only. A drive with old errors gets its warning at the first reading after the update: one
takes note of it, and it shows again when there are more. Rejected: names of their own, which
Backblaze's tables do not have; `smartctl -x`, for the defects that wait, which few drives
count and which costs each of them more commands; the counters of a drive on USB, where the
enclosure answers zero for a drive that it hides. Tried on the outputs of some 40 real drives,
never on one of ours. (2027-01-01)

**sdparm says whether a SAS drive that is not ready only sleeps.** Of a SAS drive that
was stopped, or a USB enclosure without ATA commands, smartctl gives up with "device is
NOT READY (e.g. spun down, busy)", in its text and in no message of its JSON: every
reading of a sleeping drive was an alert, without a reason. Why sdparm: smartctl says
the same of a drive that cannot start any more, and that one must not pass for asleep,
for good and in silence. The additional sense tells them apart, and hddfancontrol needs
sdparm for these drives anyway. Tried with smartctl 7.5, sdparm 1.12 and a drive of
`scsi_debug`: awake, stopped, and with the sense of a broken one. Not tried on a real
SAS drive. (2026-12-26)

**A drive that runs a self-test is not spun down.** Why: a long test takes hours and does
no I/O that hd-idle could see, so with the default spin-down time (600 s) the drive was
stopped a few minutes into it, which interrupts the test (hd-idle's issue 126). hd-idle
takes its drives when it starts, so it is started again without the drive, and with it
when the test is over; hddfancontrol and the fans go on. The state of the test comes from
the drive, read every 5 minutes, and not from an estimate of its length: a test waits for
other I/O, and one of a 30 TB drive takes more than a day. After three days it does not
count any more, because some old drives say forever that a test is running. (2026-12-24)

**The temperature of a drivetemp chip is listed, never read.** `hwmons()` lists the
inputs of a `drivetemp` chip (`_NO_READ_CHIPS`) with their path and label, and no
value. Why: the kernel answers each read of its `temp*_input` with a SMART command to
the drive, without looking whether it sleeps; its documentation says this may reset
the spin-down timer. The page and the monitor read the hwmon chips every few seconds,
so a drive could never spin down. The drive temperatures come from hddfancontrol, which
checks first whether a drive sleeps. The inputs stay in the list, so a setting that
names one is still shown. (2026-11-21)

**The values of a card that the kernel has put to sleep are not read either.** Before the
fans and the temperatures of a hwmon device on PCI, `hwmons()` reads `power/runtime_status` of
the card, and lists them without a value while that says `suspended` or `suspending`
(`_asleep`). Why: an AMD graphics card that nothing uses is put to sleep after a few seconds,
and up to Linux 6.12 (the kernel of TrueNAS 25 and Debian 13) a read of its `pwm1`,
`fan1_input` or `temp1_input` wakes it up (`pm_runtime_get_sync` in `amdgpu_pm.c`; from 6.13
on it answers `EPERM` instead). The monitor reads the fans of every chip every
`RECORD_PERIOD` (30 s), so such a card was woken thousands of times a day: more power, and as
many wake-ups in the log of the kernel. Only cards on PCI count. The fan chips of a motherboard
and the fan controllers on USB know no such sleep (they say `unsupported`), and for other drivers
the word means something else: to `gpio-fan`, the fan of many small boards, `suspended` is a fan at
speed 0, which would have shown no value just when it stands still. Read in the source, and tried
on fake files: we have no such card. (2027-01-01)

**The temperature limits a drive reports (SCT) are a hint, never applied.** Why: some
drives (Seagate Exos) report 40 °C, far under their datasheet; applying it would run the
fans flat out. (0.7.0, 2026-11-17)

**Every schedule is a cron expression in local time.** Why: one way to say "when" for
SMART reads, self-tests, summaries and quiet hours, with a preview and a composer in
the page for those who do not write cron. (0.7.0, 2026-11-17)

**Files of `/config` are written atomically, mode 0600.** Why: a power cut must never
leave an empty settings file, and only root needs to read them. A corrupt
`history.db` is set aside instead of stopping the start. (2026-11-17)

**A drive that is gone is archived or deleted from the Drives tab, never by itself.**
Archiving keeps its last SMART data and its history and stops its reads and alerts;
deleting drops all it left (SMART data, series under all its names, notes, labels, bay).
Why: a drive can be gone for a while (a cable, a controller reset) or for good, and
only the user knows which; keeping the data of a dead drive is worth something (its
last SMART, for a warranty claim), as in Scrutiny. A drive that drives the fans is
refused: if it came back while archived, the fans would not follow its temperature.
The change restarts nothing, since only the monitor reads `monitor_drives`. (2026-11-21)

**The permissions and devices are checked once at start, and only reported.** Why: a
container without a device, a capability or a writable volume starts anyway and fails
one feature at a time, far from the cause ("permission denied" from smartctl). Each
problem is named in the log and in a banner with what to do. Nothing is fixed by
itself: the fixes (privileged, a device, a volume) are the user's, and `/config`
already gets its owner and mode at start (`tighten_config`). (2026-11-21)

**The SMART counters are kept once a day, for the life of the drive.** Why: a growing
count (pending sectors, reallocations) says more than any single value, as Scrutiny
shows; one row per counter per day stays small for years, so it is not cut at
`history_days`. Only the counters are kept, not the whole attribute table. (2026-11-21)

**Risk from Backblaze's failure rates, life as a labelled estimate.** Why: a raw count
says little to most users ("2 pending sectors"); the annual failure rate of drives
with that count (Backblaze's data) says how serious it is. The table and limits
(tabulated by the Scrutiny project, MIT License) are taken as they are rather than tuned by
hand. Remaining life is only measurable for SSD/NVMe (their own wear); for hard drives
it is a range from a 5–7 year service life, cut by the risk, and the page says it is
an estimate. A growing critical counter counts more than its size. (2026-11-21)

**Failure risk as the statistics of today's drives, life as a chance, in seven colours.**
The first model took Scrutiny's table of Backblaze rates as absolute rates and gave hard
drives 5–7 years less their age: a healthy six-year-old drive showed "medium risk,
5.5 % a year" (the rate of a clean count of spin retries in an older fleet) and "0–0.5
years left", which frightened for nothing. Backblaze's 2025 data say today's drives fail
at about 1.36 % a year until late in life (4.25 % at 10 years). So the rate now comes
from the drive's age (`AGE_AFR`), and the table only says how many times a count raises
it against a clean drive. A hard drive's life is the chance it still works in 1, 3 and
5 years, which is what the statistics can say, instead of a number of years they cannot;
seven colour bands from green to red replace three levels, so a small count looks small.
Why: an estimate that scares owners of healthy drives teaches them to ignore it; one
that matches the fleet's numbers keeps red for drives that need it. (2026-11-27)

**The statistics of hard drives are for hard drives.** (`ssd`.) Backblaze's tables are of a fleet
of hard drives, and we used them for SATA SSDs too: five blocks put aside, which an SSD does as it
wears, made "4.1 % a year, 3× an average drive". Scrutiny, where the table comes from, has stopped
using it for SSDs as well ([1170](https://github.com/AnalogJ/scrutiny/issues/1170), December 2026).
An SSD now goes by what it reports, as NVMe drives did already: no warning, or a problem, without a
number. A drive that does not say how fast it turns counts as a hard drive, since an old one may not
say it. Rejected: the wear of a SATA SSD from `endurance_used` of smartctl 7.5, which is a guess
from an attribute that each maker fills in its own way: a wrong one would call a good drive worn
out. (2027-01-01)

**Nothing is deleted while `settings.json` is broken.** The hourly `tidy` skips `purge`
and `forget_smart` while the store reports an error (`Monitor(settings_ok=...)`) and
keeps the by-id names only. Why: the environment that stands in for a broken file may
monitor other drives and keep fewer days; a mistake in a file can be fixed, but the
SMART trend of a drive deleted in the meantime cannot come back. (2026-11-22)

**SMART data follows a drive to another name of its own.** It is kept under the name that the
settings have, and a drive has several: with another one chosen in the **Settings** tab the data
of the old name was that of a drive that nobody monitors, and went at the next hour, with months
of trend that cannot be read again. So the data is looked for under every by-id name of the drive
before anything is deleted (`Monitor._take_over`). Rejected: to keep it under one name for good,
`wwn-` first, as the temperatures are. The settings, the alerts and the archive all go by the
name of the settings, and what is stored now would have to be moved all the same. (2027-01-01)

**A change of the monitored drives is refused while `settings.json` is broken.**
`Supervisor.set_monitor_drives` raises `SettingsBroken` and the API answers 409
`settings_broken`. Why: the settings in force are then the environment's; saving them
with one drive more or less would replace the user's file, which only needed a fix.
Settings → Save (or Reset) is the way out, and it shows what will be saved. (2026-11-22)

**The requests that change the settings, or what becomes of a drive, wait for each other.** To
save, import or reset the settings and to archive, restore or delete a drive are each some
steps in several places: the settings, the marks of the archived drives, the names, the bays.
The lock of the supervisor covers the settings alone. A drive archived while settings were
being saved, which takes seconds, got its mark, and then the save, which had just put a list
with that drive in force, took the mark off (what is monitored is not archived). It was neither
monitored nor archived then: gone from the page, with an answer that all was well, and
`forget_smart` deleted its data at the next hour. Now one lock covers each of these requests
whole (`_one_at_a_time` of `web.py`). A second tap would then come to a drive that is archived
already, and be told that there is no such drive: the page keeps the buttons of a drive off
until the answer. Rejected: a look at the end that puts things right, since each pair of
requests needs another one. Found by sending every pair of requests to the simulated host, the
second at every step of the first: what is left must be what one after the other leaves. In 14
pairs out of 484 it was not. (2026-12-31)

**After a start, the notes on alerts wait for their alert.** A note ends with its alert,
but the first look after a start comes before the first temperatures and the fan wear
check: it took those alerts for over, deleted their notes, and the alerts the user had
hidden showed again at every restart. The notes of the run before are now kept for
`NOTE_GRACE_S` (600 s). Why a time and not for good: a problem solved while the web UI
was off must be shown when it comes back. (2026-12-17)

**A note on an alert follows the drive, not its letter.** The note held the name shown
in the alert (`ST4000VN006 (sda)`), so a boot that changed the letters showed every
hidden SMART alert again. The name is now left out when the alert is kept under a
`/dev/disk/by-id` path, and the hot alert is kept under that path too. For a drive known
only as `/dev/sdX` the name stays in. Why: there the letter is all there is, and a note
must never hide the alert of another drive. (2026-12-17)

**No sample yet is not a drive that cooled down.** Each start of hddfancontrol hides the
samples of the run before (`TempLog.fence`), so a save of the settings ended the alert of
a hot drive, sent "over", and raised it again a minute later. The alert now waits for the
next sample, until the last one is `FRESH_SAMPLE_SECONDS` (600 s) old. Why not for good:
without temperatures for that long the alert would say something nobody measured; the
safety alert covers that case. (2026-12-17) With an interval of more than ten minutes every
sample got that old before the next one, and the alert ended and began again each time. Now
it also has to be older than `FRESH_SAMPLE_INTERVALS` (3) intervals, as many as the fans go
by it. (2026-12-26)

**Nobody is called for what is only late at a start.** The first look comes a second after the
start. At a boot some drives may still be on their way then (a controller with many of them, one
after the other), or the module of a fan chip that a script loads: an urgent message said that
they were gone, and the next one, a minute later, that they were back. Whoever gets those at
every boot stops reading them. Now what is missing counts from `LATE_SECONDS` (2 min) after the
start, two looks of the supervisor (`PLACE_PERIOD`). Why this is safe: the fans that need it run
at full speed meanwhile, and the log and the page say at once what is not there. Only after a
start: a drive that goes later is told at the next look. (2026-12-31)

**A restart does not send again what was taken note of, unless it is urgent.** Why: the
user already knows of a SMART warning or a worn fan, and an update of the image must not
repeat it; but after a start the web UI cannot tell a drive that stayed hot from one that
is hot again, and a message too many costs less than a missed one. (2026-12-17)

**The fans seen turning are remembered across restarts.** A fan is reported stalled only if
it turned once, since an output without a speed sensor always reads 0 RPM. That was kept
in memory: a fan that died with the NAS off, or before an update of the web UI, never
raised an alert. It is now a list in `meta`, by the chip and the output. Not taken from
the RPM history: that expires after `history_days`, and it is kept by path, which can
belong to another fan after a boot. A fan taken out of the settings leaves the list, so
choosing the output again (another fan may be on it) starts afresh. (2026-12-17)

**The quotes around the value of a variable do not count.** `_plain_environment` takes them off
at the start of the core, for the programs that it starts too (`TZ`). Why: a list in the YAML,
as that of the example, leaves them in the value (`- ENABLE_TLS="true"`), and many write them
there. `DRIVES` or `PWM` were refused then, with a banner; but for a flag whatever is no word
for true is false, so HTTPS was off, the fan chips were not looked for, and nothing said so. Now
a flag that is neither true nor false is told in the log as well (`env_flag`); it still counts as
false, since `LOAD_SENSOR_MODULES=never` must not begin to load modules. The username and the
password keep their quotes, as they may have some: to take them off could keep out who logs in
with them today. The log warns of them at the start (`QUOTED_VARIABLES`). (2027-01-01)

## Security

**Privilege separation: a root core on a Unix socket, an unprivileged gateway on the
port.** Why: the container must be privileged, so the process the network reaches
must not be root. Never weakened; see [security.md](security.md). (0.8.0, 2026-11-17)

**The log echo never waits.** `LogBuffer` writes stdout from a thread with a queue of
`ECHO_QUEUE` lines, dropping lines from stdout (never from the buffer) when it is
full, and the fan controller writes the fans before it logs and ignores a log that
fails. Why: `print` ran on the event loop, next to the failsafe: a stdout that blocks
(a log FIFO nobody reads) froze every safety rule, and one that fails
(`BrokenPipeError`) killed the control loop between a failure and full speed. A line
missing in `docker logs` is a small price; it stays in the **Logs** tab.
(2026-11-20) What the modules log on stderr, errors for the most part, goes the same way
now (`echo.py`). Why: it was written on the event loop, and for a traceback Python reads
the lines of code from the source files, which are in the image of the container. When
that disk did not answer, the first error to be logged, often about that same disk,
stopped the control of the fans. (2026-12-25)

**A `/config` that cannot be closed to the gateway means no gateway.** Why: the core
runs as root on what it finds there; a gateway taken over that could write
`pwm-state.json` would make root write any file (the path was not checked), and one
that could swap `templog/` would feed cold samples and turn every safety rule off.
Before, only the gateway's own folder moved to a temporary one and root kept using the
open `/config`. The fans stay controlled; only the web UI is lost until the folder is
fixed. The sticky bit does not make a folder closed: it does not stop new names.
(2026-11-20)

**No open first start.** Without credentials only the setup works, with a one-time code
printed in the log; credentials can be changed, never removed. Why: someone who merely
reaches the port must not be able to claim the installation. (0.8.0, 2026-11-17)

**The two-factor login is TOTP, with a QR code drawn here.** Why TOTP: every authenticator app
and password manager knows it, and it needs no Internet and no server of others, unlike a push
message or an SMS. Not passkeys, for now: browsers allow them only over HTTPS with a certificate
that they trust, and for a name, never an address, which a NAS on a LAN seldom has. Why our own
QR code (`qr.py`): the secret must not pass through a service of others, and a library is one more
dependency, in the image and in the tarball, for 200 lines that never change. (2026-12-27)

**The login does not say which part was wrong.** One form for username, password and code, one
error for all three, the same work whatever is wrong. Why: a page that asks for the code only
after a right password tells whoever tries passwords that one is right. The price is a user who
does not know which one to correct; the log says it. (2026-12-27)

**With the two-factor login a password alone opens nothing, not even `/metrics`.** Programs get an
access token that only reads. Why: HTTP Basic with the password would be a way around the second
step, and a scraper cannot type a code. Why it only reads: it lies in the configuration of other
programs, in clear text. Whoever drives the fans from a script (`PUT /api/manual/pwm`) has to do
without the second step. (2026-12-27)

**A lost login is reset with a code of the log.** Why: the log is what tells the owner from
whoever only reaches the port, as for the first setup; before, the way was to delete
`/config/web/auth.json` by hand, which few would find. Why anybody may ask for the code: nobody can
be asked to log in for it, and it is worth nothing to who cannot read the log. Why no limit
holds for it, neither that on wrong passwords nor one of its own: whoever forgot the password has
tried many before asking, nobody guesses 64 bits in a quarter of an hour, and with a limit anybody
could end the code of the owner. Why the page does not show it in its log: a session that was
stolen would become the login. Rejected: an e-mail, which needs a server and an address; a
variable that turns the second step off, which stays set. The file can still be deleted by hand:
whoever can do that is root on the NAS anyway. (2026-12-27)

**Private networks and LAN host names only, by default** (`WEBUI_ALLOW`,
`WEBUI_HOSTS`). Why: a NAS web UI is a LAN service; the host check stops DNS rebinding
from a web page. (0.8.0–0.9.0, 2026-11-17)

**Past 100 failed logins overall, slow down instead of refusing.** Why: a refusal for
everyone would let an attacker lock the owner out. (0.9.0, 2026-11-17)

**`notify_url` leaves the core masked, and comes back masked.** Why: it carries a Gotify
token or an ntfy topic that anyone who knows it can read, and the gateway (and anyone
with a session) got it in clear text from `GET /api/settings`, although the gateway's
environment was kept free of `NOTIFY_URL` for that reason. Sending the mask back to keep
the address means the page and the backups never need the secret. In the path, ntfy's
topic is masked and so is the whole path of a JSON webhook, where Slack and Discord
keep their token; Gotify's path (`/message`) stays visible, its token is in the query.
(2026-11-20)

**Notifications never go to the NAS itself or to link-local addresses; private networks
stay allowed.** Loopback, link-local, unspecified and multicast addresses are refused,
checked on the address the connection itself uses. Why: the POST leaves from root's
process on the NAS's network, and `POST /api/notify/test` answered 200 or 502 with a
telling delay: a logged-in user (or a gateway taken over) could probe the services that
listen only on the NAS, or a cloud's metadata service, through it. Private networks stay
allowed because ntfy and Gotify very often run on the LAN, and refusing them would break
the main use; a service on the NAS itself is reached by its LAN address. (2026-11-20)

**`WEBUI_ALLOW` is applied at accept, and connections are limited.** One listener
(`DualListener`) serves both with and without TLS. Why: as a middleware, the filter
came after the first byte, the TLS handshake and the headers, and aiohttp sets no
deadline for headers: a client outside the allowed networks could hold thousands of
one-byte connections until the gateway ran out of file descriptors and the container
turned unhealthy. (2026-11-20)

**`WEBUI_HOST=::` takes IPv4 too, and the health check asks where the web UI listens.**
Why: most servers on Linux take `::` for every address, but Python opens such a socket for
IPv6 only: the browsers of the LAN found the port closed, and so did the health check. That
one asked 127.0.0.1 whatever the setting, so with an address of the host the container was
unhealthy though all worked. (2026-12-26)

**The page of the web UI is known behind a reverse proxy that changes the host name.** Its
`Origin` had to be the `Host` of the request. But nginx and Apache by themselves put their own
name for the web UI there, and Nginx Proxy Manager left out the port until 2.17: the login page
opened, the login answered only "Request refused.", and the log said nothing.
Why this is no weaker: what stops a page of another site is the header that it cannot send
without a preflight, and `Sec-Fetch-Site`; it cannot send `X-Forwarded-Host` either. An `Origin`
with another port is still refused when the `Host` has one, as without a proxy. (2026-12-26)

**A reverse proxy is believed about the address of the browser only when the owner names it**
(`WEBUI_TRUSTED_PROXIES`, empty by default). Why: anybody can send `X-Forwarded-For`. Believed
from everyone, it would give whoever guesses passwords a new address for each try, and a
stranger one that `WEBUI_ALLOW` lets in. For the same reason it is read from its end, up to the
first address that is no trusted proxy: what stands before it is what the browser said of itself.
Why the logins through one proxy are slowed down together as well: some let the browser make its
address up, and nothing in the request shows it. nginx and HAProxy pass on what it wrote until
they are told to write the header themselves; Nginx Proxy Manager takes the address from the
`X-Real-IP` of any client on a private network (seen with 2.17.1). A guesser then waits like in an
IPv6 /64, whatever address it makes up.
Why `WEBUI_ALLOW` holds for the browser too: it says who may use the web UI, and a proxy that is
open to the Internet would otherwise carry everybody past it. The proxy itself may connect without
being in it, since only its clients count.
Rejected: to believe every private address, as many programs do, since every container and every
host of the LAN has one; `X-Real-IP` and `Forwarded`, two more headers to get right when every
proxy can send `X-Forwarded-For`; the names of containers, which would have to be asked to a DNS
at each connection. (2026-12-31)

**Refuse an address, only slow down its IPv6 /64.** Why: the /64 was the client before,
so ten wrong passwords from one host of a SLAAC or ULA LAN (and every `fe80::` address)
locked out every other host of it, the owner too; and a right password of the owner
reset the count of the guesser. Counting the /64 still keeps a host from taking a new
address for every ten tries at full speed. (2026-11-20)

**HTTPS on by default, self-signed when no certificate is given, no HSTS.** HTTP and
HTTPS share one port. Why: encrypted by default without any setup; HSTS would lock users
out of a self-signed certificate for good. (0.7.0/0.9.0, 2026-11-17)

**The session cookie has one name over HTTPS and another over plain HTTP.** Why: the one of
HTTPS is `Secure`, and a browser that has it refuses another with the same name from plain HTTP,
which the same port answers. Who had logged in over HTTPS and then opened `http://` got back to
the login page after the right password, without a word, for as long as that cookie lasted. The
name over HTTPS has the prefix `__Host-`: no other host of the same domain can set it.
(2026-12-26)

**The name of the session cookie has the port in it** (`_session_cookies`), the one that the browser
asked for. Why: a browser sends the cookies of a host to every port of it. With two web UIs at one
name, as two NAS reached through SSH tunnels at `localhost:28462` and `localhost:28463`, or a second
instance to try a new release, each login took the session of the other away: whoever had both open
was sent to the login page all the time. Without a port in the address, as behind a reverse proxy,
the names are as before. (2027-01-01)

**The session is looked at again when the turn of a request comes.** The checks and the changes
of the login run one at a time, and each request showed its session before it joined the queue.
One that waited behind a new password, or behind a reset of the login, had its session ended by
that and went on all the same: a token could be made, or the two-factor login turned on, just
after the owner had thrown everybody out. It took some milliseconds of bad luck and, for the
token, the password too, but "every session ends" is a promise. The access token is deleted in
the same queue now: beside one that is being made, the file of the new one could stay, and
count after a restart. Found by sending every pair of 30 requests about the login at once, the
second at every step of the first. (2027-01-01)

**Requests that come together with the same HTTP Basic credentials share one check.** An address
has one password check at a time, against a burst of guesses, and its other requests got 429
meanwhile. A program that asks for the status, the hardware and the SMART data at the same moment
got only the first of them, every time, with the right password; and a page could not be loaded
through a proxy that logs in, since its scripts are asked for together. The same credentials need
one look only, whoever waits for it, and a wrong one counts once: three times the same guess is
one guess. Rejected: to remember those that were right. It would save the 50 ms of each check too,
but keep in memory a quick hash of the password, from which it can be guessed. A program that asks
often has the access token, which needs no such check. (2027-01-01)

**A password check waits for the one before it, of the same address.** It was refused with the same
429 as an address with too many wrong ones, and the login page said "try again in 15 minutes" to
whoever logged in, with the right password, just while that of a program at the same address was
looked at; and a program could fail because of another one. Now a few wait (`LOGIN_TURNS`), one runs,
and each looks at the limit when its turn comes, after the wrong ones before it were counted: of a
burst of guesses no more are looked at than the limit lets through. (2027-01-01)

**A program with the token or the password of before keeps nobody from logging in.** The owner makes
a new token, or changes the password, and forgets one program, which goes on with the old one every
15 seconds. Each of its requests counted as a wrong password: ten of them, and its address was
blocked, again and again for as long as it ran. That is the address of the owner too, on the same
computer, and of everybody behind a reverse proxy that is not in `WEBUI_TRUSTED_PROXIES`. The limit
is there against guessing, and that is none. Nobody guesses the 256 random bits of a token, so a
wrong one never counts; the log had called it "HTTP Basic credentials". The same wrong password from
the same address says nothing new to whoever guesses, so it counts once (`LoginLimiter.repeated`,
with the last ten of each address, as hashes under a key of the run); it is checked anew every time,
since it may be right by now. Only for programs: whoever types a password in the login form does not
do so all day. As the password of HTTP Basic a token is known by its shape, `hfc_` and 43 characters,
and looked at as a password all the same, should it be one. (2027-01-01)

**The right password of a program forgives no wrong one.** A login forgets the failures of its
address: whoever made them was let in. So did every request of a program with HTTP Basic, and one
that reads every ten seconds gave whoever guesses at the same address ten new tries each time.
Behind a reverse proxy that is not in `WEBUI_TRUSTED_PROXIES` that is everybody, and the limit of
each address was none: only the one over all of them slowed the guesses down. Now they add up, and
stop the address, the program too; one with the access token goes on. (2027-01-01)

**The self-signed certificate lasts ten years** (`CERT_DAYS`). Why: with each new one every
browser warns again. Apple wants 825 days at most, but its systems do not check that of a
certificate that the user has trusted, and of any other they add it to the reasons of a warning
that can be passed all the same (`SecPolicyCheckOtherTrustValidityPeriod` and
`SecPolicyChecks.list` in the sources of its Security framework; not tried on an iPhone).
(2026-12-27)

**The gateway writes the self-signed certificate that `openssl` prints.** Why: on a full
disk `openssl` ends as if all were well, and leaves two empty files. They were there, so
they were never made again, and HTTPS was off for good; without their folder the gateway
ended, over and over. Written like the other files of `/config`, they are whole or not
there. A pair that holds something but cannot be loaded is left alone: whoever put a
certificate of their own in that folder must not lose its key. (2026-12-26)

**Whether the gateway can write its folder is looked at after giving it.** Why: a Windows share
takes a `chown` without an error and ignores it. The gateway could not write in its folder, so
the credentials of the first setup could not be saved, and nobody could log in. It gets a
temporary folder then, as where the change is refused (FAT): the credentials last until the
next start. On a share that is open to everyone (`dir_mode=0777`) the folder is of use, and
stays the one. The mode of `/config` is looked at after closing it too, and the log no longer
says that it was closed when it was not. (2026-12-26)

**Where the file system has no permissions, the page stays and says so** (the startup check
`config_open`). A `/config` that the gateway can write, because the host refuses to close it
(NFS with `root_squash`, an ACL), gives no web page at all. On FAT, exFAT or a Windows share
mounted open to everyone the change is taken and ignored, and there the web UI goes on, with a
banner. Why the difference: what a gateway taken over could gain from an open `/config` is
above all a link, which makes root write somewhere else. On FAT and exFAT links cannot be made,
nor on a share as it is mounted by default (tried with Samba; with the option `mfsymlinks` they
can). It could still change what the files say, but the core checks what it reads there, and
the settings can be changed through the API too. And whoever keeps `/config` on such a disk has
the page today: an update that took it away would be a poor trade for so little. The banner
says where to move the folder. (2026-12-27)

**A certificate given as a symbolic link is copied, after a check of every step.** Why:
certbot gives its certificates as links (`live/` to `archive/`), and refusing a last link
left HTTPS off for a reason hard to guess. The link was refused because a gateway taken
over could turn it towards a file of root's. What matters is who can change it: root now
follows the links one by one, and copies the pair only if no folder and no link on the
way can be changed by the gateway's user. The old check looked at the path as written and
at its end, not at a link in between. (2026-12-17)

**Default port 28462.** Why: 8080 collides with half the apps of a NAS. (0.9.0,
2026-11-17)

**The log never tells what is in a file that cannot be read.** Only the type of the error and its
text (`storage.reason`), for every file of `/config`. Why: the error was written with its `repr`,
and that of a `UnicodeDecodeError` has all that was read. One damaged byte in `two-factor.json`, and
its secret was in the log of the container and in the **Logs** tab, which every session and the
access token can read; the same in `settings.json`, and so was the token of the notification
server, in the log of the container. The files of the password and of the access token say it too
now when they cannot be read: the web UI asked for the first setup again, or answered 401 to the
programs, and nothing told why. (2027-01-01)

## Page

**No build step, no framework, no external resource; DOM from `textContent` only.**
Why: nothing to install or audit beyond the files served; a strict CSP; drive models
and log lines cannot inject HTML. See [web-ui.md](web-ui.md). (2026-11-16)

**Rates are computed by the page from counters.** Why: the server keeps no state per
client, and the network delay does not skew the rates. (0.10.0, 2026-11-18)

**Every problem has a code, and a page explains each.** (`codes.py`, `static/codes.json`,
[errors.md](errors.md).) Why: the same problem was told in eleven languages in the page and in
English in the log, and who asked for help had to describe it. Now `HFC-201` is in the banner, the
notification, the log and the answer of the API, can be searched for, and leads to what has
happened and what to do; a support request begins with the codes of that moment. The number of a
text is kept by its key, in one file that the page and the server read, so the translations know
nothing of it; a line of the log that is about no text of the page has its code written in it,
where a search for the number finds the code that wrote it. Two texts about one problem, as a
banner and its alert, have one code, and so have the values of the settings that are wrong in the
same way: a code stands for what there is to do, not for a line of the program. Three digits, the
first for the area, and none of those that HTTP uses (404, 500). A number is never given to
another problem, since the page explains also an older release. `tests/test_codes.py` fails when a
problem has no code, or a code has no explanation. Rejected: the code inside each translated text,
eleven times the same number; the explanations in the page, in eleven languages, since each text
already says in a sentence what to do, and the rest is better read where it can be corrected
without a release; a table there, as at first, since on a phone, where the link of a code is often
opened, the column of what to do was out of the screen. A refusal before the login, a bare `403`,
stays bare: a code would tell a stranger what answers there. (2027-01-01)

**Every text can be read on every background of its theme.** At 4.5 to 1 at least, level AA
of WCAG 2. In the light theme the links, the badges and the text of the warnings had 3.5 to
4.4: orange on cream, the one text that must be read, was the hardest to read, more so
outdoors on a phone or for whoever does not see well. The colours are the same, a little
darker; in the dark theme only the fill of the buttons changed (`--button`), since there
the blue of the links must stay bright. (2026-12-26)

**A state has a colour for its text and another for what is filled with it.** The colours of
the light theme had become darker to be read (above), and the bars, the edges of the bays and
the risk scale had the same ones: a warm drive had a brown bar. A bar stands next to its
number, so 3 to 1 is enough for it (WCAG 2, for what is no text), and it can be orange. Of
three palettes drawn on the same page, night blue, a neutral grey and teal, the maintainer
chose the first, the one of the logo and of the page as it was. Rejected: one lively colour
for both, which is hard to read. (2026-12-27)

**The lines of the charts are told apart by everyone, and the ninth is dashed.** The seventh
and the eighth colour were nearly the same to who does not see green: a distance of 0.06 in
the light theme and 0.02 in the dark one, where 1 is that of black from white (OKLab, with the
sight simulated as by Machado, Oliveira and Fernandes). Now no colour is nearer than 0.1 to the
next one. And a ninth drive had the colour of the first: rather than more colours, nearer to
each other, from there on the line changes. In the light theme four of the eight are paler
than 3 to 1 on a card: the legend has the name and the value beside each. (2026-12-27)

**The page says a thing once, and in a card there are no other boxes.** The speeds of the fans
were in two cards of the overview, and the note that the risk is a statistic stood on the card
of every drive, whose facts were a box each: at a width of 1300 pixels seven drives took 2137
of height, and take 1641 now; on a phone 4965 and 3770. The most that a drive is made for is
in its details, since a card says it anyway when the maximum of the settings is over it. The
note is above the cards and not only in the details, because an estimate must never be taken
for a promise. (2026-12-27)

**The temperature of a drive is the one of now, on every tab.** The cards of the Drives tab are
drawn from the SMART data, read every 6 hours by default, and gave its temperature with its
colour, as if it were of now: 55 °C in orange, while the overview said 45 °C (issue 22). Of a
drive in standby they gave the one it had before it fell asleep. Now a card says what the
overview and the bays say, and follows the polls; where a SMART reading is all there is, as for
a drive that is only monitored, it says that too. Rejected: the time of an old reading in red,
proposed in the issue, because data a few hours old is normal and red would look like a fault;
more frequent readings, one more command to every drive for a number that the page already has.
For the same reason a measure too old for the fans to trust says nothing of now either, where its
time cannot be told: in the cards, in the bays, in the tiles, in `/metrics`. (2026-12-31)

**A page left open shows what one opened now would.** On a tablet on the wall, or in a tab that
is never closed, it stays for weeks. It followed the settings that another page saved, but not the
names, the map of the bays, or the drives and chips that come and go. A drive that had died was
**OK** in its card until the next SMART reading, up to 6 hours later. After a sensor scan the
text that there is no fan stood above the fans that it had found. And when two chips had changed
places, the field for the name of a fan had that of the other one, and whoever changed it there
named the wrong fan. Now the status counts the changes of the names and of the bays, as those of
the settings, and each part that the polls do not draw is drawn again when what it was drawn from
is another (`pageBasis`), a form only when nothing would be lost. Rejected: a connection that stays
open (WebSocket, server-sent events), one more thing for the gateway to guard and for every proxy to
let through, when the status is asked for every 3 seconds anyway. Tried in Firefox: after each of
22 changes made elsewhere, a page left open on each tab was compared with one opened at that
moment. (2027-01-01)

**What is typed in Settings stays until it is saved or discarded.** The form was drawn anew each
time its tab was opened: whoever typed a maximum, looked in the **Drives** tab for the one that the
drive recommends and came back found the old one, without a word. Kept, and without a sign, it could
pass a week later for what is in force. So the page says beside **Save and apply** that there are
changes not saved, and **Discard** takes them away. It goes by what a save would send, not by the
fields: an open schedule has some that are not saved, and a value put back as it was is no change.
Rejected: a question of the browser when the page is closed, which would stop the one that loads
itself again after an update too. (2027-01-01)

**The guided setup begins with what is in force.** It was made for the first setup, and began from
the defaults each time; but it says that it can be opened again at any time, and who wants to change
one fan does so. Its last step then put the defaults in the place of all the rest: the values found
by the PWM test, the fan groups, the drives that are only monitored, whose SMART data nobody claimed
any more, the mode. Now each step has what is in force selected, also when that is none of its
choices ("As it is now"), and the test of the page compares the settings before and after: with
nothing changed they are the same. That goes for a drive or a fan that is away at that moment too,
which is in the list and ticked, as in Settings: left out without a word, it would drive nothing,
or be driven by nobody, once it is back. Rejected: to offer it at a first setup only, since nothing
else in the page explains the choices as it does. (2027-01-01)

**A page loads itself again when the web UI has started again.** A session ends with its run, and
the page goes to the login; behind a proxy that logs in, with the access token for a panel that only
reads, nothing sent it there. After an update it went on with the scripts of the version before, and
its Logs tab stood still: it asked for the lines after the last one that it had, a number that the
new log had not reached. Rejected: numbers that go on from one run to the next, for the log and for
every count of the status, which would leave the old scripts where they are. What is typed is lost,
as it is with a session. (2027-01-01)

**The page is tested in a small browser of our own.** Its functions were tested one by one, with
the rest around them written by hand, and nothing in CI saw the whole: the start, the polls, a page
left open. `tests/page.js` gives index.html and login.html, with their scripts, a DOM of some 300
lines, in node, which the CI machines have, and a clock that the test moves, so that a minute of
polls takes a tenth of a second and always goes the same way; behind it there are the real gateway
and the real core. Rejected: a browser driven by Playwright or Selenium in CI, hundreds of megabytes
to download, real seconds to wait and tests that fail now and then; jsdom, the npm packages of
others where the project has none. What only a browser shows, the layout and the colours, is looked
at in one before a release. (2027-01-01)

**What hddfancontrol repeats at every measure stays out of the log.** With an interval of 20
seconds it was a line every time, "Fan /bin/true speed set to 33.3%", and one more for each
extra sensor: 42 of the 59 lines of the first minute, tried with 2.1.2 and an interval of 2
seconds. The Logs tab keeps 2000 lines (`LOG_BUFFER_LINES`), so in half a day at most the
start, the warnings and the alerts were gone from it. And that speed is of no fan: whoever
read it took it for the speed of theirs. Rejected: `-v WARN`, which also leaves out how each
drive is measured, asked for in every support request. (2026-12-26)

**The page asks for the log lines only while the Logs tab is open.** Opening the tab
catches up with `after=` and then draws it. Why: every open page asked for them every 2
s (`POLL_LOGS_MS`) on every tab, though only the Logs tab shows them; the server keeps
the same 2000 lines the page would, so catching up loses nothing. (2026-11-21)

**Requests for the hardware snapshot that come together share it, with no cache.** A
`GET /api/hardware` that arrives while a snapshot is being read waits for that one
(`asyncio.shield`, so a client that leaves never cancels it for the others); the first
request after it reads again, and an error reaches every request that waited. Why:
every open page asks for it every few seconds, and two tabs or two users at once read
the same hundreds of sysfs files twice for the same answer. A cache with a lifetime
would hand out older counters, and the page turns two snapshots into rates by their
`clock`. (2026-11-21)

**A newer release is named in the footer, from a daily check by the core.** Once a
day (`CHECK_PERIOD`) the core asks GitHub's API for the latest release; the status
carries a newer one and the page links to it. Why: most installs are a container or
a tarball left running for months, and a fix (a safety rule, a security one) does
not reach them unless someone looks. The core asks, not the browser: the page keeps
its CSP with no outside address, and one request a day serves every page. Only
releases are checked (`dev`, `edge-…` and `experimental-…` builds never ask), only
the latest non-beta release is offered, nothing about the host is sent, and
`CHECK_UPDATES=false` turns it off for a host that must not reach the Internet. It
only tells: nothing is downloaded or installed. (2026-11-22)

**Seven languages, translated by meaning.** English, Italian, Spanish, French, Chinese,
Hindi and Arabic (right to left). Why: the most spoken languages; a literal translation
reads badly. (0.10.0, 2026-11-18)

**More languages for the people who run home servers.** German, Brazilian Portuguese,
Russian and Japanese, translated by meaning like the others and reviewed as a native
speaker would read them. Why: the communities that build their own NAS and home servers
are large where these languages are spoken and often read no English; Portuguese is the
Brazilian one (`pt`, dates as `pt-BR`), the larger community, which Portugal reads too.
Russian gets a letter in the language picker, not a flag, as Arabic does: it is spoken
in many countries. Each additional language is one more file for every new key, so the list
stops where few users are left. (2026-11-27)

**Units in words come from the browser.** "7 days", "24 hours" and "3.5 inches" are
written by `Intl.NumberFormat` (`fmtUnit`), not by keys. Why: a unit needs its plurals
(Russian and Arabic have several), and every browser that can open the page already has
them; as keys they would be dozens of texts to keep, and as fixed symbols ("7 d", "1 y")
they stayed in English everywhere. (2026-12-24)

**Numbers are written as the language of the page does.** "48,3 °C" in Italian, Spanish,
French, German, Portuguese and Russian (`fmtNumber`), in the notifications too, and a
fan's speed in U/min in German and об/мин in Russian (`unit.rpm`). Why: a page translated
with care that says "48.3 °C" still reads as English. There is no thousands sign, since
"1.250" is a decimal in half of the languages and a thousand in the others. The log, the
CSV export, `/metrics` and the API keep the point: programs read them. (2026-12-24)

**The log of the page has what the modules log.** Each record of Python's logging is a line of the
**Logs** tab too, of the source `webui` (`LogHandler`, `LogBuffer.show`), with its error and without
the traceback, which stays in `docker logs`. Why: the page says "see Logs" when the saved settings
cannot be used, and that tab had nothing. What the modules log went to stderr alone: which setting
was wrong, why the history cannot be read, which fan could not be given back, that a file was set
aside. Whoever uses the page on a NAS may never open a terminal. What has a line of its own there
already is marked `TOLD` and is not shown twice: an error of the loops, and the tries of a
notification, whose detail would come again at each of them, for a day. An open page that asks for a
database that cannot be read wrote the same error every 3 seconds: now it does once an hour
(`HISTORY_ERROR_S`). The support request leaves out what is said of a certificate, whose path often
has the name of the host on the Internet. (2027-01-01)

## Branches and images

**Features under test live on the `experimental` branch, which is checked like `main`
and publishes its own image tag.** Every push to it runs the same CI (lint, tests on
Python 3.11 and 3.14, Bandit, hadolint, actionlint, the image test) and CodeQL, and
publishes `:experimental`; `edge` and `latest` never come from it, and a manual run on
any other branch publishes nothing. Why: a feature that needs real hardware we do not
have (a Dell server) must be tried by others from an image, without reaching the users
of `edge` or of a release; and what they run must pass the same checks. Merging into
`main` stays a separate decision. (2026-11-19)

**`experimental` is `main` plus the hardware under test.** `main` is merged into
`experimental` whenever it changes, never the other way until a feature has been
confirmed on real hardware; then `experimental` is merged into `main` in one go. No
rebase: both branches are published. Why: the testers of `:experimental` must get every
fix and function of `main` too (the support request first of all), and a branch that
drifts apart costs more to bring back the longer it waits. (2026-11-19)

**The image takes what Alpine has fixed since its base image.** `apk upgrade` runs before
`apk add`. Why: only the packages that the Dockerfile names were as new as the build. Ten
days after Alpine 3.25.1 its busybox had four holes that Alpine had already closed. The
web UI does not use what they are in, but a scanner of images lists them all the same, and
whoever sees them cannot tell. The digest of the base image no longer says all that is in
ours, but it never did for the packages added to it: the SBOM of each image has the
versions. (2026-12-26)

**The release builds from hashed tools, and only its upload step holds the token.**
Why: a new release of `build` or `setuptools` (taken unpinned before) ran in the job
that holds `contents: write`; it could change the wheel that `install.sh` runs as root,
and the provenance attestation would have signed the changed tarball all the same.
Dependabot proposes the updates of the pinned tools. (2026-11-20) Since 2026-12-26 the
checkout leaves its token behind in no other workflow either: none of them uses it, and
that of the image may write packages.

**The bare metal tarball carries its Python dependencies, hashed, as pure Python
wheels.** Why: `install.sh` ran `pip install` as root against PyPI, taking the latest
release of every transitive dependency (and building a source package when no wheel
fitted). The pure wheels of aiohttp and its dependencies serve every architecture and
Python version at once; their C speedups are not needed for one page on a LAN.
(2026-11-20)

**On bare metal the packages are in a folder of no Python version.** `install.sh` puts them in
`/opt/hddfancontrol-webui/lib` (`pip install --target`), and the service finds them there with
`PYTHONPATH`. Why: in a venv they are in `lib/python3.11`, or whatever it was made with. After
an upgrade of the distribution (Debian 12 to 13, Proxmox VE 8 to 9, each new Fedora, Arch) the
service looked for them in the folder of the new version and did not start, and nobody
controlled the fans. They are pure Python, so any version can use them. The venv stays, empty:
it keeps the Python packages of the distribution out, which would be taken otherwise (another
aiohttp, or aiodns, which aiohttp uses when it finds it). (2026-12-26)

**Three CI workflows: Lint, Test, Build.** `lint.yml` (black, flake8, ruff, mypy, the
JSON and JavaScript checks, Bandit, shellcheck, hadolint, actionlint), `test.yml`
(pytest on Python 3.11 and 3.14, coverage at least 95 %) and `build.yml` (the image,
built and started), on the same events as before. The jobs keep their names. Why:
GitHub gives a status badge per workflow, not per job; with one `ci.yml` the README
could show only one light for everything, and a failing lint looked like a broken build.
(2026-12-10)

**The programs for arm64 are started before they are published.** `docker.yml` and
`release.yml` run each of them once, under emulation, and publish nothing when one does not
start. Why: they were compiled and pushed, and no check ran them: `build.yml` starts the image
of amd64 alone. One that does not even start would have been found by the owner of a Raspberry
Pi, after the release. (2026-12-27)

**The tests of Python 3.11 run on the wheels of the bare metal tarball.** Why: those of
aiohttp and of what it needs are all in Python there, while a plain `pip install`, like the
image, brings the ones with parts in C. The two read an odd request in different ways, and
the tests had never run on what the users of the tarball have. (2026-12-26)

**Every change is reviewed line by line, however small.** Documentation, workflows and
Dependabot's updates too: the whole diff is reread, what it leaves out of date elsewhere
is looked for, and the new hash or commit of a dependency is checked against its source.
Why: many people now run this as root on their own NAS, where a small mistake reaches
their fans and drives; and a green CI does not see a wrong sentence, a stale version or a
workflow that no longer starts. (2026-12-17)

**Dependabot proposes a new version once it has been out for a week** (`cooldown` in
`dependabot.yml`; GitHub's own wait is 3 days). Why: a release that somebody tampered with is
found out and withdrawn within days as a rule, and here it would end in an image that runs as
root. A review of the new hash or commit does not see what is wrong with it if nobody knows
yet. What closes a known hole does not wait: `cooldown` does not hold for Dependabot's
security updates, on in the settings of the repository, which open a pull request at once,
reviewed like any other. They cover the Python packages: GitHub gives no alert for the base
images, nor for the actions, which are pinned by their commit. (2026-12-27)

**The button that opens the web UI comes with the example and the image, not from a
catalogue.** TrueNAS makes it from the `x-portals` part of the YAML of a Custom App (its
middleware does so from 24.10 to 27, read in the source), which Docker Compose ignores, and
Unraid from the labels `net.unraid.docker.webui` and `net.unraid.docker.icon`, which a
container has from its image. TrueNAS does it only when a Custom App is created: an edit of the
YAML saves the part and makes no button (`update_internal` in its `crud.py` leaves custom apps
out, seen on 27.0.1 too), so the README says to install the app again. Rejected: an app of the
TrueNAS catalogue and a template for Unraid's Community Applications, kept elsewhere and to be
brought up to date at every release, for a button. (2026-12-27)

**Conflicting pull requests are labelled on a schedule, not by `pull_request_target`.**
`conflicts.yml` runs at every push to `main` and every six hours. Why: since December
2026 GitHub refuses `pull_request_target` on public repositories unless a policy of the
repository allows it, and the workflow failed at every pull request. Allowing it again
would open the repository to any workflow that uses it, for a label that can wait a few
hours. (2026-12-17)

## Server fans through a BMC (experimental)

**Only on the host's own BMC, through `/dev/ipmi0`; never over the network, no BMC
password stored.** Why: no secret to keep, nothing more reachable from the LAN.
(`experimental` branch, 2026-11-19)

**Dell fans can be driven; HPE stays read only.** Why: Dell's iDRAC 7/8 accept
(undocumented) OEM commands for the fan speed; HPE offers none, and the only way is a
modified iLO firmware that can brick the iLO. (2026-11-19)

**The iDRAC keeps the fans unless the IPMI tab says otherwise.** The configuration is
`bmc.json`, apart from the settings. Why: taking a server's fans from its BMC is a
deliberate step; and changing it must not restart drive control. (2026-11-19)

**The server fans run at the highest of the minimum speed, a CPU curve and the drives;
the iDRAC takes them back on any doubt.** Why: in a rack server the same fans cool the
processors and the drives; the iDRAC no longer cools anything by itself in manual mode,
so stale sensors, a missing CPU temperature, a temperature near its limit or the web UI
stopping hand them back. See [bmc.md](bmc.md). (2026-11-19)

**The server fans count as ours before the command that takes them is sent, and the
watchdog's thread changes nothing of what the loop knows.** Why: they counted as ours
once `ipmitool` had ended, so a stop just then, or an answer that never came, left them
in manual mode with nobody driving them. After the watchdog has given them back, the loop
cannot know which command came last, its own or the watchdog's: it waits for that one to
end, then takes them again and sends the speed anew. (2026-12-25)

**The CPU profiles and the minimum speed of each model are cautious starting values of
ours, not Dell's.** Why: Dell publishes none; they are to be checked on real servers
and changed here when they are. (2026-11-19)

## Support

**Hardware we do not own is supported from what its owner sends, through a guided
issue form that the web UI can fill in.** The form says which commands to run and where
(TrueNAS without installing anything, a throw-away container for `ipmitool`, a live
Linux); the web UI's button sends the same report. Neither reads a serial number, and
the user sees everything before it leaves the host. Why: requests such as "support my
Dell R730xd" cannot be answered without the machine's own data, and that data must not
expose the owner. (2026-11-19)
