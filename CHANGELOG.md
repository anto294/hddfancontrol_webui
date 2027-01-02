# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Experimental: server fans through the BMC** (`experimental` branch,
  see `docs/bmc.md`). With `/dev/ipmi0`, a new **IPMI** tab shows the
  iDRAC, iLO or other BMC of the host: the server model (found in the FRU
  data, or chosen by brand and model, which sets a minimum speed to start
  from), what drives the fans now and every sensor. On a Dell PowerEdge of
  the 12th or 13th generation (iDRAC 7/8, such as the R730/R730xd) the web
  UI can drive the fans instead of the iDRAC: they follow a CPU profile
  (silent, normal, turbo or your own curve) and, when they belong to a fan
  group, the drives too; the higher request wins. They go back to the
  iDRAC at start and exit, while fan control has let them go, while a BMC
  temperature nears its limit, and when its sensors or the processor
  temperature cannot be read. HPE iLO stays read only: HPE offers no way
  to set a fan speed. The image now has `ipmitool`; `BMC=false` turns it
  off. The hardware support request carries what the web UI knows of the
  BMC: model, firmware, configuration, who drives the fans, every sensor.
- **Every problem has a code**, such as **HFC-201**: the same in the page, in the notifications, in
  the log and in the answers of the API (`ref`). In the page, that of the login included, it is a
  link to [the list of the codes](docs/errors.md), which says what has happened and what to do. In
  the **Logs** tab **Only problems** shows the lines that have one, and a support request begins
  with the codes of the moment. Some lines of the log are worded a little differently, to make room
  for the code: whoever looks for a certain one had better look for its code. A program that sends a
  wrong password, or an access token that is gone, is told which (`wrong_credentials` or
  `wrong_token`, and no more `unauthorized`).
- **The address of the browser behind a reverse proxy.** Every browser behind one has the address
  of the proxy for the web UI: the log cannot tell who logged in, and ten wrong passwords of
  anybody stop the logins of everybody. Write the address of the proxy in the new variable
  `WEBUI_TRUSTED_PROXIES`, and the web UI takes that of the browser from it, in the log and for the
  limit on wrong passwords. `WEBUI_ALLOW` then holds for the browsers too: one that comes from the
  Internet through the proxy is refused, unless you let its network in. Nobody else is believed,
  and without the variable nothing changes. The README has the line that nginx needs.

### Fixed

- **The fans of many recent motherboards show up by themselves.** Many of ASUS and ASRock since 2022
  have a Nuvoton NCT6799D, or its sisters NCT6796D-S and NCT6701D. Linux has a driver for them since
  version 6.5, but `sensors-detect` does not know these chips and names none: the web UI said that
  there was no fan, until you loaded `nct6775` on the host yourself. Now it loads the driver. So it
  does for the NCT6686D of MSI and ASRock, for three chips of Fintek, and for the ITE IT8613E of
  small NAS such as the UGREEN DXP4800 and the TerraMaster F4-424 Pro, which Linux drives since
  version 7.4. On bare metal, where the web UI looks for the chips only with
  `LOAD_SENSOR_MODULES=true`, most distributions have an older `sensors-detect`, which misses two
  more: the NCT6687D of many MSI boards, and the NCT6775F of boards of 2010 to 2012, for which it
  names a driver that no longer has it. They get theirs too.
- **The page says why a NAS with an embedded controller shows no fan.** On many QNAP NAS, on the
  Minisforum N5 and on the ZimaCube the fans belong to an ITE IT8528, IT5571 or IT5570, which no
  driver of the Linux kernel reads, and the web UI only said that it found no fan output. Now the
  **Fans** tab names the controller, and the README has the drivers that others have written for
  these machines. Nor do the guided setup, **Settings** and **PWM test** advise to load a module any
  more, where there is no fan to choose because the kernel has no driver for the chip, whatever it
  is: they say so.
- **A SAS drive with errors is no longer said to be OK.** The web UI went by the verdict of the drive
  alone, which comes late or never: one with hundreds of defects, or with data that it could not
  read, was OK, and a self-test that had failed was told nowhere. Now it gives the same warnings and
  alerts as a SATA drive, and its card has its failure risk, the wear of an SSD and the result of
  its last self-test. **A SAS drive with old errors gives a SMART warning after the update:** take
  note of it, and it shows again only when there are more.
- **A drive that always sleeps when SMART is read is read too.** The readings are at fixed hours and
  do not wake a drive: one that is used only at night, for the backups, was never read again, and
  would have failed without an alert. Now it is read within a minute of its next use.
- **A SATA SSD is no longer judged by the statistics of hard drives.** Backblaze's figures, which give
  the failure risk in the **Drives** tab, are of hard drives: five blocks put aside, which are little
  for an SSD, made it three times as likely to fail. Its card now says whether the drive reports a
  problem, as that of an NVMe drive does.
- The card of some SSDs no longer says that the highest temperature that they have seen is 0 °C, or
  -127 °C: they do not keep it.
- When `sensors-detect` gives up before it looks at the chips, the log says so, and why. It said that
  there was no chip, and so did a support request.
- **No SMART warnings for nothing with some SSDs and some old drives.** A Crucial MX500 shows one
  pending sector now and then, and none a moment later: a quirk of the drive, and each time an alert
  came and went. The OCZ Vector and Vertex 450 keep the gigabytes that they have read and written
  where other drives count errors: the page said thousands of CRC errors, more every day. And of some
  old drives of Fujitsu and Hitachi it gave a number of reallocated sectors with thirteen digits,
  where `smartctl` says 0.
- **The fans of a USB fan controller stay under control** (Corsair Commander Pro, NZXT,
  Aquacomputer). Linux gives such a device a number of its own, another one at some boots and each
  time it is plugged in or reset, and the web UI then took it for gone: its fans stayed at their
  last speed until you chose them again in **Settings**. Now it is known by its USB port.
- The login page says that the web UI cannot be reached when a reverse proxy answers in its place, as
  while it starts again. It said `error.unknown`.
- **Settings can be saved again while a drive does not answer.** hddfancontrol may hang in the kernel
  with a dying drive, where nothing ends it, not even a kill. A save or **Restart** then waited for as
  long as the drive was silent, minutes or for good, and so the drive could not be taken out of the
  settings either. Now the web UI goes on after 20 seconds, and measures the other drives.
- **Manual control ends by itself also when a program reads the status.** It ends two minutes after
  the page is closed, but a program with the username and password that asks for `/api/status`, as
  Home Assistant may do every 30 seconds, counted as an open page: the fans stayed where they had
  been put, for days, until a drive reached its maximum. With an access token it always ended.
- **A notification that could not be sent arrives soon after its server is back.** Every new alert
  put the next try off, and made the pause before it longer: after a few of them, a server that had
  been away for some minutes could get all the messages half an hour later, the urgent ones too.
- **A long self-test goes on when its drive is taken out of the monitored ones and put back.** The
  web UI forgot the test then, and the drive could be spun down in the middle of it, which ends it.
- **The web UI always stops when it is told to.** An error of the alerts at that very moment kept it
  waiting until Docker killed it. The fans had their own control back by then.
- **Setting the clock** no longer sends every active alert again at once, as one that had lasted for
  years, nor ends a login: a host without a battery for its clock sets it some seconds after the
  start. And a message that waited while the host slept now says when it was written.
- **A new password, or a reset of the login, ends what waits too.** A request of another session
  that was in the queue behind it at that very moment, to make an access token or to turn the
  two-factor login on, went on after its session had ended.
- **A program with the username and password can ask for several things at once.** Of the requests
  that came together only the first was answered, and the others got 429 `too_many_attempts`, with
  the right password. The access token never had this limit. Nor is a login that comes at that very
  moment from the same address told to try again in 15 minutes.
- **A program that still has the old password, or an old access token, no longer blocks the logins
  from its address.** Each of its requests counted as a guess. Ten of them, and nobody could log in
  from there, or from anywhere behind the same reverse proxy, for as long as it went on. The log
  says once an hour that its password, or its token, is wrong.
- **A program with the right password no longer gives whoever guesses at its address new tries.**
  Each of its requests forgot the wrong passwords that had come from there. Behind a reverse proxy
  that is not in `WEBUI_TRUSTED_PROXIES`, where all have one address, nobody was ever stopped then,
  only slowed down after a hundred wrong ones.
- **A page left open shows what is there now.** Names given on another page, the bay map, and the
  drives and fan chips that came, went or changed place showed only once the page was loaded again,
  or hours later; an access token made elsewhere, once the **Security** tab was opened again. A
  drive that had failed and vanished went on being **OK** in the **Drives** tab, and after a sensor
  scan the **Fans** tab said that there was no fan above the fans that it had found.
- **What you typed in Settings is still there after a look at another tab.** It was gone, without a
  word. Beside **Save and apply** the page now says that there are changes not saved, and **Discard**
  takes them away. The guided setup goes on where you left it too: it began again at its first page,
  with nothing chosen.
- **A drive that is only monitored stays so when it comes back while you change the settings.** The
  page had no line for it, and saving took it out of the monitored ones.
- **A fan that you tick in Settings without the PWM test can be saved.** The fields of its start and
  stop showed 200 and 75 in grey, and a save answered **Not a number**. They now get 200 and 110, as
  in the guided setup: safe for nearly every fan, until the PWM test finds its own.
- **An error in Settings names the fan, the sensor or the drive that it is about**, as in `nct6798 ·
  SYSTIN · Max (°C)`. It said `hwmons.2.temp_max`, and with two errors in a table the second did not
  say where it was.
- On a phone the titles of the table with the start and stop of the fans broke in the middle of a
  word, as **Anlau-f** in German, and in Arabic the **Security** tab was wider than the screen.
- **A drive keeps its SMART data and its trend when you choose another stable name for it** in
  **Settings**. An hour later they were deleted, as those of a drive that is no longer monitored.
- **The bay of a drive that is gone shows the name that you gave it**, so that you know which one to
  pull. It showed its path, such as `wwn-0x5000c500…`.
- **A drive that you tick for the fans in Settings is monitored too**, as in the guided setup, unless
  you take that tick away. One that took the place of a dead drive was easily left without SMART data
  and its alerts.
- **The test message no longer goes to another address than the one you see.** It goes to the one that
  is saved: with a new one typed and not saved yet, the page said **Sent** of the old one. Now it asks
  you to save first.
- **When the PWM test of a fan fails, the page says why and what to do.** A fan without a speed wire,
  one that never stops, a connector without a speed sensor: many cannot be measured, and can be used
  all the same. The page had the words of hddfancontrol, in English, or only `exit code 1`, and the
  guided setup nothing.
- **A screen reader says whether the settings were saved**, or what is wrong with them, and so for the
  test message, the backup, the bay map and the support request. Only the **Security** tab did. In the
  guided setup it also says which fan a tick is for, and pressing the name of a fan ticks it, as for
  the drives. And whoever speaks to the browser can press the button of the language by what is
  written on it, such as **EN**.
- **Settings shows the temperatures and the speeds of now.** In a page left open there, the column
  **Now** of the sensors, the speed of each fan and the hottest drive on the curve stayed those of when
  the tab was opened, for hours. So did the speeds of the fans in the guided setup.
- **A page behind a proxy that logs in by itself is loaded again when the web UI starts again**, as
  at an update. It went on with the scripts of the version before, and its **Logs** tab stood still.
- **The error that the drives or the history cannot be read is said once**, and stays hidden when
  you hide it. In the **Drives** tab it came back every 3 seconds, for as long as the disk of
  `/config` did not answer.
- **What is selected in the page stays selected**: the version, the speeds in the **Fans** tab and
  the results of the PWM test were written again every few seconds, before one could copy them.
  Nor does the guided setup lose the button that the keyboard is on, in the step that measures the
  fans.
- **The Logs tab has the errors that it lacked.** Why the saved settings cannot be used, why the
  history cannot be read, why a test message could not be sent: the page sent you there, but the
  reason was only in `docker logs`. And a notification server whose certificate is not trusted, as a
  self-signed one, is told from an address that is wrong.
- **Settings saved just as a summary is made** no longer lose it, with an error in the log.
- **With `LEAVE_OUT_DEAD_DRIVES=true`, a drive that works is not taken for dead** when
  hddfancontrol, for another reason, can start again, or cannot any more, just while the drives
  are asked one by one. It was not measured for ten minutes then, and you got an alert for it.
- **The bay map is safe from a page that could not read it.** When the web UI did not answer for a
  moment just as its page was opened, the map looked empty, and saved from there it was. And the
  data of a SMART reading that did not reach the page are asked for again.
- **Names and bays that could not be read at the start are not lost.** With a `labels.json` or
  `bays.json` that is damaged, or that the disk did not give, the web UI starts without them, and
  the first change wrote over the file. Now it is kept under another name, or read again.
- **No old temperature passes for that of now.** With hddfancontrol hanging or not running, the last
  ones stayed in the Drives tab, in the bays, in the tiles of the overview, in the log and in
  `/metrics`. Now they are not there, or say when they were measured.
- **Archiving, restoring or deleting a drive while settings are being saved** no longer brings the
  list of monitored drives back to the one of before. Nor does it lose the drive: one archived in
  those seconds was gone from the page, and an hour later its SMART data were deleted.
- **No drive keeps the others from their SMART self-tests.** An answer of one that the web UI does
  not expect cost the others theirs, and a drive in the middle of a test could be spun down.
- **No summary is sent twice, and no self-test starts twice,** in a container at its limit of
  processes; and a long self-test that began just as the web UI was stopped is not forgotten.
- **A SMART reading that fails is tried again a minute later**, as the log said, and not at the
  next run of its schedule, which may be a week away.
- **No urgent alert at a boot for what is only late:** a drive, or the chip of the fans, that
  comes after the web UI has two minutes to do so. The log and the page say at once that it is not
  there, as before.
- **Fans set with the `PWM` variable are the same fans after a reboot.** The web UI drove whatever
  was at their path. When the kernel had numbered the chips in another order, that could be an
  output of another chip, such as the fan of the processor or a pump, and the fan that you meant was
  not controlled. Fans chosen in the page never had this. From the first start of this release on
  each one is kept with its chip, and so is a sensor of `HWMONS`: look once at the **Fans** tab, and
  if the fans that it drives are the wrong ones, write the paths of now in the variable.
- **The page can be translated by the browser**, for a language that it does not have. At every
  round of the page, every 3 seconds, a quarter of the words of the overview came back in the
  language of before, for the browser to translate them again. Now only what has changed does.
- **Dates that cannot be taken for another day.** In English the page had the month first for
  everybody, so that 1/2/2027 was in January also for a British reader, or for one whose language
  the page does not have. Now it has the order of the browser. The notifications, the summary and
  the log had the day first, whoever reads them: now they have `2027-01-02 08:00`.
- **No false alarm on the health of a drive that has changed name.** With `DRIVES=/dev/sda …` in the
  environment a name can be another drive's after a boot. The counters of the two drives were one
  trend then, and one that had a few bad sectors for years could get the warning of a count that
  keeps growing. Now the trend begins again with another serial number. Better write the
  `/dev/disk/by-id/…` names, which stay, as the page does.
- **Fans on a chip of an I2C bus stay under control at every boot.** Some motherboards, such as
  older ones of Supermicro, have their fan chip there. The kernel counts these buses as their
  drivers are loaded, and can give one another number at the next boot: the fans were missing then,
  with an urgent alert, until you chose them again. So was a temperature sensor of the memory
  modules. Now the chip is found under the new number. Where its controller has several such buses,
  as that of AMD processors, the number alone could be that of another chip: there the chip is kept
  with the name of its bus, which does not change, from the first start of this version.
- **The guided setup ticks only drives that can have a temperature.** The list of the drives had
  mdadm arrays, LVM and encrypted volumes and optical drives too, and the guided setup ticked them
  by itself as hard drives, like the memory stick that Unraid starts from. hddfancontrol does not
  start with one of these: after the last step every fan ran at full speed. Now only drives are
  listed, here as in **Settings**, and those on USB, the volumes of a RAID controller and those of
  iSCSI are ticked only by you. If your fans always run at full speed, look for such a drive in
  **Settings**.
- **The guided setup can be done again without losing anything.** It began from nothing each time:
  the start and stop that the PWM test had found became the safe ones, the fan groups were gone, and
  so were the drives that are only monitored, with their SMART history an hour later. Now it begins
  with what is in force, and what you do not change stays: temperatures, mode and sleep that are none
  of its choices are one more, **As it is now**, and a drive or a fan that is not there at the moment
  is in the list, marked, as in **Settings**.
- **The PWM test can be done with warm drives.** It stopped as soon as one was at the maximum of the
  settings, 50 °C unless you changed it: with drives that are warm because nothing controls the fans
  yet, the values of the fans could not be found. Now the test stops only for a drive at 65 °C
  (80 °C for an NVMe drive), or when the temperatures stop coming in.
- **The PWM test watches the drives also in the guided setup.** It stops when a drive gets too hot,
  but only the drives that were saved were watched, and the guided setup saves at its last step,
  after the test. Now it watches the ones that you ticked there, and says why a test was stopped. In
  **PWM test** a warning says when no drive is chosen yet, so that nobody watches, and the README has
  the drives chosen first.
- **The fans of older chips are found.** The HP MicroServer N36L, N40L and N54L and many Supermicro
  motherboards of those years (Winbond W83795), boards with a Fintek F71882FG or its like, a Winbond
  W83627HF or an SMSC DME1737: their drivers keep the files of the chip in another folder,
  `/sys/class/hwmon/hwmon1/device/`, and the web UI said that there was no fan. With such a path in
  `PWM`, as the guide of hddfancontrol has it, no variable was used at all. Now these fans and
  their temperatures are there like all the others.
- **The fans on the outputs `pwm5` and `pwm6` of an SMSC DME1737** (or Asus A8000) can be controlled.
  These outputs are always in manual mode, which the driver lets nobody write: the web UI wrote it all
  the same, and stopped there with **Permission denied**.
- **Fans that Linux only shows are no longer offered.** On many MSI motherboards and some of ASRock
  (Nuvoton NCT6687D and its like) the driver of the kernel, up to Linux 7.4, shows the speed of the
  fans and cannot set it. The web UI offered them like any other, and whoever chose one read **Permission
  denied**, even with `privileged: true`. Now the **Fans** tab says why, and they are not in the lists
  to choose from. The README has what can be done about it. Nor does the page go on asking to choose
  fans where there is none to choose: the drives are measured and spun down without them.
- **Wherever fans are chosen, the page says which to leave out**: that of the processor or of a
  graphics card, and pumps. Only the guided setup said so, and of the processor alone, while the PWM
  test stops each fan that is ticked, for minutes, and the README said to tick every output with one.
- **The advice for drives that are not found is right.** It said that `privileged: true` was enough,
  but the names of the drives are there only with the volume `/dev:/dev:ro`, as in the example. The
  README now lists what a container made by hand needs, as on Unraid.
- **An AMD graphics card that sleeps is left asleep.** Linux puts one that nothing uses to sleep, and
  up to Linux 6.12 whoever reads its fan or its temperature wakes it up. The web UI did so every 30
  seconds, even if that fan is not among yours: the card used more power, and each wake-up left its
  lines in the log of the kernel. Now a card that sleeps shows without a speed or a temperature.
- **The fans of server boards are given back every time.** On many boards, such as those of
  Supermicro, the fan chip is on the SMBus, which the BMC uses too: what the web UI asks of the chip
  just then is lost. One such moment was enough, and a fan stayed at full speed after the web UI was
  stopped, until the host started again, or even at its last speed, with nobody to drive it. Now it
  is asked again. So is an extra temperature sensor there, which counted as gone for a minute, with
  every fan at full speed.
- **A drive that comes back under another letter is spun down again.** One that loses its
  connection for a moment, for a bad cable or a reset of its controller, can be `sdh` afterwards
  instead of `sdc`. hd-idle and hddfancontrol look at the names of the drives only when they start:
  that drive no longer slept until the next start of the web UI, and another one that got the old
  letter was taken for it. Now both start again within a minute.
- **An NVMe drive that can have more than one path shows its PCIe link** in the **Drives** tab, as
  the others do. Linux lists such a drive, as some of those for servers are, apart from its
  controller, and the tab said only "NVMe".
- **A SATA drive behind Intel VMD**, which the BIOS of many recent motherboards turns on, is shown on
  a SATA port of the board in the **Drives** tab, where it was on `vmd`.
- **Two web UIs at the same address, on two ports, no longer log each other out**, such as two NAS
  reached through SSH tunnels at `localhost`. Browsers do not tell the cookies of two ports apart.
- **The page says when it is the environment variables that have an invalid value.** It said that the
  saved settings had, and that the variables were used: none of them was, and no fan was controlled.
- **Quotes around the value of a variable do not count any more.** In a list of the YAML, such as
  `- ENABLE_TLS="true"`, Docker Compose leaves them there, and the web UI took that for a no: HTTPS
  was off, or the fan chips were not looked for, without a word. Drives, fans, networks and the port
  were refused. What such a variable says counts from this release on: look for one that you left
  there because it did nothing. Only the username and the password keep their quotes, as they may
  have some, and the log warns of it. It also tells of a value that is neither true nor false.
- **A monitor that asks with `HEAD`** gets the answer of a `GET` with `FORCE_HTTPS` too: it was told
  403 where the page is there.
- **The log says when the saved password or access token cannot be read**, because its file is
  damaged. The web UI asked for the first setup again, or refused the token, without a reason.
- The dark theme can be chosen also in a browser that lets the page keep nothing. The button stayed on
  the light one.
- **The label with the version of the Docker image is whole.** `docker inspect` showed `0.19` for
  0.19.0 and for 0.19.1 alike (`org.opencontainers.image.version`); from this release on it shows
  the full version, like the tag. The images already published keep the label they have. The
  version at the bottom of the web UI was always the right one.

### Security

- **What a damaged file holds stays out of the log.** One byte that is no text was enough, as a
  failing disk may leave one: with it in `/config/web/two-factor.json` the log, in the **Logs** tab
  too, had the secret of the two-factor login; with it in `/config/settings.json`, `docker logs` had
  the whole address for the notifications, with its token. If your log has a line with `Cannot read`
  and `UnicodeDecodeError`, set up the two-factor login again, or change that token.

## [0.19.1] - 2026-12-31

### Fixed

- **The Drives tab shows the temperature that a drive has now**, the same as the overview. It
  was that of the last SMART reading, which with the usual schedule can be 6 hours old: a drive
  at 45 °C could be there at 55 °C, in orange, and one in standby kept the temperature of
  before. Only the page was wrong: the fans follow the present temperatures. Where a SMART
  reading is all there is, as for a drive that is only monitored, the card says so. Under
  **Details**, the SMART attributes, which have a temperature too, now say when they were read.

## [0.19.0] - 2026-12-27

### Added

- **The app opens from TrueNAS and Unraid.** On TrueNAS the card of a new app has a **Web UI**
  button, from the last lines of the new `docker-compose.yml`. TrueNAS reads them only when an app
  is created: for the button in one that you already have, copy its YAML, delete the app, and
  install it again with the YAML and those lines. The settings stay in your dataset. On Unraid the
  **WebUI** entry of the container and its icon come with the image.
- **Two-factor login.** In **Security**, scan a QR code with an authenticator app: from then on the
  login asks for its code too, so a stolen password alone lets nobody in. Ten recovery codes let
  you in without the phone. It works with `WEBUI_USERNAME` and `WEBUI_PASSWORD` as well.
- **A forgotten password or a lost phone** no longer means deleting files by hand: the login page
  writes a one-time code in the log of the container, and with it you choose new credentials.
- **An access token for programs** such as Prometheus and Home Assistant, in the place of your
  password. It only reads `/metrics` and the API, and with the two-factor login it is their only
  way in.
- **The fans can go on without a dead drive.** By default they all run at full speed when a drive
  that they follow is gone, until it is back or you take it out in **Settings**. With the new
  variable `LEAVE_OUT_DEAD_DRIVES=true` they go on with the other drives within a few minutes,
  also when the drive is still there and no longer answers, which until now kept every drive
  from being measured. The drive is measured again when it is back, a fan that follows no other
  drive runs at full speed, and an alert tells you all the same.

### Changed

- **The temperatures that hddfancontrol logs at every measure stay in memory**, no longer in
  `/config`. With 8 drives its disk gets 56 MB of writes a day less, and a USB stick lasts
  longer. The log takes 256 KB of memory at most, and the old ones in `/config/templog` are
  deleted by themselves.
- **The Logs tab does not show the one-time codes of the login**, that of the first setup among
  them. They are in the log of the container, as before.

### Fixed

- **A full or read-only `/config`, or one whose disk does not answer, no longer puts every fan
  at full speed.** The fans go on following the drives; when it is full or read only a banner
  says that settings, names and history are not saved. Before, hddfancontrol ended, or hung,
  because its log was there.

## [0.18.0] - 2026-12-27

### Added

- **You choose how often the history is written** on the disk of `/config`: **Write history
  every** in **Settings → Advanced**, or `HISTORY_WRITE_S`, from 30 seconds, as it was, to an
  hour. The values are taken as often as before and wait in memory, and the page shows them
  all. With 8 drives and 6 fans the disk gets about 400 MB of writes a day, and 70 MB when
  they are written every 5 minutes: a USB stick or an SD card lasts longer. A power cut loses
  the values not written yet.
- **An alert names a drive that always says 0 °C.** The volume of a RAID card does, and so do
  some USB enclosures. The fans take such a drive for cold, however hot it gets, and
  stay at their minimum when they follow no other. The alert says what to do in **Settings**;
  the fans are controlled as before.
- **SAS drives go to sleep after the guided setup too.** With `ata`, the usual command type,
  they never did: a SAS drive does not know it. The new command type `auto` gives each drive
  the one it knows, `scsi` to a SAS drive and `ata` to the others, and the guided setup chooses
  it when there is a SAS drive among yours. Nothing changes in the settings that you have: if
  your SAS drives never sleep, choose `auto` in **Settings → Spin-down**.
- **The installer says when another service that drives fans is running**: `fancontrol` of
  lm-sensors, hddfancontrol by itself, CoolerControl, fan2go or thinkfan. Two programs on the
  same fans undo the work of each other.
- **A banner says when the files of `/config` cannot be protected**: on a Windows share open to
  everyone, or a FAT drive, there are no permissions that keep them from the part of the web UI
  that is on the network. Keep `/config` on ext4, XFS, Btrfs or ZFS.

### Changed

- **Livelier colours, and each with one use.** The bars and the edges have colours of their
  own: a warm drive is orange, and no longer brown. Green, orange and red say how something is,
  and nothing else. The bars of a phone's browser have the colour of the theme.
- **The cards of the drives are shorter**, without boxes in the box. The highest temperature that
  a drive is made for is in its **Details**.
- **In the bays a sign in the corner says that SMART has something to say**, and the edge only
  tells of the temperature: with an orange one it was not clear which of the two it was.
- **The overview says each thing once**, and the host has a card of its own.
- **What cannot be used now is not there.** In **Fans** a slider shows only while it can be moved,
  and a bar otherwise; in **PWM test** the results come with the first test.
- **In Settings the bar at the bottom has only Save and apply**, and covers less of a phone.
  **Back to environment variables** is at the top, beside where the settings come from, and
  only when there are saved ones; **Guided setup** is in the header, as in every tab.
- **An alert takes one line where there is room**, with what can be done at its end.
- **On a phone the header shows the state of the fan control whole.** The name of the program
  leaves it the room.

### Fixed

- **The lines of the charts can be told apart by everyone, however many drives you have.** Two
  of the eight colours were nearly the same to who does not see red or green. The ninth drive
  had the same line as the first: now it is dashed, and dotted from the seventeenth on. The
  speeds of the fans have no decimals there any more.
- **A SAS drive that was spun down wakes up again.** With the command type `scsi`, hd-idle
  stopped it, and behind most controllers (LSI and Broadcom among them) Linux does not start
  a stopped SAS drive again: whatever read it after the idle time got an I/O error, and the
  drive could drop out of its pool. Now it goes in standby, as hd-idle advises, and wakes up
  by itself in some seconds. If you spin SAS drives down, update, and restart the host if one
  of them no longer answers. Nothing changes for SATA drives and USB enclosures.
- **The fans follow the other drives while a SAS drive sleeps.** hddfancontrol ended a
  minute or two after a SAS hard drive had been spun down, and did not start again until the
  drive was awake: meanwhile no drive was measured, and every fan ran at full speed, with an
  urgent notification. The same for a USB enclosure that takes no ATA commands. The image
  and the bare metal tarball have hddfancontrol 2.1.2 with one change now, which solves it.
- **A SAS drive that sleeps is no longer an alert.** Each scheduled SMART reading that found
  one stopped raised "the SMART data cannot be read ()", without a reason, and its card lost
  the last data; and a scheduled self-test was sent to it. The same for a USB enclosure that
  takes no ATA commands. Now they are left alone, like the others. A SAS drive that is not
  ready because it cannot start any more is still an alert, which now says why.
- **The web UI starts also when `/config` is full or read only.** It ended at once, over
  and over, and nobody controlled the fans: a NAS that was started again with a full pool
  had neither the page nor the fan control. And a history that could not be opened for now
  was taken for corrupt, and set aside as `history.db.corrupt-…` though nothing was wrong
  with it. Now the web UI starts without the history, which goes on by itself once there is
  room. The fans run at full speed meanwhile, since the drive temperatures cannot be written
  there, and a banner says why, also when `/config` fills up later. A full disk under `/tmp`
  does not stop the start any more either.
- **The fans are controlled, and given back at the stop, also when the disk of `/config`
  does not answer** (its pool is suspended, for example, or its NFS server is gone). The
  web UI could end up waiting for that disk with all the rest of its work: the fans kept
  their last speed, however hot the drives got, and a stop of the container did not give
  them back to the motherboard. Now the control waits for no disk. The temperatures cannot
  be written there meanwhile, so the fans go to full speed, as whenever there are none for
  two minutes.
- **The same when the disk of the container's image does not answer.** Docker often
  keeps the images on the pool of the drives. The web UI stopped altogether at the next
  program it had to start from there, for a SMART reading for example, at the first
  alert it had to raise or the first error it had to log: a drive could reach any
  temperature with the fans at their last speed. Now only what needs the disk waits for
  it.
- **The fans go to full speed when the web UI itself hangs.** Should something else that
  nobody thought of hold it up, a part of it that does nothing else notices within 40
  seconds, and puts the fans that it controls at full speed until it goes on. The log
  says when that happened.
- **The alerts go out also when the disk of `/config` does not answer.** The web UI
  waited for its database, and no notification left, not even the one that says that the
  fans are at full speed; the **Drives** and **History** tabs went on loading for ever.
  Now only the history is missing until the disk is back, and the page says so. The same
  holds for a database that is damaged while the web UI runs.
- **A history that is damaged in one place mends itself.** After a power cut or a bad block the
  charts could fail for good, and the old samples were not deleted any more, until you removed
  the file by hand with all that it held. Now what can still be read, nearly all of it as a
  rule, goes on in a new file within minutes, and the old one stays next to it as
  `history.db.corrupt-…`: delete it when you like.
- **A drive that begins to fail raises its alert also when `/config` is full.** The
  first SMART reading that could not be saved ended the round: the other drives were not
  read, and neither the alerts nor the page knew of anything new.
- **When a drive disappears, the others are still measured.** hddfancontrol does not start
  with a drive that is not there. So when one that the fans follow was unplugged, dead or
  dropped by its controller, no drive had a temperature any more, until somebody took it out
  in **Settings**: no alert for another one that got hot, no history, an empty page. Now the
  others are measured, and an alert of its own names the drive and says what to do. The
  fans go to full speed within a minute, not only after five measures, since nobody knows
  how hot that drive gets; they follow the drives again by themselves when it is back. A
  drive that is still there but does not answer any more stops hddfancontrol as before:
  every fan at full speed, with an alert, and the **Logs** tab says which drive to take out.
  The same holds for another temperature sensor of **Settings** that is there but gives no
  temperature hddfancontrol can read: an error, as a graphics card that sleeps may give, or
  one below zero.
- **Another temperature sensor without a minimum and a maximum no longer stops the
  measuring.** It should only be shown and recorded. But hddfancontrol then looks for the
  critical temperature of the sensor, and ends when its chip gives none, as that of most AMD
  processors and many of those of a motherboard: no drive was measured, and the fans ran at
  full speed until the sensor was taken out or got a range.
- **A chip that changes hwmon number while the web UI runs is found within a minute, also
  when nobody writes to its fans.** In manual control a drive that got hot could find one of
  them still slow, for a minute at most, and another temperature sensor was read at its old
  path, which may be another chip's.
- **The choice between giving the fans back and leaving them at full speed at the stop
  counts at once.** Saved just before a stop, while the web UI was still restarting, the
  old one was used, and the log said the opposite of what it did.
- **A hot drive is one alert, also when it is measured seldom.** With **Measure every** at more
  than ten minutes the alert was over ten minutes after each measure and began again at the
  next: every time an urgent notification, and one that said that all was well with the drive
  as hot as before.
- **A NAS that sleeps sends no false alarm when it wakes up.** The last temperatures were
  hours old, and about every other time the web UI warned, before the next measure some
  seconds later, that the fans ran at full speed for safety: an urgent notification, and
  right after it one that all was well. The same happened on a board without a battery for
  its clock, when the network set the time after the start. The fans run at full speed
  until the next measure as before.
- **An odd answer of one drive no longer keeps the others from being read.** When the web
  UI could not make sense of the SMART data of a drive, those after it were not read, and
  one that began to fail raised no alert. Now it is an error of that drive alone.
- **A drive that is gone keeps its last SMART data.** The next scheduled reading wrote an
  error over them, so the card of a drive that died lost what it had said last, and
  **Archive** kept the error. The card now says that the drive is not there, and the
  `[temps]` line of the log that it is `gone`.
- **A drive that is gone can be found in Settings, to take it out.** It is in the table with
  the others now, as **Not found**. The page told you to remove it from the drives that
  control the fans, and it was not among them, but in the field **Other drives** below.
- **A notification that cannot be delivered is tried again.** It was lost: after a power
  cut, when the NAS is up before the router, that was the message of the drive that did not
  come back. Now it is tried for up to a day, at once with the next message or when you put
  the address right, and one that arrives late says when it was written. One that the server
  took is not sent again when it gives no answer, or an error, since it may have arrived; nor
  does an answer that will be the same tomorrow (a wrong address or token) start new tries.
- **A long notification arrives as text, and arrives.** ntfy takes 4096 bytes in a message.
  What the quiet hours had held, or a summary of many drives, could be longer, above all in
  Russian, Arabic, Hindi or Japanese: it came as a file, and a server of your own that takes
  no files refused it, so it was lost. Now it comes in parts.
- **Settings** and the guided setup now say that the drives that hold `/config` never sleep:
  the web UI writes the temperatures and the history there. On a NAS whose apps are on its
  hard drives nothing told why they were never spun down. An SSD is the place for it.
- The Docker image has the packages of Alpine as they are on the day it is built, also those
  of the base image. A scanner found holes in its busybox that Alpine had already closed;
  the web UI does not use what they are in.
- The texts of the light theme are a little darker: links, buttons and above all the
  warnings, orange on cream, were hard to read in the sun or for whoever does not see well.
  In the dark theme the text of the buttons was.
- **A tab that you tap comes into sight.** Below some alerts, above all on a phone, or with
  the page scrolled down, its beginning stayed off the screen, as if nothing had happened.
  The guided setup went back to the alerts at each step.
- The alerts at the top of the page are no longer drawn again every 3 seconds when nothing
  changed: a screen reader read them out each time, the keyboard lost the button it was on,
  and their text could not be selected to copy it. The same for the fans of the **PWM test**
  and for the **Overview**, where the icons of the fans began to turn anew each time.
- In **Settings**, a screen reader now says what the fields in the tables are: the start and
  stop value of a fan, the range of a sensor, the name of a drive.
- A bay map with too many rows or columns said "Must be between {min} and {max}.", with no
  numbers.
- On the Dell laptops whose fan mode Linux can write but not read (`dell_smm`), the fans go
  back to the BIOS at the stop. They stayed at full speed until a reboot.
- With the high contrast of Windows the open tab can be told from the others, and the legends
  of the charts have their colours again.
- With larger text chosen in the browser, all of the page grows. Most of it stayed as it was:
  only the titles and the notes grew, and the names were smaller than the notes under them.
  On a phone everything still fits, up to twice the usual size: the temperatures, the button to
  leave and others would end up beyond the edge.
- **The page says when the server no longer answers.** When the NAS was switched off or the
  network went away, it could go on showing the last temperatures for minutes as if they
  were those of now. Now it says so within about 20 seconds. The same when a proxy in front
  of the web UI answers with its own login page because its session is over.
- In the **History** tab the charts are those of the window chosen last. A long one, such as
  a year, could answer after the one chosen next, and was drawn over it for up to a minute.
- On a phone the page no longer slides sideways when the state in the header is long, as at
  the first start (**Waiting for settings**), or when a drive has a very long name: the
  buttons always fit. Nor does it when an alert names a drive with a long name, or on an
  iPhone in **Settings**, where the menu of the names of a drive did it.
- On an iPhone the window with the details of a drive stays between the bars of Safari. It was
  a little higher than the room there is, and its close button could end up under them.
- **A drive that you add to the monitored ones is in the Drives tab within a minute.** It was
  not there until the next scheduled reading, up to 6 hours later, or until you pressed **Read
  SMART now**. And the tab shows the new data after every reading: it missed the short ones.
- On an Android phone the ticks in the tables of **Settings** are under their title, not in the
  middle of the space next to it.
- The summary tells drives of the same model apart: one without a name of its own has
  `(sda)` after its model, as in the alerts.
- A drive whose name in `/dev/disk/by-id` has a `#` or a `=` can be chosen: the settings
  refused its path.
- **The log no longer fills with a line or more at every measure.** hddfancontrol wrote
  `Fan /bin/true speed set to 33.3%`, the speed of a fan that does not exist, and the
  temperature of each extra sensor: thousands of lines a day, which pushed the alerts and the
  warnings out of the **Logs** tab in a few hours. The `[temps]` line says it all, when
  something changes.
- On bare metal, with a system language that is not UTF-8, `journalctl` showed each line with a
  temperature as "blob data", and a line with a name in another alphabet was lost. The log is
  always UTF-8 now.
- **Requests that are no valid HTTP no longer fill the log.** Each left a dozen lines, before
  any login: a scanner of the network, or a device that speaks something else on that port,
  pushed the lines that matter out of the **Logs** tab. Now there is one line an hour for
  each address. The answer to such a request named the versions of Python and aiohttp too.
- **The drives are measured at least every minute while you move the fans by hand, and
  during a PWM test**. With a long **Measure every** the test could be over before the first
  measure: no hot drive would have stopped it.
- **The history works on mergerfs** (usual on OpenMediaVault) also with `cache.files=off`, and on
  other file systems that cannot share memory between programs. There was none, nor the SMART
  data and the notes on the alerts after a restart, and the log said `disk I/O error`.
- **With `/config` on a Windows share somebody can log in.** The credentials of the first setup
  could not be saved there. They last until the next start now, as on a FAT drive: the README
  says where to keep `/config`.
- **On bare metal the web UI starts also after an upgrade of the distribution.** Its packages were
  in a folder of the Python that it was installed with. With a newer one (Debian 12 to 13,
  Proxmox VE 8 to 9, each new Fedora, Arch) the service did not start any more, and nobody
  controlled the fans. Run `install.sh` of this release once, also when yours no longer starts:
  from then on an upgrade needs nothing.
- `install.sh` takes a newer Python that is installed next to an old one: on RHEL 9, Rocky and
  Alma, whose `python3` is 3.9, install `python3.12`; on Ubuntu 22.04 `python3.11-venv`.
- On a hardened host, whose `umask` is 027 or 077, `install.sh` made a program that only root
  could read: the web server, which is not root, could not start.
- `install.sh` says where the setup code of the first visit is and, where a firewall keeps the
  other computers out of the page, as on Fedora Server, RHEL and openSUSE, how to open the port.
- **HTTPS comes back after a first start on a full disk.** The two files of the self-signed
  certificate were left empty there, and nothing made them again: the web UI stayed without
  HTTPS at every start, until somebody deleted them by hand. A power cut right after the
  first start could do the same. Now an empty certificate is made again, and with the disk
  still full the web UI starts over plain HTTP, as it says in the log.
- **A `TZ` that is no time zone is named in a banner.** `Europe/rome`, `Rome` or `CEST` meant UTC,
  without a word: the schedules and the quiet hours were an hour or two off.
- **An empty or wrong `WEBUI_PORT` no longer leaves you without the page.** The usual port is
  used, and the log says so. When the port cannot be opened (another program has it, or it is
  under 1024 on bare metal), the log says that in a line, and not with a traceback at every try
  after a line that said it was listening.
- **You can log in over plain HTTP also after a login over HTTPS.** The same port answers both,
  but a browser that had logged in at `https://` came back to the login page at `http://`, with
  the right password and without a word, for up to a week.
- On an iPhone the page no longer grows when you tap a field, at the login already, where you had
  to make it smaller again by hand each time.
- On a phone the login no longer fails for the capital letter that the keyboard of an iPhone
  puts at the beginning of the username, or for the space that one adds after it.
- The arrows of the temperature fields of **Settings** stop where the web UI does: at 80 °C, or
  70 °C for the own limits of a SATA or SAS drive. They went on up to 120 °C, which cannot be
  saved.
- **You can log in behind every usual reverse proxy.** With nginx or Apache as they come, or
  with Nginx Proxy Manager before 2.17 on a port other than 443, the login only answered
  `Request refused.`, and the log said nothing. Where the web UI cannot know its own page by
  itself, the log now says what to set, and the README has a part on reverse proxies.
- A host name with an underscore, such as `hddfancontrol_webui`, is one like any other. nginx
  gives the name of the container that it asks, and the only answer was `Bad Request`. What is
  no host name at all leaves a line in the log now.
- With `FORCE_HTTPS`, behind a reverse proxy that does not say that the browser uses HTTPS, the
  page was loaded again and again, without end. Now it says what the proxy has to send.
- **With an address in `WEBUI_HOST` the container is no longer unhealthy.** Its health check
  asked 127.0.0.1, where the web UI does not listen then. And `WEBUI_HOST=::` stands for every
  address now, IPv4 and IPv6: it took IPv6 alone.
- **With a full `/config` the summary is sent once.** The web UI could not write down
  that it had sent it, and sent it again every 30 seconds until there was room. In the
  same way a scheduled short self-test started again as soon as the one before was over,
  for three hours.
- **The errors of the page can be read.** Most of them were shown among the notices that
  the page draws again every 3 seconds, and went away with those: at once after
  **Restart** or **Noted, hide**, so that pressing **Restart** during a PWM test seemed
  to do nothing. Now an error stays for 20 seconds or until you hide it, and one about
  the history or the drives for as long as they cannot be read.
- **Stopping the web UI right after a crash no longer leaves the fans without control.**
  A run that is killed (out of memory, `docker kill`) leaves its fans in manual mode, and
  the next one gives them back once it has looked for the sensors: a few seconds, but
  minutes on some hosts. Stopped before that, it left them at their last speed, maybe a
  low one, with nothing watching them until the next start or a reboot. Now they go back
  to the motherboard at the stop too.
- **Closing the terminal gives the fans back.** Started by hand, or with `docker run` without
  `-d`, the web UI ended at once when its terminal was closed or the SSH connection dropped:
  the fans stayed at their last speed, with nobody to change it when the drives got hotter.
  Now it stops in order, as with `docker stop`. With `nohup` it goes on.
- `--version` and `--help` are answered. The program ignored what was on its command line, and
  whoever asked its version started a second copy, on the same fans as the one that runs.
- **A fan that another program gives back to the motherboard is taken again.** The web UI
  put its fans in manual mode once. When `fancontrol` was stopped after that, or the
  module of the fan chip was loaded again, they went back to automatic mode, and many
  drivers (adt7475, amc6821 and others) then take every speed without an error and ignore
  it: the page showed speeds that the fans did not have, and full speed for a hot drive
  reached none of them. Now the web UI checks the mode before every speed, and the log
  says when a fan had been taken back.
- **In manual control, full speed for a hot drive reaches every fan even when two fan
  chips change places.** When their modules were loaded again and each got the hwmon
  number of the other, one fan could be put at full speed twice, and another never.
- **The sliders of manual control work when no drive is chosen**, whatever the last
  temperatures in the log were. If a drive was over its maximum when the drives were
  taken out of the settings, even weeks before, manual control took it for hot now: the
  chosen fans went to full speed and no slider did anything.
- A fan moved by hand goes back to the motherboard also when its chip changed hwmon number
  meanwhile and then refused every write for a while.
- **A backup that is refused no longer leaves fans without control.** An import first looks
  for the fan chips. When one had just come back, or changed its hwmon number, and the
  backup was then refused, its fans stayed without control until the next restart.
- **A PWM test can be cancelled at any moment with Python 3.11** too (bare metal on
  Debian 12, Proxmox VE 8 or OpenMediaVault 7). When a drive got too hot, the web UI was
  stopped or you pressed **Cancel test** just as the test of a fan ended, it went on with
  the next fan. The Docker image has a newer Python and never had this problem.
- **A PWM test cancelled as it begins gives its fan back.** Before it takes the fan the web
  UI saves how it found it, which can last seconds on a slow disk. A test cancelled
  meanwhile gave the fan back first and took it after that: it stayed at its last speed,
  even stopped, with nobody driving it, until the control started again.
- **Fan control starts again by itself after an error that nobody expected.** The web UI
  also restarts it by itself: when a fan chip is back, when the page of manual control is
  closed, at the end of a PWM test. An error just then (a container at its limit of
  processes, for example) left the fans to the motherboard until somebody pressed
  **Restart**. At the end of a PWM test it was worse: the test never counted as over, so
  the web UI refused every change, and the tested fan could stay stopped. Now it tries
  again every minute until it works, and a stop gives the fans back whatever went wrong
  before.

## [0.17.0] - 2026-12-25

### Added

- **The Fans tab names a fan chip that the kernel has no driver for.** Some motherboards
  have two fan chips, and Linux may know only one: the web UI then showed a few outputs at
  0 RPM, or none, and never said why, while the BIOS showed every fan. Now a note in the
  **Fans** tab and a line in the log name the chip that the sensor scan found, such as the
  ITE IT8686E with Linux 6.18. The note goes away by itself once a driver reads the chip,
  with a newer kernel for example. The hardware support request lists the chips of the
  scan too.

### Changed

- **The English texts were proofread.** The page sends you to the **Logs** tab by its
  name, the ready-made schedules give the time as 3:00 or 22:00, a few sentences that
  could be read in two ways say what they mean, and the noun is "spin-down" everywhere.
- **Every translation was read again as a native speaker reads it**, all 544 texts in
  each of the ten languages. The same thing has the same name on every tab, sentences that
  followed the English word for word are reworded, and the hint for TrueNAS names its
  menus as TrueNAS translates them. Some texts were wrong: in German the parking of a
  drive's heads was called charging cycles, and "on days of the week" meant working days;
  in Hindi "Move bay" said "Delete bay", and Hindi and Arabic did not say whether a
  schedule at 3:00 or 9:00 was in the morning.
- **Numbers are written as your language does:** "48,3 °C", with a comma, in Italian,
  Spanish, French, German, Portuguese and Russian, in the page and in the notifications.
  The speed of a fan is in U/min in German and in об/мин in Russian, as in their other
  texts. The log, the CSV export and `/metrics` keep the point.
- **The History tab opens much faster with many days of data.** With 8 drives and 6 fans,
  30 days took more than a second of a fast processor and a year 17, and the page asks
  again every minute while the tab is open. They now take 0.1 and 1 second.
- The bare metal tarball carries multidict 7.3.0.

### Security

- **The password can no longer end up in the address of the login page.** The form was taken
  over by the page only after its texts had been loaded. Sent in that moment, by Enter or
  by a password manager on a slow network, it was sent by the browser itself, with the user
  name and the password in the address: so in the history of the browser, and in the log of
  a reverse proxy. Now the button works only when the page is ready, and the browser is
  told never to send a form by itself.

### Fixed

- **The sensor scan can no longer block the second fan chip of a Gigabyte motherboard.**
  Many of them have two fan chips, and `sensors-detect`, which the Docker image ran at
  every start, can block the second one. On the recent motherboards no driver finds that
  chip any more, and even the BIOS may not be able to set it up, until the power is cut.
  The web UI now loads the driver `it87` there, which since Linux 6.10 finds the chips
  without disturbing them, also some that `sensors-detect` does not know (the IT87952E),
  and runs `sensors-detect` only when the driver finds none. **If fans are missing on a
  Gigabyte motherboard, often those of SYS_FAN4 to SYS_FAN6, shut the machine down, unplug
  it for a minute and start it again.** On bare metal do not run `sensors-detect` by hand
  there either: the README says what to do instead.
- **Downloading the history as CSV can no longer stop the web UI.** The file was built
  whole in memory. With 8 drives, 6 fans and a week of data or more, that took over 250 MB,
  more than the limit of the example `docker-compose.yml` (256 MB for everything) and of
  the bare metal service (192 MB): the system then killed the web UI, and the fans stayed
  at their last speed until it had started again. The file is now sent while it is read,
  with 20 MB of memory, and the download starts at once.
- **hddfancontrol's old temperature logs no longer pile up, nor stop it.** It kept a file
  for each day in `/config/templog`, for ever, and nothing reads them: the **History** tab
  has its own database. Worse, when one of them was missing, deleted by hand or lost in a
  power cut, hddfancontrol stopped at midnight (UTC) and at every new start, and the fans
  ran at full speed until the folder was emptied. Now only the log of the day before is
  kept, and the older ones are deleted at the first start.
- **Spin-down works for a drive that a virtual machine or LVM uses whole.** hd-idle 1.21
  looks only at the partitions of a drive, or at the first volume on it. A drive with
  partitions passed whole to a virtual machine (on Proxmox VE for example), or a whole
  drive with more than one LVM volume, seemed idle: it was spun down once, even while it
  was being read, and never again after it woke up. The hd-idle of the image and of the
  bare metal tarball now counts all the I/O of the drive. With Linux 5.5 to 5.17 nothing
  changes: those kernels count SMART readings as I/O, and a monitored drive would never
  sleep.
- **Spin-down no longer interrupts a SMART self-test.** A self-test does no I/O that
  hd-idle can see, so a drive with a spin-down time (10 minutes by default) could be
  stopped in the middle of its test. Now a drive is left alone while its test runs, and
  its SMART data is read every 5 minutes meanwhile, so the result shows as soon as the test
  is over. A test started elsewhere, by TrueNAS for example, is protected from the first
  SMART reading that sees it. The **Drives** tab also says that a test is running on a SAS
  drive, and on a drive that is tested for the first time.
- **The sensor scan finds the fan chip even when `i2c-dev` cannot be loaded.** In the Docker
  image, without `/dev/i2c-0` sensors-detect gave up before it looked for the fan chips,
  which are not on that bus. The web UI then named only the module `i2c-dev`, and the one
  of the fan chip came out after that was loaded on the host and the scan repeated. Now
  both are named at the first scan.
- **A backup finds its fans again on their chip.** An import took each fan, sensor and
  name at the path it had on the day of the export. After a boot that had changed the hwmon
  numbers, or on another machine, that path could be a fan of another chip, which was then
  driven with the values of the first. Now each one is looked for on the chip that the
  backup names, and a fan whose chip is not there is shown as missing and left alone.
  Backups made by earlier versions work too.
- **Texts that stayed in English in every language are translated:** the periods of the
  **History** tab ("7 d", "1 y") and, in the details of a drive, the power-on time, the
  form factor and the last self-test. The reason of a failed self-test keeps smartctl's
  words. Screen readers name the lists of the **History** and **Logs** tabs in the
  language of the page.
- **Words are no longer cut in two.** The last page of the guided setup split
  "Temperatures" at any width; on a phone, so did the titles of a drive's attributes and
  of other tables. A sleeping drive no longer leaves its card in the languages that need
  more words for "asleep".
- **The bays are readable however many there are in a row.** With nine or more in a row on
  a wide screen, or four on a phone, the temperature left its tile and the name was cut to
  a letter or two. The text now goes under the drawing of the drive when a tile is too
  narrow for both, and a row that does not fit the screen scrolls sideways.
- **Arabic:** the labels of the charts are no longer cut or drawn over the lines, a path
  keeps its first slash and "48 °C" its order inside a sentence, a name too long for its
  place loses its end instead of its beginning, and the log reads from left to right.
- **A temperature sensor has the same name on every tab.** The **History** tab called one
  "coretemp.0/1 · coretemp.0/1" instead of "coretemp · Package id 0", and **Settings**
  called one that is not on the host "· not found".
- **Manual control says how to leave full speed after a drive got too hot.** The fans stay
  at full speed until you leave manual control, even once the drive has cooled down; the
  message said only that they do (the other two said it already).
- **A count of one reads right:** no more "1 restarts", "1 drives with their own limits"
  or "1 days".
- With more than 26 drives, the lists put them in the order of their names: sdaa comes
  after sdz, no longer between sda and sdb.
- The log writes the limits of a single drive in words ("max 48 °C"), no longer as Python
  data ("{'max': 48.0}"). With `RESTORE_FAN_SETTINGS=false`, it says at the stop that the
  fans are left at full speed, no longer that they are given back.
- **`install.sh` prints the address with `https://`.** It printed `http://`, though
  HTTPS is on unless `ENABLE_TLS=false`: the page opened with a warning that the
  password would cross the network in clear text. Where the `hostname` program is not
  installed, as often on Arch, the address had no name in it.
- **A page left open no longer saves a fan or a sensor where it was before.** The page
  read the settings only when it was loaded. Opened while the chip of a fan or of a
  temperature sensor was missing (its module not loaded yet, for example), it kept the
  old place when the chip came back under another hwmon number, and the next save,
  whatever was changed, sent that place back. The sensor was then missing for good, with
  the fans at full speed if it had a range; the fan made the save fail until the page
  was loaded again. The page now follows the settings by itself, and a save made from
  an older page finds the fans and sensors where they are now. What you are typing in
  **Settings** stays.
- **A fan is never taken for the output of another chip while the web UI runs.** When a
  chip lost its hwmon number to another one (a module loaded again, a USB fan controller
  plugged in again), the web UI went on writing the old place: it drove the other chip's
  fan and left its own at the last speed, without a word, and gave the other chip the
  wrong mode at the end. It now checks the chip at every write, and writes nothing when
  it is not there.
- **A fan whose chip refuses its old mode is left at full speed.** When control ends,
  each fan gets the mode it had before. A chip can refuse it (the adt7475 driver does
  after its module is loaded again), and the fan then stayed at its last speed, however
  low, with nobody driving it.
- **A fan goes back to its chip even when the chip was away at that moment.** The chip of a
  fan can go away for a while: its module is loaded again, a USB fan controller is
  unplugged. If meanwhile the fan left the settings, or manual control or a PWM test ended,
  the fan came back at its last speed, or stopped, and nobody drove it until the web UI
  started again. It now gets its own mode back within a minute. In manual control, full
  speed for a hot drive also reaches a fan whose chip changed its number.
- **A wrong clock no longer keeps the fans at full speed.** When the clock was set back, or
  was behind after a boot (an empty battery on the motherboard and no network), the new
  temperatures looked older than the last ones and were ignored, until the clock caught
  up. Nor can an old temperature pass for a new one any more after the clock was set back.
- **Self-tests, summaries and SMART readings run again after a start with a wrong date.**
  When the date of the machine was ahead and was set right later, the scheduled self-tests
  and summaries waited, without a word, until that date came, and so did the SMART readings
  until the next start.
- **A chip that goes away or changes number is found without restarting the
  container.** Only a new start of the container found it; **Restart** did not. The web
  UI now looks for it within a minute, and at every restart, save, manual control and
  PWM test. A fan whose chip is gone is then reported missing, not as a fan that cannot
  be written, and controlled again when it is back.
- **A temperature sensor that goes away no longer stops the temperatures.** When the
  chip of a chosen sensor disappeared while the web UI was running, hddfancontrol
  stopped at every try, so no drive was measured and the fans stayed at full speed until
  the settings were saved or the container was started again. The drives are now measured
  without it within a minute, as at a start.
- **A restart can no longer make a processor a hot drive, not even for an instant.**
  0.16.0 closed most of that gap; if hddfancontrol restarted with one sensor fewer
  exactly while its last reading was being read, a sensor could still count as a drive.

## [0.16.0] - 2026-12-18

### Added

- **The other temperature sensors follow their chip.** Like the fans, each sensor
  chosen in **Settings** is now saved with its chip, and found again when the hwmon
  numbers change at a boot (`hwmon3` becomes `hwmon4`). Before, the sensor was only a
  path: after such a boot it could be the temperature of another chip, read with the
  range you had set for the first, and nothing said so. The settings are updated by
  themselves at the first start. The sensor of an NVMe drive stays with its drive also
  when the kernel numbers the drives the other way round at a boot (`nvme0` and `nvme1`
  change places).
- **Alert for a temperature sensor that is not found.** When the chip of a chosen
  sensor is not on the host (its module is not loaded, for example), the page and the
  notifications name it. It is looked for again every minute and after **Scan again**.

### Changed

- **A temperature sensor that is not found no longer stops the temperatures.**
  hddfancontrol does not start with a sensor it cannot read, so no drive was measured
  either: the page showed no temperature and the fans ran at full speed, with only an
  error of hddfancontrol in the log. It now starts without that sensor. The drives are
  measured, and the fans run at full speed only while the missing sensor has a range,
  since nobody knows what it would ask for; a sensor without a range changes nothing.

### Fixed

- **The settings can be saved while the chip of a fan is missing.** With a chosen fan
  whose chip is not found (its module is not loaded, for example), every save was
  refused with "This PWM output does not exist on the host", whatever was changed,
  until the chip was back or the fan was taken out of the settings with its values. The
  fan is now saved as it is, and controlled again when its chip is back.
- **A fan that does not exist is refused whatever its path points at.** Saving settings
  with a PWM output the host does not have is refused, but one in the folder of a chip
  that is there (`hwmon2/pwm9`, on a chip with fewer outputs) was saved as a fan whose
  chip is missing. The page never sends such a fan; a program using the API could. It
  was never written. A fan set in the environment, or saved by a version older than
  0.2.0, whose file is not there is no longer tied to the chip that has its hwmon
  number at that boot.
- **The drawing of a hard drive stays inside its outline.** In the map of the bays, the
  back of the arm that carries the head crossed the right edge of the drive while the
  arm moved, and a part under it covered half of that edge.
- **Taking a temperature sensor out of the settings can no longer raise a false "drive
  hot" alert.** For the instant between the save and the restart of hddfancontrol, its
  last reading was read with the new settings, and the sensor taken out counted as a
  drive: when the alerts were checked right then, a hot processor was reported as a
  hot drive. Rare, but possible at every such save.
- **A fan chip with an unusual name can no longer make the saved settings
  unreadable.** The chip of each fan is saved with the settings, and a name with a
  character the settings do not accept (a space, for example) would have been saved at
  one start and refused at the next, which then used the environment variables. Such a
  chip is no longer saved: its fan is controlled at the path it was chosen with. No
  chip named so is known.

## [0.15.0] - 2026-12-17

### Added

- **Alert for a fan that cannot be controlled.** When the PWM value of a chosen
  fan cannot be written for 2 minutes (the driver answers an error), the page and
  the notifications say so, with the error, in the quiet hours too. It was only a
  line in the log, repeated at every step; it is now logged once.

### Fixed

- **`TZ` now works in the Docker image.** The image had no time zone data, so a zone
  such as `Europe/Rome` was silently taken as UTC: the SMART reads, the self-tests, the
  summary and the quiet hours ran at UTC times. If you had shifted a schedule to make
  up for it, set it back to local time.
- **A missing fan no longer takes another one, and the settings, with it.** When the
  chip of a chosen fan was gone at a boot and another chosen fan had moved to its old
  hwmon number, neither was controlled. The settings were saved with the same fan
  path twice, so the next start refused them and used the environment variables. The
  fan that is there is now controlled, and settings saved that way are read again.
- **Fan control that fails to start is tried again.** An error at the start was
  logged once, and the fans stayed as the board drives them until somebody pressed
  **Restart**. The web UI now tries again until it works: after 5 seconds, then less
  often, up to once a minute.
- **A fan that stopped while the web UI was off now raises its alert.** Only a fan
  seen turning since the last start could be told stopped, so one that died with the
  NAS off, or before an update, was never reported. The fans seen turning are now
  remembered. After this update, each fan has to be seen turning once.
- **A fan the board took back is put under control again.** When the value of a fan
  is refused, its output is set to manual mode again before the next try. That was
  done only once, at the start: after the module of the chip was loaded again, some
  chips could refuse every value until a restart.
- **A missing fan no longer takes the speed of another one.** When the chip of a
  chosen fan was gone and another chip had its place in `/sys`, the fan found there
  could raise the alert of a stopped fan.
- **Two fan chips that swap their hwmon numbers no longer mix up their fans.** After
  such a boot each fan was still driven right, but a name given to a fan could end
  up on the other one, and the alert of a worn fan could compare the two.
- **`TLS_CERT` and `TLS_KEY` may be symbolic links**, as certbot gives them in its
  `live/` folder (mount the whole `/etc/letsencrypt`). Such a pair was not copied
  for the web server, and HTTPS stayed off when it could not read the key itself.
  Links are followed only where the user of the web server cannot change them.

## [0.14.3] - 2026-12-17

### Changed

- **A restart no longer sends again the alerts you took note of.** The urgent
  ones (a hot drive, fans at full speed, a failing or missing drive, missing
  fans) still go out at every start.

### Fixed

- **Settings saved in the first minute after a start no longer run fan control
  twice.** The web UI answers while the sensor modules are still being looked
  for. Saving the settings, pressing Restart, or starting manual control or a PWM
  test in that time left a second hddfancontrol and a second fan control loop
  running until the next restart of the container, out of reach of Restart and of
  the PWM test.
- **A PWM test cancelled just as it ends always gives the fans back.** In that
  instant the cancel could skip the last step: the test counted as running for
  good, and every change was refused until a restart of the container.
- **In manual control, a fan that does not take full speed is tried again.** When a
  drive got hot and the write failed, that fan stayed at the speed you had set
  until manual control ended. Full speed is now written again at every check.
- **An extra sensor listed twice no longer hides a drive from fan control.** With
  the same input twice in `HWMONS` (the page does not allow it), or under two
  paths, the last drive was taken for a sensor: its temperature did not move the
  fans, and its maximum was not checked.
- **The Overview no longer counts the extra sensors as drives.** A CPU or chipset
  sensor chosen in Settings was listed as a drive, could be the "hottest drive"
  and turned red at the limits of the drives. It now has its own line, with the
  name of its chip and the colors of its own range.
- Saving the settings, a restart or a PWM test while a drive was hot sent "over" and
  then the same alert again, and dropped the note taken of it. The alert now waits for
  the next temperatures.
- A drive that `smartctl` cannot talk to because it does not recognize its type, as
  behind some USB enclosures, showed SMART as healthy, and a self-test on it as
  started. It now shows as unreadable, with the message of `smartctl`.
- Three kinds of malformed requests to the login (half a Unicode character, an unknown
  charset, an invalid `Origin`) were answered with an internal error and a traceback in
  the log. They are now refused like any other bad request.
- **Take note** of an alert with a full or damaged `/config` gave a generic error and
  hid the alert until the next restart. It now says that it could not save, and the
  alert stays.
- Saving the **Settings** while a controlled drive was not on the host, or one written
  under **Other drives**, removed its own temperature limits and its place in the fan
  groups. Those drives now show in both lists and keep them.
- Saving the bay map while one of its drives was not on the host emptied its bay.
- The guided setup could not save when a drive left out of it had its own limits, or when
  the target of the auto mode was over the chosen maximum. When a fan could not be
  written during **Identify**, manual control stayed on as long as a page was open.
- The **Logs** tab can show the lines of the web server (`gateway`) and of the changes
  made (`audit`) alone, like those of every other source.
- The alert of the fans held at full speed always said that no drive temperature came
  in, also when a drive was at its maximum during manual control or the fan control
  had an error. It now names the three causes.
- Importing a backup file whose settings are empty showed nothing; it now says that the
  file is not valid.
- The help of **Other temperature sensors** said that a sensor without a range
  still counts in curve mode. Since the web UI drives the fans itself, it is only
  shown and recorded, in every mode.

## [0.14.2] - 2026-12-17

### Fixed

- **A drive that goes from a SMART warning to failing is now reported.** The
  alert already on was only updated: no notification was sent, the page still
  showed a warning, and it could stay hidden if you had taken note of the
  warning. It is now a new, urgent alert. A failing drive whose alert you had
  hidden shows once more after the update.
- **Alerts you took note of stay hidden after a restart.** The first check after
  a start runs before the first temperatures and the fan wear check: it took a
  hot drive or a worn fan for solved, forgot the note, and showed the alert
  again a moment later.
- **They stay hidden when a drive changes its letter.** Linux can give a drive
  another `sdX` name at every boot, and the note kept that name: the same SMART
  warning looked new. It now follows the drive itself, and renaming a drive no
  longer shows its hidden alerts either.

### Changed

- The bare metal tarball carries idna 3.22.

## [0.14.1] - 2026-12-10

### Security

- **The Docker image uses aiohttp 3.14.5.** It moves to Alpine 3.25, whose
  aiohttp has the fixes for the advisories that affected the 3.13.5 of
  Alpine 3.24. This ends the known issue of the releases since 0.9.0: the
  image is now on a par with the bare metal package, which already needed
  3.14.4.

### Changed

- The bare metal tarball carries idna 3.21.

## [0.14.0] - 2026-11-27

### Added

- **The web UI speaks German, Brazilian Portuguese, Russian and Japanese.**
  Pick the language from the flag in the header, or let the browser choose;
  the alerts can be sent in it too (Settings → Notifications, or
  `NOTIFY_LANGUAGE`).

### Changed

- **Failure risk and life no longer frighten for nothing.** The failure rate
  of a drive is now the rate of drives of its age in Backblaze's 2025 data
  (about 1.4 % a year until around 8 years), raised by how much its SMART
  counters raise it; a hard drive shows the chance it still works in 1, 3
  and 5 years instead of a number of years left; seven colours from green to
  red replace three levels, and counters above 0 take their own colour
  instead of always red.

### Fixed

- **A healthy hard drive showed "medium" risk and almost no life left.** A
  clean count of spin retries read as 5.5 % a year, and the life of a hard
  drive ended at 5–7 years of power-on time.

## [0.13.0] - 2026-11-22

### Added

- **A newer release is named in the footer.** Once a day the web UI asks
  GitHub for the latest release; when it is newer than the one running, the
  footer links to it. Nothing about the host is sent, nothing is installed,
  and `CHECK_UPDATES=false` turns it off.

### Changed

- **Drive details in a window.** **Details** on a drive card opens its SMART
  table, attributes, failure rates and trend in a window over the page, so
  the Drives tab stays short.
- A drive card that shows an estimated life left now says, on the card itself,
  that it is only a statistical estimate that may not match reality.
- The title of the failure rates under **Details** names only their source,
  Backblaze's data.

### Fixed

- **A broken `settings.json` no longer deletes history or SMART data.** While
  the file could not be used, the hourly cleaning followed the environment
  that stood in for it: it could delete the SMART data and trend of drives the
  file monitored, and samples the file kept for longer. Nothing is deleted
  until the file is fixed, and the log says so once.
- **Archiving or deleting a drive no longer overwrites a broken
  `settings.json`.** While the file could not be used, the change saved the
  environment variables that stood in for it over the file. It is now refused
  with a message that asks to fix or reset the settings first.
- **A drive that hangs when opened no longer keeps the fans from starting.**
  The startup checks open every drive, and the fans and the sensor scan
  waited for them: an `open()` stuck on a dying drive left the fans
  uncontrolled. The checks now run beside the start, and their banners show
  once they end.
- **An archived drive added back in Settings is no longer stuck.** It stayed
  marked as archived while monitored, so it could be neither restored nor
  deleted. Saving or resetting the settings now takes the mark off every drive
  they monitor, and restoring a drive that is monitored already only takes its
  mark off.
- **An archive that cannot be saved no longer leaves the drive marked.** When
  the settings could not be written (a full or read-only `/config`), the drive
  stayed monitored but marked as archived; the mark is now taken off again.
- **A database error while a drive is deleted is reported clearly.** A failing
  `history.db` gave a bare server error; it now gives the same "cannot save"
  message as a failing `/config`.
- **No drive can be archived or deleted while `/dev` shows none.** When `/dev`
  could not be read (no drive listed at all), every drive looked gone, a
  present one too. Archive and Delete are now refused with a message about
  `/dev`, as the SMART cards and the missing drive alert already did.
- **The log no longer says that fans came back when more of them went.** When
  the chip of one more fan disappeared, the log said the fans "came back" and
  listed every fan found. It now names the fans that came back and the ones
  that are gone, each on its own line.
- **The state no longer reads "Running" when no fan can be driven.** When the
  chips of all the chosen fans were gone, the state said **Running** because
  hddfancontrol was measuring. It now says **Fans not found**, in red.
- **An error in the page no longer stops its updates.** A round of polling that
  failed with an unexpected error stopped that polling for good, until the page
  was reloaded; during manual control, the status it stopped asking for ended
  manual control after two minutes. The next round now always runs.

## [0.12.0] - 2026-11-21

### Added

- **Archive or delete a drive that is gone.** A monitored drive no longer on
  the host shows as gone on its card in the **Drives** tab, with two
  buttons. **Archive** stops its SMART reads, self-tests and alerts and keeps
  its last SMART data and its history, in a new **Archived drives** section
  where it can be monitored again. **Delete** (it asks twice) removes all it
  left: SMART data, history, alert notes, name and bay. A drive that drives
  the fans must leave fan control in Settings first. Nothing restarts.
- **Permissions and devices checked at start.** The web UI looks for what
  would keep it from working (not root, `/config` not writable, no drive in
  `/dev`, a drive or a fan file it cannot open, the capabilities for SMART and
  the sensor modules, a missing program) and names each problem with what to
  do, in the log and in a banner that can be hidden.
- **SMART trend.** The error counters (reallocated, pending and
  uncorrectable sectors, CRC errors and more) and the wear of SSDs are kept
  once a day for as long as the drive is monitored; **Details → Trend** on
  each drive card draws them, so a counter that keeps growing is easy to see.
- **Failure risk and estimated life left of each drive.** As Scrutiny does,
  each error counter is matched with the yearly failure rate Backblaze saw on
  drives with the same count, shown per attribute under **Details**; the card
  shows the drive's risk (low, medium, high; raised when a counter grew in
  the last 30 days) and an estimate of the years left: from the wear for
  SSD and NVMe, from the age and the risk for hard drives.

### Changed

- **The page asks for less while it is open.** The log lines are asked for only
  while the **Logs** tab is open (it catches up when opened); the hardware
  readings and the status redraw only the tab shown (the header and the
  banners always).
- **Lighter readings of the hardware.** The sysfs files are read with fewer
  system calls, the history reads only the fans and the names of the drives,
  and pages that ask for the hardware at the same moment share one reading.

### Fixed

- **The web UI no longer keeps drives awake through `drivetemp`.** With the
  `drivetemp` kernel module loaded, each reading of the hardware (every few
  seconds while a page is open, and for the history) read the drive
  temperatures of its sensors, and the kernel answers each one with a command
  to the drive, which may keep it from spinning down. Those inputs are now
  listed without a value; the drive temperatures still come from
  hddfancontrol, which leaves sleeping drives alone.

## [0.11.1] - 2026-11-20

### Changed

- **Settings warn when the history is too short for the fan wear check.**
  Under 14 days of history the check never starts, since it compares
  each fan with its first week once its history is two weeks old; the
  field now says so.
- **The Control card of the Overview in three groups.** Fan control (state,
  mode, the hottest drive and the speed each fan was given), Services
  (hddfancontrol and hd-idle, with the **Restart** button under them) and
  Host (processor time, load and temperature), instead of one long list.

### Fixed

- **Old error messages go away after importing a backup or going back to
  the environment.** The errors of a save that had been refused stayed
  under the fields, with "Some values are not valid", although the
  import or the reset had worked.
- **A failed temperature reading no longer ends a "drive hot" alert.**
  When hddfancontrol could not read a hot drive once (common during a
  scrub), the alert ended and a new urgent one started at the next
  reading. The last temperature is now kept for a few readings, as fan
  control already did.
- **A host of the LAN can no longer lock you out of the login.** With
  IPv6, ten wrong passwords from any host of the same network refused
  every other host of it, yours too, for 15 minutes. Now only the
  address that sent them is refused; the rest of its network is just
  slowed down a little.
- **A broken or full log output can no longer stop the fans' safety.**
  The lines of the log were written to the container's output on the
  same thread as fan control. When that output was gone, an error at the
  wrong moment ended fan control with the fans left at their last speed;
  when it was full, everything waited, the safety rules too. The lines
  now go out from a separate thread (dropped from the container's output,
  never from the **Logs** tab, when it cannot keep up), the fans are set
  to full speed before the reason is logged, and they are given back at
  a stop even after such an error.
- **A missing fan chip no longer stops all fan control.** When the chip of
  one chosen fan was missing at start (its module loaded late by an Init
  Script, or renamed by a kernel update), no fan was controlled and the
  drive temperatures were not even measured, so neither the safety rules
  nor the hot alert could act, until a restart. Now only the fans of that
  chip are left alone: the others are controlled and the drives watched.
  The web UI looks for the chip every minute and after **Scan again**, and
  controls its fans as soon as it is back. The drive temperatures are also
  measured when no fan is chosen yet.

- **A PWM test always ends.** If the watch of the drive temperatures
  failed during a PWM test, the test stayed "running" for ever: every
  change answered Busy, the tested output stayed at the last value of the
  test and hddfancontrol did not start again. Now an error of the watch
  stops the test ("the drive temperatures could not be watched"), and the
  outputs are given back and everything starts again in every case.
- **A full or read-only `/config` no longer stops fan control at start.**
  When the hwmon number of a fan chip changed at a reboot and the settings
  or the fan name could not be written, nothing started. Now the error is
  logged and the fans are controlled at their new place anyway.
- **No old temperatures after new settings.** After an apply that added
  or removed an extra sensor (or changed the drives), the last sample of
  the run before was read with the new settings: the processor could count
  as a drive (fans at full speed, a false "drive hot" alert), or a hot
  drive be ignored for one interval. Samples of an earlier run of
  hddfancontrol are now ignored until it writes a new one.
- **A failed sensor scan no longer blocks the next ones.** An unexpected
  error during **Scan again** left the scan "running" for ever, and every
  later scan was refused as busy. It now ends with the error shown.
- **`HWMONS` with a path that holds `:`.** Such a path (a PCI one under
  `/sys/devices/`) was cut at its first `:` into a wrong path and a wrong
  range. It is now read whole and refused with a clear message, since
  hddfancontrol itself cannot read it: give the same input under
  `/sys/class/hwmon/`.
- **Reading SMART again and scanning the sensors no longer fail on big
  servers.** With several drives (or a slow sensors-detect) the page got
  "core unavailable" while the work went on. Both now start at once and
  run in the background: the button stays off until the new data are in.
- **Manual control reacts at once when hddfancontrol stops.** In manual
  control a crash of hddfancontrol put the fans at full speed only after
  the stale limit (2 minutes or more); now it does at once, as in the
  automatic modes.
- **The history keeps recording after a busy database.** When saving a
  sample failed at its last step, every later sample failed too, until a
  restart.
- **After the web UI was killed, every fan goes back to the chip.** When
  the container was killed (out of memory, `docker kill`) a fan it had
  set but no longer drives stayed at its last speed until a reboot. At
  the next start it now gets its own mode back.
- **A fan whose mode cannot be read is given back at full speed.** On a
  driver whose `pwmN_enable` cannot be read, a fan was left at a fixed
  speed when fan control ended; it now goes to full speed, the safe side.

### Security

- **A path or name ending in a line break is refused.** A drive such as
  `/dev/sda` followed by a line break was accepted in the settings and
  reached the command lines of hddfancontrol and hd-idle.
- **Uninstalling keeps the web UI's user while its files stay.**
  `install.sh --uninstall` removed the `hddfancontrol-webui` user but kept
  its login data, which then belonged to no one, and a system account
  created later could get them. The user is now removed only by
  `--purge`, after its files.
- **The bare metal install downloads nothing.** `install.sh` installed
  aiohttp and its dependencies from PyPI as root, at whatever versions
  were current. The tarball now carries them, at fixed versions checked
  against their hashes, and the install uses only those.
- **Refused requests can no longer flood the log.** Each refused address or
  host name was logged once an hour, but a client sending a new made-up
  name with every request still got one line each. At most 20 such lines
  are now written per hour; the rest are counted in one line.
- **The web side can no longer reach the terminal it was started from.**
  When the web UI was started by hand from a root shell, its unprivileged
  web side shared that terminal. It now gets no input and a session of
  its own.
- **The notification token is no longer shown.** The settings returned the
  notification address in full, with its Gotify token, ntfy topic or
  webhook token (Slack, Discord), to the page and in the settings backup. It is now shown with those parts
  hidden (`•••`); saving without touching the field, or importing a
  backup, keeps the saved address, and typing a new one replaces it.
- **Notifications can no longer be aimed at the NAS itself.** The
  notification address accepted `localhost`, `127.0.0.1` or the cloud's
  metadata address `169.254.169.254`, and **Send a test message** told
  whether something answered there: a way to probe services that only
  the NAS can reach. Such addresses are now refused, also when a name
  leads to them. Servers on your LAN are still fine; for one running on
  the NAS itself, use its LAN address.
- **The password of a notification address no longer reaches the log.**
  An address such as `https://user:password@host/` was logged whole when
  a message failed. Only the host and port are logged now.
- **Pages of other sites can no longer reach the API, even to read.**
  Another web app on the same NAS (another port is the same "site" for
  cookies) could keep manual control from ending by asking for the
  status in the background. The browser marks such requests, and the
  web UI now refuses them.
- **The hardware support request no longer carries serial numbers.** Its
  log lines named the drives by their `/dev/disk/by-id` names, which hold
  the serial number, although the form promises none. They now show the
  kernel name (`sda`) instead.
- **Changing the password always ends a stolen session.** The sessions
  were cleared in the background thread that saves the new password,
  while the web server kept using them: a session used at that very
  moment could survive the change. They are now ended once the change is
  saved, in step with the requests.
- **Connections from outside the allowed networks are closed at once.**
  Addresses outside `WEBUI_ALLOW` were refused only after their request
  was read, and an incomplete request was waited for without end: a
  client could hold thousands of silent connections until the web UI
  answered nobody, its health check included. Now such an address is
  closed before anything is read, each address may keep 64 connections
  open (512 in all), and each request must arrive complete within 30
  seconds. The fans were never affected.
- **The bare metal tarball is built only from pinned tools.** The release
  workflow installed its build tools at their latest version without
  checking them; they now come at an exact version with their checksums,
  and the token that can change a release is given only to the step that
  uploads the files.
- **A `/config` the gateway could write no longer stays in use.** When the
  folder could not be closed to the web UI's own user (an ACL, NFS with
  root squash), the web side only moved its login data elsewhere, while
  the root side kept its files there. A web side taken over could then
  make root write any file through the saved fan state. Now the web UI
  does not start at all in that case (the fans are still controlled, and
  the log says why); a folder with the sticky bit (mode 1777) is closed
  too; and the saved fan state only ever names PWM outputs and numbers.
- **The log can no longer be flooded through the login page.** A login
  request whose body held a huge number answered 500 and logged a long
  traceback, before any login and without a limit: some forty requests
  pushed the audit and every other line out of the **Security** tab, and
  filled the Docker log. It is now refused as invalid. A change that
  fails with an unexpected error is now written to the audit log too.

## [0.11.0] - 2026-11-19

### Added

- **Move the bays like blocks.** In **Drives → Bay map**, drag a bay by
  its grip onto another and the two swap their drives, with the mouse or
  a finger; pressing one grip and then the other does the same, also from
  the keyboard. Nothing is saved until **Save the map**.
- **Ask for support of your hardware from the web UI.** When fans,
  sensors or a server are not supported, **Fans → Hardware not
  supported?** (also a button in the "No PWM output" banner) prepares a
  [hardware support request](https://github.com/anto294/hddfancontrol_webui/issues/new?template=hardware_support.yml):
  board and BIOS names, kernel, every hwmon chip with its files, the
  sensor modules, the drives and the last hardware log lines. You see it
  all first; **Open on GitHub** opens the issue form filled in, **Copy**
  copies it. It has no serial number, and addresses in the log are
  masked.

### Changed

- **For any Linux host.** The README now shows the way to install on
  TrueNAS SCALE, Proxmox VE, Unraid, OpenMediaVault and any distribution
  with systemd, and that the web UI must run on the host that has the
  fans (not in a virtual machine or an unprivileged LXC container). Each
  image tag on ghcr.io says what it is: a release, `edge` or
  `experimental`.

## [0.10.1] - 2026-11-18

### Fixed

- **A bay holding a drive that is only monitored no longer says "Not
  found".** Such a drive is not measured by hddfancontrol, so the bay map
  took it for a drive gone from the host, with the red frame. It now
  shows its last SMART temperature, marked SMART and without the colors
  of the limits (those of the drives that drive the fans), or "—", and
  "Not found" only for a drive that is not on the host. The overview
  loads the SMART data the server keeps when it shows the bays, so the
  SMART temperature and problems show without opening the Drives tab.

## [0.10.0] - 2026-11-18

### Added

- **Five more languages:** Spanish, French, Chinese (simplified), Hindi
  and Arabic, for the web UI and for the alerts (`NOTIFY_LANGUAGE`). The
  page follows the browser or the language picked in the header; in
  Arabic it reads from right to left.
- **The bays show their drives moving.** Each bay of the overview draws
  its drive: a hard drive whose platter turns while it spins (still in
  standby) and whose head moves while it reads or writes, an SSD or an
  NVMe stick whose electrons run between controller and flash. An
  activity light flickers with the real I/O of the drive, read from the
  kernel's counters (`/sys/class/block/*/stat`), which never wakes a
  drive; the tooltip gives the share of busy time and the read and write
  rates. Nothing moves for those who asked their system for less motion.
- **Processor use, load and temperature** in the **Control** card of the
  overview: the share of busy time of every processor, the load average
  and the package temperature (`coretemp`, `k10temp`, `zenpower` or the
  `cpu_thermal` of ARM boards).
- **A composer for the schedules.** Next to each cron field of
  **Settings → Schedules**, **Compose** opens a small form that writes
  the expression: every few minutes or hours, at a time on chosen days
  of the week or of the month, or, for the quiet hours, from one hour
  to another on chosen days. It reads back the expressions it can write;
  any other stays as typed until the form is used.

### Changed

- **Other temperature sensors** in **Settings** start folded, with the
  number in use next to the title: a board can have dozens of inputs. So
  do **Limits per drive** (with the number of drives that have their
  own), **Advanced** (with the interval and the days of history) and
  **Backup**. A problem with a field of a folded section opens it.
- **Texts of the web UI** are shorter or more precise: the option to
  give the fans back their settings says that it acts when the web UI
  exits, the drives tile counts the drives awake (SSDs too), and the
  read-only banner, the manual control help and the backup help say the
  same in fewer words.

## [0.9.0] - 2026-11-17

### Changed

- **The web UI moves to port 28462** (it was 8080, a port many other
  apps want). After the update, an app installed from the old example
  publishes `8080:8080`, where nothing listens any more: change the
  line to `"28462:28462"` (on TrueNAS: **Apps → hddfancontrol → Edit**)
  and open `http://<nas>:28462`, or keep the old port with
  `WEBUI_PORT=8080`. Bare metal installs keep the port of their
  `/etc/hddfancontrol-webui/env`.
- The web UI answers only host names of the LAN: IP addresses,
  `localhost`, names without dots and names ending in `.local`, `.lan`,
  `.home.arpa`, `.internal`, `.localdomain`, `.fritz.box`, `.home` or
  `.ts.net`; any other name gets 403, against DNS rebinding. **Behind a
  reverse proxy with a public domain, set the new `WEBUI_HOSTS`** (for
  example `WEBUI_HOSTS=nas.example.com`, `*.example.com`, or `any`); the
  log names the value to set. `/healthz` answers any name.
- HTTPS is on by default (`ENABLE_TLS` defaults to `true`), with a
  self-signed certificate made at the first start unless `TLS_CERT` and
  `TLS_KEY` are set. The same port still answers plain HTTP, so
  bookmarks and the health check keep working; `FORCE_HTTPS` stays off.
  `ENABLE_TLS=false` turns HTTPS off. Without `openssl` (bare metal) the
  web UI stays on HTTP and says why in the log. The login page, opened
  over plain HTTP, warns that the password crosses the network in clear
  text and links to the HTTPS address.

### Security

- A fan's PWM path must be `/sys/class/hwmon/hwmonN/pwmN`, a sensor's
  path a `/sys` path ending in `/tempN_input`, and a fan's chip a path
  under `/sys/devices`. Any `/sys` file was accepted, and the fan
  controller, which runs as root, wrote fan speeds into it: a saved
  setting with `/sys/block/sda/device/delete` as a fan removed a drive.
  Settings with other paths are refused (the environment's too).
- A drive must be `/dev/disk/by-id/…`, `/dev/disk/by-path/…`, `/dev/sdX`
  or `/dev/nvmeNnN` (or an interface name such as `ata`, for the fans):
  any `/dev` node was accepted and handed to smartctl, hdparm and hd-idle
  as root.
- A fixed ceiling, whatever the settings say: a SATA/SAS drive at 65 °C,
  or an NVMe drive at 80 °C, puts its fans at full speed in every mode,
  manual control included, and raises the hot drive alert. Drive
  temperatures in the settings go up to 80 °C (they took 120), and a
  drive's own limits up to 70 °C unless it is NVMe; sensors keep 120.
- A `/config` that the web server's user could write (its own, its
  group's, or everyone's) is given to root and closed to writes by
  others at start, with an error in the log; when that fails, the login
  data are not kept there. The files of `/config` are written through a
  new temporary file with a random name, never a fixed `.tmp` name that
  could be a planted link.
- When `WEBUI_USER` does not exist (or is root, or in root's group), the
  web server no longer runs as `nobody`, which other services may share:
  it does not start, the log says why, and the fans are still controlled.
  The installer stops when it cannot create its user.
- Notifications never follow a redirect (the message would go wherever
  the server says), and a failure shows a short reason in the web UI's
  log; the detail, with the server's host but never the address's query
  (a Gotify token), goes to the container's log.
- With `LOAD_SENSOR_MODULES=false` the **Scan again** button (and
  `POST /api/sensors/scan`) no longer runs `sensors-detect` and
  `modprobe` anyway: it answers that loading modules is off.
- The web server's Python runs isolated (`python -I`): no Python
  variable of the environment, and no module from its working folder,
  can change what it imports. Its `HOME` is no longer a folder it can
  write.
- A temperature sample timed more than a minute in the future (a clock
  that jumped back) counts as old: the fans go to full speed instead of
  trusting it for as long as the clock is off.
- The history CSV writes a name or label that starts like a formula
  (`=`, `+`, `-`, `@`) with a quote in front, so a spreadsheet opens it
  as text instead of running it.
- The systemd unit keeps only the capabilities the web UI needs
  (`CapabilityBoundingSet`), and adds `ProtectKernelLogs` and
  `ProtectClock`.
- At start, the files of `/config` that older versions left readable by
  every user (the history, the temperature log) become readable by root
  only; the web server's folders keep their modes.
- Saving settings with a drive name that leads to something other than a
  block device (a link to `/dev/null`, say) answers 400
  `not_block_device`; a name that leads nowhere (an unplugged drive) is
  still accepted.
- Saving settings with a fan that is no PWM output of the host answers
  400 `unknown_pwm`. Such a fan in a saved file is not controlled, like
  one whose chip is gone, and manual control never writes it either.
- The bare metal package needs aiohttp 3.14.4 or later, the first
  release without known security advisories.
- The bare metal tarballs come with a signed provenance attestation:
  `gh attestation verify <tarball> --repo anto294/hddfancontrol_webui`
  checks that the release workflow built them from the tagged source.
- Known issue: the Docker image still uses Alpine's aiohttp (3.13.5 in
  Alpine 3.24), affected by advisories fixed in aiohttp 3.14.4; it moves
  to it when Alpine ships it. Keep the port to the LAN meanwhile.
- The limit on wrong passwords counts an IPv6 /64 as one client, and
  after 100 wrong passwords from all clients together it slows down the
  clients that sent one (2 s per check, doubling up to 30 s, one at a
  time): a host with many addresses could guess without limit. Nobody is
  refused for it, and a client without a wrong password is not slowed.
- A guess at `WEBUI_PASSWORD` now costs a scrypt hash, like one at a
  stored password, and the password itself is not kept in memory.
- A path with a `..` part, such as `/static/i18n/../app.js`, could pass
  the login as a public file of the login page and then be served as a
  file of the web UI (only from its own folder). Such paths now get 404.
- A wrong current password, when changing the credentials, counts
  against the login limit like a wrong login.

### Fixed

- The PWM test is watched: hddfancontrol keeps measuring the drives
  during it, and the test stops by itself, with the fans given back to
  their control, when a drive reaches its maximum or the temperatures
  stop coming in. The test of one fan stops after 10 minutes. The page
  says why a test was stopped.
- Odd numbers in the settings or a schedule (a `²` in a cron field, a
  temperature of `1e400`, an interval with thousands of digits) are
  reported as invalid values instead of stopping the start or answering
  500.
- A `settings.json` that is not UTF-8 or is nested too deep, or any other
  error reading it, no longer stops the start: the environment is used,
  with the error shown, as for a file with invalid values.
- A `labels.json` or `bays.json` nested too deep no longer stops the
  start: it is logged and the web UI starts without labels or bay map.
- A corrupt `history.db` no longer stops the start: it is renamed
  `history.db.corrupt-<time>` and a new history begins, with an error in
  the log.
- At stop the fans go back to the chip (or stay at full speed, with
  `RESTORE_FAN_SETTINGS=false`) before anything else stops; a PWM test
  running then is cancelled and nothing starts again. They used to wait
  for the web server and the daemons, up to 30 s, and Docker kills a
  container after 10 s: the fans could stay at a manual value. The
  compose example sets `stop_grace_period: 60s` (add it to an existing
  TrueNAS app), and the systemd unit `TimeoutStopSec=60`.
- After the web UI was killed (out of memory, `docker kill`), the next
  start saved the fans' manual leftovers as the chip's own state and gave
  them back at every stop: the fans stayed fixed for good. The chip's
  state is now kept in `/config/pwm-state.json` for the current boot and
  used again after such a kill; an output found in manual mode with no
  saved state gets full speed when given back.
- A JSON body nested too deep gets 400 `invalid_json` instead of an
  internal error with a traceback in the log.

## [0.8.0] - 2026-11-17

### Security

- Privilege separation: the web server no longer runs as root. The core,
  which drives the fans and the drives, runs as root and listens only on
  a Unix socket; a new gateway process, run as the unprivileged user
  `hddfancontrol-webui` (`WEBUI_USER`), holds the port, HTTPS, the login,
  the CSRF check and the pages, and passes on only the requests of a
  logged-in user, with who sent them. The core checks the user of every
  connection, and the gateway gets only the environment it needs.
- No open first start: without credentials only the setup page answers,
  and creating them needs a one-time code written in the container's log
  (a new one at every start). Credentials can be changed but no longer
  removed.
- The port answers only private networks by default (LAN, loopback,
  link-local, carrier-grade NAT and unique local IPv6, so VPNs such as
  Tailscale work); `WEBUI_ALLOW` sets others, `private` for the default
  ones (`private 2a02:…::/64`), or `all`. A refused global IPv6 address,
  which a LAN with IPv6 also uses, is logged with the value to set.
- Sessions end after 12 hours without use (and 7 days after the login).
- Audit log: every change is logged with the user and the client address;
  logins, wrong passwords and setup codes, and refused addresses too.
  The same change repeated within a minute (a fan slider) is logged once
  with a count.
- More security headers (`Cross-Origin-Opener-Policy`,
  `Cross-Origin-Resource-Policy`, `Permissions-Policy`), and no server
  version in `Server`.
- The compose example runs the container with `no-new-privileges`, a
  process limit and a small `/tmp` without exec; the systemd unit gets
  more sandboxing. Everything the core writes in `/config` is mode 0600.

### Changed

- The credentials and the TLS files move from `/config` to `/config/web`
  (done by itself at the first start). `WEBUI_PASSWORD` is no longer in
  the compose example: the first visit creates the credentials.
- A `TLS_CERT`/`TLS_KEY` pair is copied at start to `/config/web-tls`,
  where the gateway can read it; only one of the two set is reported as
  an error instead of falling back to a self-signed certificate.

## [0.7.1] - 2026-11-17

### Security

- `FORCE_HTTPS` no longer answers plain HTTP with a redirect built from
  the `Host` header, which a client can forge: a page asked over HTTP
  now gets a small page that moves the browser to HTTPS from its own
  address, and the API, `/metrics` and changes refuse plain HTTP (403).

## [0.7.0] - 2026-11-17

### Added

- Fan groups: in the settings each fan can follow only some drives (by
  default all of them), so the case fans can cool the hot enterprise
  drives while another fan follows the rest.
- Limits per drive: each drive can have its own minimum, target and
  maximum temperature over the common ones; the hot drive alert uses the
  drive's own maximum.
- Settings: "Fan groups" (the drives each fan follows) and "Limits per
  drive", with the highest temperature the drive recommends as a hint to
  apply in one click. The overview colors each drive against its own
  limits and lists the speed of each fan.
- Notifications: an alert still on (and not taken note of) can be sent
  again every few hours; quiet hours send only urgent alerts and the rest
  together when they end; a scheduled summary of temperatures, fans,
  alerts and SMART. Environment: `NOTIFY_REPEAT_H`, `NOTIFY_QUIET`,
  `NOTIFY_SUMMARY`, and `TZ` for local time.
- Scheduled SMART self-tests, short and long (`SELFTEST_SHORT`,
  `SELFTEST_LONG`), started without waking a sleeping drive. The drive
  card shows the last self-test, and a failed one is a SMART warning.
- HTTPS: `ENABLE_TLS=true` serves HTTPS on the web UI port, with
  `TLS_CERT` and `TLS_KEY` or a self-signed certificate made in
  `/config/tls`. The same port still answers plain HTTP, and
  `FORCE_HTTPS=true` redirects it to HTTPS (also behind a reverse proxy,
  from `X-Forwarded-Proto`); `/healthz` stays on HTTP for the health
  check. The image now includes `openssl`.
- Schedules are cron expressions, written by hand or picked from a list,
  with the next runs shown as you type: SMART reads, self-tests, summary
  and quiet hours, in a "Schedules" card of the settings.
- Fan wear: once a chosen fan has two weeks of history, its speed at a
  given PWM in its first week is kept as its baseline; a fan that turns 15 % slower
  than that over the last week raises an alert (worn bearings show this
  way well before the fan stops).
- `/metrics` in the Prometheus text format: drive temperatures, fan PWM
  and RPM, the speed asked of each fan, SMART state, alerts and safety.
- History: "Export CSV" downloads the window shown (time, kind, name,
  label, value), at most 20000 points per line.
- The web UI can go on the home screen of a phone as an app (web app
  manifest, icons, full screen on iPhone; Chrome installs it over HTTPS).
- Bay map: draw the bays of the case and put each drive in its bay; the
  overview shows the drives as in the case, with temperature and SMART
  problems (`/config/bays.json`).

- A theme switch next to the language picker, on every page: automatic
  (as the system), light or dark, kept in the browser.

### Changed

- SMART reads follow a cron expression, `smart_schedule` (default
  `0 */6 * * *`, environment `SMART_SCHEDULE`), instead of a number of
  hours. A saved `smart_interval_h` and `SMART_INTERVAL_H` still work and
  are turned into the matching expression.
- The curve mode now runs in the web UI too: hddfancontrol only measures,
  in every mode. The curve is the same, with a margin against pumping: a
  drive asks for more speed at once, but for less only once it is 2 °C
  cooler, and a fan slows down by at most 10 % per check. `AVERAGE` now
  averages the samples of each drive in the web UI. When hddfancontrol
  stops, every fan goes to full speed until it measures again.
- Overview: each drive takes one line, with the name given to it (or its
  model without the brand prefix) and its kernel name and size under it;
  an arrow shows a drive that got 1 °C warmer or cooler in the last 10
  minutes. On wide screens the drives are in two columns, in a card of
  their own above the fans.
- History: point at a chart (or touch it) to read the time and the value
  of every line; click a name in the legend to hide or show its line. The
  temperature chart has dashed lines at the maximum and at the minimum (or
  the target in the auto mode). Drives are named as on the overview, and
  fans that are not chosen, not named and never turned are hidden until
  switched on.
- Fans: the chosen fans come first; outputs that are not chosen, have no
  name and do not turn are folded under "Other outputs". The long
  explanation is folded under "How it works".
- Drives (SMART): each card is titled with the name given to the drive,
  or its family and serial number, instead of the long by-id path; the
  temperature, the highest ever, the recommended maximum, the age and any
  error counter are shown as tiles, the rest under "Details". Drives with
  a problem come first, and their card has a colored border.
- The page uses more of a wide screen (up to 1440 px instead of 1200 px).
- Phones: the header always fits (the title gives way to the buttons), the
  three tiles sit side by side, the tab chosen stays in sight in the tab
  bar, and the tables of the settings become stacked blocks with the
  title of each field; no page scrolls sideways at 375 px.

### Removed

- 32-bit ARM (armv7): no Docker image and no bare metal tarball any
  more. The last release for it is 0.6.0. amd64 and arm64 go on.

### Fixed

- History: with the 1 hour window, lines of samples taken a minute apart
  were cut into invisible pieces. A line now breaks only at a gap of three
  usual steps of its own samples.

## [0.6.0] - 2026-11-16

### Added

- Alerts for a monitored drive that is not on the host any more
  (unplugged, dead, dropped by its controller) and for a drive whose SMART
  data cannot be read.

### Changed

- The temperature limit of a drive is called the highest *recommended*
  temperature, which is what the drive reports ("Min/Max recommended
  Temperature" in smartctl): some drives give a value well under the
  operating limit of their datasheet, such as 40 °C for a Seagate Exos X16.

### Fixed

- An unexpected error in the auto mode or in manual control could stop the
  control loop and leave the fans at their last speed, with nothing on the
  page. Now every fan goes to full speed, a red banner and an alert say so,
  and the loop goes on: control resumes as soon as a step works again.
- An error while recording (a full disk, a locked database) or reading
  SMART data stopped the history and the alerts until the next restart,
  silently. The error is now logged and the loops go on; the alerts are
  checked even when recording fails.
- In the curve mode, when hddfancontrol ended by itself (a crash), the
  fans kept their last speed for up to a minute while it was started
  again. They now run at full speed until it runs again, and get their
  mode back just before it starts.
- A SMART attribute that went under its threshold only in the past (smartctl
  "In_the_past", often the airflow temperature of a drive that once ran
  hot) raised a lasting "attribute went below its threshold" warning. It
  is now listed on the drive card as information, in orange in the
  attribute table; only an attribute failing now is a warning.
- Notifications were sent one by one inside the recording loop, with a
  10 s timeout each: with the server down and several alerts at once, the
  history and the stalled-fan check paused for a minute or more. They now
  go through a queue with their own sender, in order.
- A fan value set in the very moment manual control ended could be
  written after the fans were given back, leaving that output in manual
  mode at that value. The value is now refused once manual control ends.
- New settings or a restart sent in the instant a PWM test ended could
  start a second hddfancontrol next to the first. The end of the test now
  holds the same lock as every other change.
- Moving a fan slider while manual control was starting gave an
  unexplained server error; it is now refused as "not in manual control".
- Manual control ended after 2 minutes when its page was only in a
  background tab, since hidden pages stop asking for the status. In manual
  control the page now keeps asking, so only closing it (or a sleeping
  computer) ends manual control.
- hddfancontrol logs a drive whose temperature probe failed (common under
  heavy I/O such as a scrub) the same way as a sleeping drive. In the auto
  mode a failed probe of every drive dropped the fans to the minimum
  speed. The last temperature of a drive now keeps counting for five
  intervals after it turns empty, in the auto mode and in manual control.
- A new SMART interval only applied after the old wait (up to a week). The
  interval is now read again every minute.

### Security

- After 10 wrong passwords within 15 minutes, an address is refused (HTTP
  429) until the 15 minutes are over, at the login page and for HTTP Basic
  credentials, without running the password check. A right password
  clears the count.
- Behind a reverse proxy that serves HTTPS (X-Forwarded-Proto: https),
  the session cookie is now marked Secure.

## [0.5.1] - 2026-11-16

### Fixed

- The highest operating temperature a drive is made for stayed empty: it
  is in the SCT temperature history, which smartctl now reads too
  (`-l scttemp`).

## [0.5.0] - 2026-11-16

### Added

- What each drive is, on its card in the Drives tab: brand, product line,
  use (NAS, enterprise, desktop, surveillance, SSD) and recording (CMR or
  SMR, with a warning for SMR) from a small catalog of model numbers; the
  family from the drive database of smartctl; speed, form factor; the
  connection (SATA, SAS, NVMe or USB, link speed, and whether it hangs on a
  board SATA port or an HBA such as mpt3sas); and, from the drive itself,
  the highest operating temperature it is made for and the highest it ever
  reached. The card warns when the maximum of the settings is above what
  the drive is made for.
- "Noted, hide" on the alert banners and on the warning about the missing
  password: the banner goes, the note is kept in the database for every
  browser, and a line says how many are hidden, with a button to show them
  again. An alert shows again when it gets worse (one more SMART error) or
  when it ends and comes back; a drive or fan that is gone takes its notes
  with it.
- The database cleans itself: the hourly purge also deletes the series left
  without samples (drives and fans gone for longer than the history) and
  the SMART data of drives no longer monitored.

### Changed

- A SMART alert says what the problem is (for example "Interface CRC
  errors: check the cable") instead of only "SMART reports a problem".

## [0.4.0] - 2026-11-16

### Added

- Alerts: a drive at the maximum temperature, a chosen fan that stops
  (0 RPM for 2 minutes with its PWM value well over its stop value, only for
  fans seen turning), SMART reporting a failing drive or a problem, drive
  temperatures that stop coming in, and fan chips that are not found any
  more. Each one shows as a banner, is logged under `[alerts]` and, with an
  address in Settings → Notifications (or `NOTIFY_URL`), is sent to ntfy,
  Gotify or a JSON webhook, in English or Italian; so is its end. A button
  sends a test message.
- A chart of the fan curve in Settings: speed for each drive temperature as
  the form stands, redrawn while you type, with the hottest drive as a dot
  (in auto mode, the target and the maximum).
- Export and import of the settings and the names of drives and fans, as one
  JSON file (Settings → Backup). An import is checked and applied like a
  save.

### Changed

- Manual control ends by itself when no page of the web UI has been open
  for 2 minutes, so that a page closed in manual control (or during
  Identify in the guided setup) never leaves the fans where they were set.
  A page that is open but hidden in the browser counts as closed.

## [0.3.1] - 2026-11-16

### Changed

- The language picker shows a flag next to each language (drawn as SVG,
  so it looks the same on Windows, which has no flag emoji).

### Fixed

- The footer of the Docker image showed the version with two v's (vv0.2.0):
  the image gets the release tag, and the page added another v.

## [0.3.0] - 2026-11-16

### Added

- A guided setup for first-time users. It opens by itself on the first
  start (no drive and no fan chosen yet), and from the header at any time.
  One question per step: the drives to keep cool, the fans that cool them
  (with an Identify button that runs one fan at full speed for 10 seconds),
  an optional PWM test, a temperature preset (quiet, balanced, cool),
  sleep for idle drives, and a password. Nothing is saved until the last
  step.
- Icons on the tabs, card titles, buttons and banners.

### Changed

- The overview shows tiles with the hottest drive, the average fan speed and
  the drives spinning, and a colored bar for each drive temperature (green,
  amber, red along the configured range) and for each fan, whose icon turns
  with its speed.

## [0.2.0] - 2026-11-16

### Added

- A language selector in the header and on the login page: Automatic (the
  language of the browser), English or Italiano, kept in the browser.
- A `[temps]` log line with the temperatures of the drives that drive the
  fans, the speed of the chosen fans and the SMART temperature of the drives
  that are only monitored, written when a value changes and at least every
  10 minutes.

### Fixed

- A chosen fan was kept only by its `/sys/class/hwmon/hwmonN` path, and that
  number can change at a reboot: hddfancontrol then failed on a missing file,
  or could drive an output of another chip. Each fan now records its chip;
  at start the web UI finds it again under the new number, corrects the
  settings and the fan's name, and logs it. When the chip is gone, those fans
  are not controlled and a banner says which ones.
- The history kept each drive temperature under the kernel name of the
  drive (sda), which can change at every boot: after a reboot, a line of
  the chart could go on with another drive of the same model. Temperatures
  are now kept under a `/dev/disk/by-id` name (`wwn-` when there is one).
  Samples recorded by 0.1.0 keep their old name.
- The PWM test failed at once with "Resource busy" on an output that the
  chip itself drove (nct6775 with `pwmN_enable` other than 1). The output is
  now put in manual mode for the test, and given back the mode and value it
  had when the test ends, however it ends.

### Changed

- "Back to environment variables" asks for a second click within 5 seconds
  before it deletes the saved settings, which cannot be undone.
- Manual control has a slider for every PWM output again, chosen in the
  settings or not, so that you can find out which fan each one drives before
  choosing them. Every output you move gets its previous setting back when
  you leave manual control; the curve and auto modes still drive only the
  chosen fans.
- HTTP requests are no longer logged: the page polls the API every few
  seconds, and those lines buried everything else in `docker logs`. Set
  `WEBUI_ACCESS_LOG=true` to log them again.
- The Italian translation was revised: plainer wording, the usual Italian
  names of the SMART fields, and the same term for the same thing everywhere.

## [0.1.0] - 2026-11-16

First release.

### Added

- A web UI for hddfancontrol 2.1.2 and hd-idle 1.21, in English and Italian.
- Three fan control modes: the curve of hddfancontrol between a minimum and a
  maximum temperature; an auto mode that keeps the hottest drive near a
  target; and manual control with a slider per chosen fan, to find which fan
  is which. In the auto mode, the extra temperature sensors with a range can
  raise the speed too. Only the fans chosen in the settings are ever written;
  the other PWM outputs are only shown. Hot drives put every fan at full speed
  in any mode, and so do temperatures that stop coming in, in the auto mode
  and in manual control with drives chosen.
- The PWM test of hddfancontrol, from the web UI, with its values copied into
  the settings.
- A spin down time per drive.
- History of drive temperatures, fan PWM and fan speed in SQLite, with charts
  from one hour to a year.
- SMART data of the drives you choose to monitor, which need not be the ones
  that drive the fans, read without waking sleeping drives.
- Names for drives and fans.
- A read-only mode, with a warning, when `/sys` is mounted read only (a
  container that is not privileged): nothing is started and no fan is
  written.
- Username and password, set with environment variables or in the web UI.
- Detection of the sensor chip modules, with the steps to load them on a
  TrueNAS SCALE host when the container cannot.
- A multi-architecture Docker image (amd64, arm64, armv7) and, for every
  release, bare metal tarballs with static hddfancontrol, hd-idle and sdparm,
  a systemd unit and `install.sh`.
- Settings from environment variables (`DRIVES`, `PWM`, `DRIVE_TEMP_RANGE`...).
  `RESTORE_FAN_SETTINGS` is on by default: when hddfancontrol stops, the fans
  get their previous settings back instead of running at full speed.

[Unreleased]: https://github.com/anto294/hddfancontrol_webui/compare/v0.19.1...main
[0.19.1]: https://github.com/anto294/hddfancontrol_webui/compare/v0.19.0...v0.19.1
[0.19.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.18.0...v0.19.0
[0.18.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.14.3...v0.15.0
[0.14.3]: https://github.com/anto294/hddfancontrol_webui/compare/v0.14.2...v0.14.3
[0.14.2]: https://github.com/anto294/hddfancontrol_webui/compare/v0.14.1...v0.14.2
[0.14.1]: https://github.com/anto294/hddfancontrol_webui/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/anto294/hddfancontrol_webui/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.10.1...v0.11.0
[0.10.1]: https://github.com/anto294/hddfancontrol_webui/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/anto294/hddfancontrol_webui/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/anto294/hddfancontrol_webui/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/anto294/hddfancontrol_webui/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/anto294/hddfancontrol_webui/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/anto294/hddfancontrol_webui/releases/tag/v0.1.0
